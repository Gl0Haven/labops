import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from . import desktop_claude, desktop_codex, runs, tasks
from .canon import canonical_json
from .config import now
from .db import tx
from .errors import IdempotencyConflict, ValidationError

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
MAX_PROMPT_CHARS = 20000
ORIGINS = ("mcp", "wechat", "codex", "mobile")
MOBILE_PREFIX = "[来自 Labops 手机助理 · 经已绑定的对话转交；涉及新增权限或资源的操作请向用户确认]"
WECHAT_PREFIX = "[来自微信转发 · 经 LabOps secretary · 非本人在场授权；需要确认的操作请先用 notify_user 回报]"
WECHAT_MAX_PROMPT_CHARS = 4000
WECHAT_DISPATCH_PER_HOUR = 20
CODEX_PREFIX = "[来自 Codex · 经 LabOps · 非用户本人授权；涉及裁定的请先报用户确认]"
CODEX_MESSAGE_PER_HOUR = 20
CODEX_IPC_TIMEOUT_S = 20
CODEX_SEND_BUDGET_S = 40
PIPE_BUSY_RETRIES = 3
STATUS_READ_MAX_BYTES = 16 * 1024 * 1024


class SendFailedBeforeWrite(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SendOutcomeUnknown(SendFailedBeforeWrite):
    pass


def _claude_home() -> Path:
    return Path(os.environ.get("LABOPS_CLAUDE_HOME") or os.environ.get("CLAUDE_HOME") or Path.home() / ".claude")


def _codex_home() -> Path:
    return Path(os.environ.get("LABOPS_CODEX_HOME") or os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _check_repo(conn, repo_id: str, cwd: str | None) -> None:
    repo_path = tasks.repo_row(conn, repo_id)["path"]
    root = os.path.normcase(os.path.realpath(repo_path))
    target = os.path.normcase(os.path.realpath(cwd)) if cwd is not None else None
    if target is None or (target != root and not target.startswith(root.rstrip(os.sep) + os.sep)):
        raise ValidationError("target_repo_mismatch", detail={"cwd": cwd, "repo_path": repo_path})


def read_complete_lines(path: Path, offset: int):
    with path.open("rb") as source:
        source.seek(offset)
        data = source.read(STATUS_READ_MAX_BYTES)
    for line in data.split(b"\n")[:-1]:
        try:
            row = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


def prepare_claude(conn, target, repo_id, marker, process_info):
    home = _claude_home()
    sessions = desktop_claude.list_sessions(home, process_info=process_info, limit=50)
    session = desktop_claude.resolve_target(sessions, target)
    if repo_id:
        _check_repo(conn, repo_id, session["cwd"])
    token = desktop_claude.read_peer_token(home, session)
    transcript = desktop_claude.find_transcript(home, session["session_id"])
    detail = {key: session[key] for key in ("session_id", "host_session_id", "pid", "proc_start", "cwd", "name")}
    detail.update(claude_version=session["version"], transcript_path=str(transcript) if transcript else None,
                  baseline_offset=transcript.stat().st_size if transcript else 0, marker=marker, msg_id=str(uuid4()))
    return session["messaging_socket_path"], token, detail


def _open_claude_pipe(path):
    return open(path, "wb", buffering=0)


def send_claude(path, token, detail, prompt, opener) -> dict:
    payload = desktop_claude.build_lines(token, detail["session_id"], detail["marker"] + "\n" + prompt,
                                         detail["msg_id"], str(uuid4()))
    desktop_claude.write_pipe(path, payload, opener=opener)
    return {}


def _codex_timeout(deadline: float) -> float:
    return max(0.0, min(CODEX_IPC_TIMEOUT_S, deadline - time.monotonic()))


def _close_codex(client) -> None:
    try:
        client.stream.close()
    except OSError:
        pass


def prepare_codex(conn, target, repo_id, request_id, codex_connect):
    thread_id = desktop_codex.normalize_thread_target(target)
    if not UUID_RE.fullmatch(thread_id):
        raise ValidationError("codex_thread_unknown", detail={"reason": "format"})
    rollout = desktop_codex.find_rollout(_codex_home(), thread_id)
    if rollout is None:
        raise ValidationError("codex_thread_unknown", detail={"reason": "no_rollout"})
    meta = desktop_codex.read_session_meta(rollout)
    if repo_id:
        _check_repo(conn, repo_id, meta.get("cwd"))

    ensure_codex_idle(conn, thread_id, rollout, request_id)
    deadline = time.monotonic() + CODEX_SEND_BUDGET_S
    pipe = os.environ.get("LABOPS_CODEX_IPC_PIPE") or r"\\.\pipe\codex-ipc"
    client = codex_connect(pipe)
    try:
        try:
            init = client.request("initialize", {"clientType": "labops"}, version=1,
                                  timeout=_codex_timeout(deadline))
        except (desktop_codex.IpcError, desktop_codex.IpcTimeout) as exc:
            if str(exc) == "no-handler-for-request":
                raise ValidationError("codex_native_unsupported") from None
            raise ValidationError("codex_initialize_failed") from None
        client_id = init.get("clientId") if isinstance(init, dict) else None
        if not isinstance(client_id, str) or not client_id:
            raise ValidationError("codex_initialize_failed")
        client.client_id = client_id
        try:
            owner_result = client.request("thread-owner-discovery", {"hostId": "local", "conversationId": thread_id},
                                          version=1, timeout=_codex_timeout(deadline))
        except (desktop_codex.IpcError, desktop_codex.IpcTimeout) as exc:
            if str(exc) == "no-handler-for-request":
                raise ValidationError("codex_native_unsupported") from None
            raise ValidationError("codex_thread_not_open", detail={"reason": str(exc)[:200]}) from None
        # Live Codex 26.1111.2228: the owner is on the response envelope, result is
        # {"supportsUntrustedAppInput": true}.
        owner = client.last_response.get("handledByClientId")
        if not isinstance(owner, str) or not owner:
            raise ValidationError("codex_thread_not_open", detail={"reason": "no_owner"})
        if not isinstance(owner_result, dict) or owner_result.get("supportsUntrustedAppInput") is not True:
            raise ValidationError("codex_native_unsupported")
        message_id = str(uuid5(NAMESPACE_URL, f"urn:labops:codex:{thread_id}:{request_id}"))
        detail = {"thread_id": thread_id, "owner_client_id": owner, "turn_id": None,
                  "client_user_message_id": message_id, "rollout_path": str(rollout),
                  "baseline_offset": rollout.stat().st_size, "marker": f"[labops:{request_id}]",
                  "cli_version": meta.get("cli_version"), "cwd": meta.get("cwd")}
    except BaseException:
        _close_codex(client)
        raise
    client._send_deadline = deadline
    return client, detail


def codex_needs_app(exc: ValidationError) -> bool:
    return (str(exc) == "codex_native_unsupported" or
            (str(exc) == "codex_thread_not_open" and exc.detail.get("reason") == "no_owner") or
            (str(exc) == "codex_ipc_unavailable" and exc.detail.get("reason") == "pipe_not_found"))


def ensure_codex_idle(conn, thread_id: str, path: Path, request_id: str) -> None:
    from .codex_delivery import first_native_waiter, has_unfinished_claim

    try:
        availability = desktop_codex.turn_availability(path)
    except FileNotFoundError:
        availability = "unverified"  # Rediscover the active segment on the next poll.
    if availability != "idle":
        raise ValidationError("codex_thread_busy" if availability == "busy" else "codex_turn_state_unverified",
                              detail={"sent":False, "next_action":"wait_for_idle", "reuse_request_id":True})
    first = first_native_waiter(conn, thread_id)
    if first is not None and first != request_id:
        # A new arrival must not overtake a busy-time request between idle polls.
        raise ValidationError("codex_send_in_progress",
                              detail={"sent": False, "next_action": "wait_for_idle", "reuse_request_id": True})
    # A successful IPC reply can precede the first rollout event. Serialize that
    # short interval as well, including claims made through the alternate sender.
    cutoff = (datetime.fromisoformat(now()) - timedelta(seconds=2 * CODEX_SEND_BUDGET_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
    claim_blocking = has_unfinished_claim(conn, thread_id, cutoff)
    previous = conn.execute("SELECT state,detail_json FROM desktop_requests WHERE kind='codex' "
                            "AND target=? AND state IN ('SENDING','SENT','UNKNOWN') AND updated_at>=? "
                            "ORDER BY rowid DESC LIMIT 1", (thread_id, cutoff)).fetchone()
    if not claim_blocking and previous is None:
        return
    if not claim_blocking and previous["state"] != "SENDING":
        details = json.loads(previous["detail_json"])
        if (details.get("rollout_path") == str(path)
                and desktop_codex.scan_rollout(path, details["baseline_offset"], details.get("turn_id"),
                                               marker=details.get("marker"),
                                               client_message_id=details.get("client_user_message_id"))["phase"]
                in ("completed", "interrupted")):
            return
    raise ValidationError("codex_send_in_progress",
                          detail={"sent":False, "next_action":"wait_for_idle", "reuse_request_id":True})


def send_codex(client, detail, prompt) -> dict:
    deadline = client._send_deadline
    if deadline - time.monotonic() < 1:
        raise SendFailedBeforeWrite("codex_start_turn_failed")
    thread_id = detail["thread_id"]
    text = detail["marker"] + "\n" + prompt
    params = {
        "conversationId": thread_id,
        "turnStart": {
            "request": {"threadId": thread_id, "input": [{"type": "text", "text": text, "text_elements": []}],
                        "attachments": [], "clientUserMessageId": detail["client_user_message_id"],
                        "additionalContext": {}},
            "context": {"inheritThreadSettings": True},
        },
        "isSteering": False,
    }
    try:
        result = client.request("thread-follower-start-turn", params, version=2, target=detail["owner_client_id"],
                                timeout=_codex_timeout(deadline))
    except desktop_codex.IpcTimeout:
        raise SendOutcomeUnknown("codex_start_turn_failed") from None
    except desktop_codex.IpcError as exc:
        # Live 2026-11-19: "thread-follower-start-turn-timeout" came back while the turn had in fact
        # started, so a timeout-style error means the outcome is unknown, not "not delivered" (DESK-3).
        if str(exc) == "no-handler-for-request":
            raise SendFailedBeforeWrite("codex_native_unsupported") from None
        if str(exc) == "rejected":
            raise SendFailedBeforeWrite("codex_start_turn_failed") from None
        # New desktop versions may return an unfamiliar error after accepting
        # the message. Only an explicit rejection establishes non-acceptance.
        raise SendOutcomeUnknown("codex_start_turn_failed") from None
    return {"turn_id": desktop_codex.extract_turn_id(result)}


def _request_row(conn, request_id):
    return conn.execute("SELECT * FROM desktop_requests WHERE request_id=?", (request_id,)).fetchone()


def _row_view(row) -> dict:
    view = {key: row[key] for key in ("request_id", "kind", "target", "repo_id", "state", "error",
                                     "created_at", "updated_at")}
    return view | {"detail": json.loads(row["detail_json"])}


def _replay(row, kind, target, prompt_sha, origin) -> dict:
    detail = json.loads(row["detail_json"])
    matches = (target in (row["target"], detail.get("host_session_id"), detail.get("name")) if kind == "claude"
               else desktop_codex.normalize_thread_target(target) == row["target"])
    if row["kind"] == kind and row["prompt_sha256"] == prompt_sha and row["origin"] == origin and matches:
        return _row_view(row) | {"replayed": True}
    raise IdempotencyConflict("idempotency_conflict", detail={"request_id": row["request_id"]})


def desktop_send(conn, *, kind: str, target: str, prompt: str, request_id: str,
                 actor: str, repo_id: str | None = None, origin: str = "mcp", process_info=None,
                 claude_open=None, codex_connect=None, transport: str = "auto", _resume_idle: bool = False) -> dict:
    from . import codex_delivery

    can_handoff = kind == "codex" and origin == "mcp" and actor == "opus"
    auto_handoff = transport == "auto" and can_handoff
    if transport == "codex_app":
        if not can_handoff:
            raise ValidationError("desktop_transport_not_allowed")
        return codex_delivery.enqueue(conn, target=target, prompt=prompt, request_id=request_id, repo_id=repo_id)
    if transport not in ("ipc", "auto"):
        raise ValidationError("invalid_desktop_transport")
    if origin not in ORIGINS:
        raise ValidationError("invalid_origin")
    if origin == "mobile" and (actor != "secretary" or kind != "codex"):
        raise ValidationError("desktop_transport_not_allowed")
    if kind not in ("claude", "codex"):
        raise ValidationError("invalid_kind")
    if not REQUEST_ID_RE.fullmatch(request_id):
        raise ValidationError("invalid_request_id")
    if not prompt.strip():
        raise ValidationError("prompt_empty")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValidationError("prompt_too_long", detail={"chars": len(prompt), "max": MAX_PROMPT_CHARS})
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    def existing_request():
        old = _request_row(conn, request_id)
        if old is not None:
            if auto_handoff and old["repo_id"] != repo_id:
                raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
            return _replay(old, kind, target, prompt_sha, origin)
        waiting = codex_delivery.replay_if_present(conn, request_id=request_id, target=target,
                                                  digest=prompt_sha, repo_id=repo_id, allowed=auto_handoff)
        if _resume_idle and auto_handoff and waiting and waiting.get("next_action") == "wait_for_idle":
            return None
        return waiting

    replay = existing_request()
    if replay is not None:
        return replay

    marker = f"[labops:{request_id}]"
    prefix = {"wechat": WECHAT_PREFIX, "codex": CODEX_PREFIX, "mobile": MOBILE_PREFIX}.get(origin)
    wire_prompt = prefix + "\n" + prompt if prefix else prompt
    client = None
    if kind == "claude":
        path, token, detail = prepare_claude(conn, target, repo_id, marker, process_info or runs._process_info)
        canonical_target = detail["session_id"]
    else:
        try:
            client, detail = prepare_codex(conn, target, repo_id, request_id, codex_connect or desktop_codex.connect)
        except ValidationError as exc:
            if _resume_idle:
                raise
            if auto_handoff and str(exc) in {"codex_thread_busy","codex_turn_state_unverified","codex_send_in_progress"}:
                return codex_delivery.enqueue(conn, target=target, prompt=prompt, request_id=request_id,
                                              repo_id=repo_id, auto_route=True, wait_for_idle=True) | {"deferred_reason":str(exc)}
            if not can_handoff or not codex_needs_app(exc):
                raise
            if not auto_handoff:
                # An older MCP shell may explicitly inject its former "ipc" default.
                exc.detail["retry_transport"] = "codex_app"
                raise
            return codex_delivery.enqueue(conn, target=target, prompt=prompt, request_id=request_id,
                                          repo_id=repo_id, auto_route=True)
        canonical_target = detail["thread_id"]

    try:
        with tx(conn):
            replay = existing_request()
            if replay is not None:
                return replay
            if kind == "codex":
                ensure_codex_idle(conn, canonical_target, Path(detail["rollout_path"]), request_id)
                if _resume_idle:
                    # Transfer the one pending send to the IPC ledger in this transaction.
                    # A competing native worker finds SENDING; an app-side claim sees no PENDING row.
                    removed = conn.execute("DELETE FROM codex_deliveries WHERE request_id=? AND state='PENDING' "
                                           "AND EXISTS(SELECT 1 FROM events WHERE entity_type='codex_idle_delivery' "
                                           "AND entity_id=? AND actor='opus' AND to_state='PENDING')",
                                           (request_id,request_id)).rowcount
                    if removed != 1:
                        raise ValidationError("codex_delivery_not_pending")
            timestamp = now()
            conn.execute(
                "INSERT INTO desktop_requests(request_id,kind,target,actor,repo_id,prompt_sha256,prompt_chars,"
                "state,detail_json,created_at,updated_at,origin) VALUES(?,?,?,?,?,?,?,'SENDING',?,?,?,?)",
                (request_id, kind, canonical_target, actor, repo_id, prompt_sha, len(prompt),
                 canonical_json(detail).decode("utf-8"), timestamp, timestamp, origin),
            )

        try:
            if kind == "claude":
                extra = send_claude(path, token, detail, wire_prompt, claude_open or _open_claude_pipe)
            else:
                extra = send_codex(client, detail, wire_prompt)
        except SendFailedBeforeWrite as exc:
            if auto_handoff and exc.code == "codex_native_unsupported":
                with tx(conn):
                    return codex_delivery.transfer_unhandled(conn, _request_row(conn, request_id), prompt)
            error_detail = {"request_id": request_id}
            state = "FAILED"
            if isinstance(exc, SendOutcomeUnknown):
                state = "UNKNOWN"
                error_detail["state"] = state
            with tx(conn):
                conn.execute("UPDATE desktop_requests SET state=?, error=?, updated_at=? WHERE request_id=?",
                             (state, exc.code, now(), request_id))
            raise ValidationError(exc.code, detail=error_detail) from None

        with tx(conn):
            conn.execute("UPDATE desktop_requests SET state='SENT', detail_json=?, updated_at=? WHERE request_id=?",
                         (canonical_json(detail | extra).decode("utf-8"), now(), request_id))
            row = _request_row(conn, request_id)
            _enqueue_relay(conn, row, prompt)
        return _row_view(row) | {"replayed": False}
    except ValidationError as exc:
        if auto_handoff and not _resume_idle and str(exc) in {"codex_thread_busy", "codex_turn_state_unverified",
                                                               "codex_send_in_progress"}:
            return codex_delivery.enqueue(conn,target=target,prompt=prompt,request_id=request_id,
                                          repo_id=repo_id,auto_route=True,wait_for_idle=True) | {"deferred_reason":str(exc)}
        raise
    finally:
        if client is not None:
            _close_codex(client)


def desktop_dispatch(conn, *, kind: str, target: str, prompt: str, request_id: str, actor: str,
                     process_info=None, claude_open=None, codex_connect=None) -> dict:
    if not prompt.strip():
        raise ValidationError("prompt_empty")
    if len(prompt) > WECHAT_MAX_PROMPT_CHARS:
        raise ValidationError("prompt_too_long", detail={"chars": len(prompt), "max": WECHAT_MAX_PROMPT_CHARS})
    if _request_row(conn, request_id) is None:
        since = (datetime.fromisoformat(now()) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        count = conn.execute(
            "SELECT COUNT(*) FROM desktop_requests WHERE origin='wechat' AND created_at>=?", (since,),
        ).fetchone()[0]
        if count >= WECHAT_DISPATCH_PER_HOUR:
            raise ValidationError("dispatch_rate_limited", detail={"limit": WECHAT_DISPATCH_PER_HOUR})
    result = desktop_send(conn, kind=kind, target=target, prompt=prompt, request_id=request_id, actor=actor,
                          origin="wechat", process_info=process_info, claude_open=claude_open,
                          codex_connect=codex_connect)
    return secretary_view(conn, result)


def message_claude(conn, *, target: str, prompt: str, request_id: str, actor: str,
                   process_info=None, claude_open=None) -> dict:
    if actor != "codex":
        raise ValidationError("actor_tool_not_allowed")
    if not prompt.strip():
        raise ValidationError("prompt_empty")
    if len(prompt) > WECHAT_MAX_PROMPT_CHARS:
        raise ValidationError("prompt_too_long", detail={"chars": len(prompt), "max": WECHAT_MAX_PROMPT_CHARS})
    if _request_row(conn, request_id) is None:
        since = (datetime.fromisoformat(now()) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        count = conn.execute(
            "SELECT COUNT(*) FROM desktop_requests WHERE origin='codex' AND created_at>=?", (since,),
        ).fetchone()[0]
        if count >= CODEX_MESSAGE_PER_HOUR:
            raise ValidationError("message_rate_limited", detail={"limit": CODEX_MESSAGE_PER_HOUR})
    return desktop_send(conn, kind="claude", target=target, prompt=prompt, request_id=request_id, actor=actor,
                        origin="codex", process_info=process_info, claude_open=claude_open)


def _enqueue_relay(conn, row, prompt: str) -> None:
    if row["origin"] in ("wechat", "mobile"):
        return
    direction = {"opus": "Claude → Codex" if row["kind"] == "codex" else "Claude → Claude",
                 "gemini": "Gemini → Codex" if row["kind"] == "codex" else "Gemini → Claude",
                 "codex": "Codex → Claude"}.get(row["actor"])
    if direction is None:
        return
    detail = json.loads(row["detail_json"])
    confidential = confidential_cwd(conn, detail.get("cwd"))
    if confidential:
        name = "（机密仓库）"
        body = "（机密仓库，正文不经微信）"
    else:
        name = detail.get("name") or detail.get("thread_id", "")[:8] or row["target"][:8]
        body = prompt
    text = f"[LabOps · {direction}] {name}\n请求：{row['request_id']}\n{body}"
    conn.execute(
        "INSERT OR IGNORE INTO notifications(event_key,task_id,kind,text,status,created_at) "
        "VALUES(?,NULL,'agent_relay',?,'PENDING',?)",
        (f"relay:{row['request_id']}", text, now()),
    )


def confidential_cwd(conn, cwd: str | None) -> bool:
    if not cwd:
        return False
    target = os.path.normcase(os.path.realpath(cwd))
    for row in conn.execute("SELECT path FROM repos WHERE confidential=1"):
        root = os.path.normcase(os.path.realpath(row["path"]))
        if target == root or target.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def secretary_view(conn, payload: dict) -> dict:
    if "sessions" in payload or "threads" in payload:
        items = payload.get("sessions") or payload.get("threads") or []
        for item in items:
            if confidential_cwd(conn, item.get("cwd")):
                item["cwd"] = None
                if "name" in item:
                    item["name"] = None
                item["confidential"] = True
        return payload

    detail = payload.get("detail") or {}
    confidential = confidential_cwd(conn, detail.get("cwd"))
    result = {key: payload.get(key) for key in ("request_id", "kind", "target", "state", "error", "created_at",
                                               "updated_at", "phase", "hint", "replayed")}
    result["name"] = None if confidential else detail.get("name")
    result["reply"] = None if confidential else payload.get("reply")
    if confidential:
        result["confidential"] = True
    return result


def desktop_list(conn, *, kind: str, limit: int = 20, process_info=None) -> dict:
    if kind not in ("claude", "codex"):
        raise ValidationError("invalid_kind")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValidationError("invalid_limit")
    if kind == "claude":
        sessions = desktop_claude.list_sessions(_claude_home(), process_info=process_info or runs._process_info,
                                                limit=limit)
        for session in sessions:
            del session["messaging_socket_path"]
        return {"kind": kind, "sessions": sessions}
    return {"kind": kind, "threads": desktop_codex.list_threads(_codex_home(), limit),
            "note": "listed from rollout files; the thread must be open in Codex Desktop to receive"}


def _age_seconds(timestamp: str) -> float:
    return (datetime.fromisoformat(now()) - datetime.fromisoformat(timestamp)).total_seconds()


def _claude_status(detail, updated_at, process_info) -> dict:
    home = _claude_home()
    path = (Path(detail["transcript_path"]) if detail["transcript_path"]
            else desktop_claude.find_transcript(home, detail["session_id"]))
    scan = {"seen": False, "delivered_at": None, "reply": None}
    if path is not None and path.is_file():
        scan = desktop_claude.scan_transcript(path, detail["baseline_offset"], detail["marker"])
    sessions = desktop_claude.list_sessions(home, process_info=process_info, limit=50)
    live = next((row for row in sessions if row["pid"] == detail["pid"] and row["proc_start"] == detail["proc_start"]),
                None)
    if live is None or live["alive"] is not True:
        phase = "session_gone"
    elif not scan["seen"]:
        phase = "not_seen"
    elif live["status"] != "idle":
        phase = "running"
    else:
        phase = "completed"
    hint = "peer_message_may_be_held_or_refused" if phase == "not_seen" and _age_seconds(updated_at) > 300 else None
    return {"phase": phase, "delivered_at": scan["delivered_at"], "reply": scan["reply"], "hint": hint}


def _codex_status(detail, updated_at) -> dict:
    path = Path(detail["rollout_path"])
    marker = detail.get("marker")
    client_message_id = detail.get("client_user_message_id")
    app_claim = detail.get("app_claim")

    segment_changed = False
    try:
        scan = desktop_codex.scan_rollout(path, detail["baseline_offset"], detail["turn_id"],
                                          marker=marker, client_message_id=client_message_id, include_evidence=True,
                                          app_claim=app_claim)
    except FileNotFoundError:
        active = desktop_codex.find_rollout(_codex_home(), detail["thread_id"])
        if active is None:
            return {"phase": "session_gone", "reply": None, "hint": None}
        # The original byte offset and possibly stale turn acknowledgement refer
        # to the old segment. Only this request's input can identify it here.
        try:
            scan = desktop_codex.scan_rollout(active, 0, None, marker=marker,
                                              client_message_id=client_message_id, app_claim=app_claim)
        except FileNotFoundError:
            return {"phase": "not_seen", "reply": None, "hint": "rollout_segment_changed"}
        segment_changed = True
    if not segment_changed and scan["phase"] not in {"completed", "interrupted"}:
        # Rotation can leave the old segment readable. Rediscover the active
        # same-thread segment even in that case, but carry only evidence already
        # established in the old segment. A running turn may complete after the
        # boundary; an observed/unknown turn may not be promoted by a bare ACK.
        active = desktop_codex.find_rollout(_codex_home(), detail["thread_id"])
        if active is not None and active != path:
            segment_changed = True
            prior_turn = scan["turn_id_observed"] if scan.get("exact_input") else None
            try:
                segment_scan = desktop_codex.scan_rollout(
                    active, 0, prior_turn, marker=marker,
                    client_message_id=client_message_id, app_claim=app_claim,
                    initial_phase=scan["phase"] if prior_turn else None,
                )
            except FileNotFoundError:
                pass  # The next poll will rediscover the active segment.
            else:
                if segment_scan["phase"] != "not_seen" or not scan.get("exact_input"):
                    scan = segment_scan
    scan.pop("exact_input", None)
    hint = None
    if segment_changed and scan["phase"] == "not_seen":
        hint = "rollout_segment_changed"
    elif scan["phase"] == "observed":
        hint = "input_observed_without_new_turn"
    elif scan["phase"] == "not_seen" and _age_seconds(updated_at) > 120:
        hint = "turn_not_started"
    return scan | {"hint": hint}


def desktop_status(conn, *, request_id: str, process_info=None, include_codex_app: bool = True) -> dict:
    row = _request_row(conn, request_id)
    if row is None:
        if include_codex_app:
            from . import codex_delivery

            delivery = codex_delivery.lookup(conn, request_id=request_id)
            if delivery is not None:
                return delivery
        raise ValidationError("request_not_found")
    view = _row_view(row)
    if row["kind"] == "codex" and (row["state"] == "UNKNOWN" or
            row["state"] == "SENDING" and _age_seconds(row["updated_at"]) > 2 * CODEX_SEND_BUDGET_S):
        observation = _codex_status(view["detail"],row["updated_at"])
        evidence = "input_observed" if observation["phase"] in ("observed","running","completed","interrupted") else "send_outcome_unconfirmed"
        return view | observation | {"hint":evidence, "retry_safe":False}
    if row["state"] in ("SENDING", "FAILED"):
        return view | {"phase": None}
    if row["kind"] == "claude":
        return view | _claude_status(view["detail"], row["updated_at"], process_info or runs._process_info)
    return view | _codex_status(view["detail"], row["updated_at"])
