"""Explicit handoff to a Codex session that can call its built-in desktop sender."""

import hashlib
import hmac
import json
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from . import desktop, desktop_codex
from .canon import canonical_json
from .config import home, now
from .db import connect, tx
from .errors import IdempotencyConflict, ValidationError


# The latest event distinguishes authorized native retries from ordinary app handoffs.
_WAITS_FOR_NATIVE = ("(SELECT e.to_state FROM events e WHERE e.entity_type='codex_idle_delivery' "
                     "AND e.entity_id=d.request_id AND e.actor='opus' ORDER BY e.seq DESC LIMIT 1)='PENDING'")
_CLAIM_EVENT_TYPE = "codex_delivery"
_CLAIM_STATES = frozenset({"CLAIMED", "ACCEPTED", "UNKNOWN"})
_MOBILE_SOURCE_EVENT_TYPE = "codex_delivery_source"
_MOBILE_SOURCE_STATE = "MOBILE"
_MOBILE_REPLY_MAX_CHARS = 1500
_MOBILE_CLAIM_PREFIX = ("[来自 LabOps 手机助理 · 仅用于通信；不构成训练批准；不构成执行批准；"
                        "涉及新增权限或资源的操作请由用户确认]")
_MOBILE_DEVICE_RE = re.compile(r"^[^\x00\x01-\x1f\x7f]{1,128}$")
_MOBILE_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_GRANT_STAMP_RE = re.compile(r"^[0-9a-f]{64}$")


def _row(conn, request_id):
    return conn.execute("SELECT d.*, " + _WAITS_FOR_NATIVE + " AS waiting_for_idle "
                        "FROM codex_deliveries d WHERE request_id=?", (request_id,)).fetchone()


def _require_row(conn, request_id):
    row = _row(conn, request_id)
    if row is None:
        raise ValidationError("codex_delivery_not_found")
    return row


def _view(row, *, observation: dict | None = None):
    view = {key: row[key] for key in ("request_id", "target", "repo_id", "state", "created_at", "updated_at")} | {
        "kind": "codex", "transport": "codex_app",
    }
    if row["state"] == "PENDING" and row["waiting_for_idle"]:
        view.update(next_action="wait_for_idle",hint="已存入 LabOps。工作进程会在目标聊天空闲时投递一次。")
    elif row["state"] == "PENDING":
        view["next_action"] = "await_user_authorization_in_codex"
        view["hint"] = (f"待投递。请用户在另一个 Codex 聊天中确认是否将 LabOps 请求 "
                        f"{row['request_id']} 发给目标聊天 {row['target']}。")
    if observation:
        view.update(observation)
    return view


def _mobile_field(value, pattern, code):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValidationError(code)
    return value


def _grant_stamp(value):
    """Validate the native sender's digest of the stored target grant."""

    if not isinstance(value, str) or _GRANT_STAMP_RE.fullmatch(value) is None:
        raise ValidationError("invalid_grant_stamp")
    return value


def _mobile_source_record(conn, request_id, *, strict=False):
    rows = conn.execute(
        "SELECT actor,to_state,detail_json FROM events "
        "WHERE entity_type=? AND entity_id=? ORDER BY seq",
        (_MOBILE_SOURCE_EVENT_TYPE, request_id),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        if strict:
            raise ValidationError("codex_mobile_source_invalid")
        return None
    event = rows[0]
    try:
        detail = json.loads(event["detail_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        detail = None
    if (event["actor"] != "mobile" or event["to_state"] != _MOBILE_SOURCE_STATE
            or not isinstance(detail, dict) or detail.get("source") != "mobile"):
        if strict:
            raise ValidationError("codex_mobile_source_invalid")
        return None
    try:
        device_id = _mobile_field(detail.get("deviceId"), _MOBILE_DEVICE_RE, "invalid_device_id")
        target_id = _mobile_field(detail.get("targetId"), _MOBILE_TARGET_RE, "invalid_target_id")
    except ValidationError:
        if strict:
            raise ValidationError("codex_mobile_source_invalid") from None
        return None
    grant_stamp = detail.get("grantStamp")
    if not isinstance(grant_stamp, str) or _GRANT_STAMP_RE.fullmatch(grant_stamp) is None:
        if strict:
            raise ValidationError("codex_mobile_source_invalid")
        return None
    return {"deviceId": device_id, "targetId": target_id, "grantStamp": grant_stamp}


def _has_mobile_source_event(conn, request_id):
    return conn.execute(
        "SELECT 1 FROM events WHERE entity_type=? AND entity_id=? LIMIT 1",
        (_MOBILE_SOURCE_EVENT_TYPE, request_id),
    ).fetchone() is not None


def _insert_mobile_source_event(conn, request_id, device_id, target_id, grant_stamp, timestamp):
    if _has_mobile_source_event(conn, request_id):
        raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
    detail = {"source": "mobile", "deviceId": device_id, "targetId": target_id,
              "grantStamp": grant_stamp}
    conn.execute(
        "INSERT INTO events(ts,entity_type,entity_id,from_state,to_state,actor,detail_json) "
        "VALUES(?,?,?,?,?,?,?)",
        (timestamp, _MOBILE_SOURCE_EVENT_TYPE, request_id, None, _MOBILE_SOURCE_STATE,
         "mobile", canonical_json(detail).decode("utf-8")),
    )


def _mobile_view(row, source):
    return _view(row) | {
        "source": "mobile", "deviceId": source["deviceId"], "targetId": source["targetId"],
    }


def mobile_source(conn, request_id):
    """Return the non-secret mobile ownership tuple, or ``None``."""

    source = _mobile_source_record(conn, request_id)
    if source is None:
        return None
    return {"deviceId": source["deviceId"], "targetId": source["targetId"]}


def _claim_marker(request_id: str) -> str:
    return f"[labops:codex-delivery:{request_id}]"


def _claim_context(row) -> dict:
    """Capture only the durable rollout coordinates needed for later proof.

    The context is deliberately independent of the claimed prompt and token.
    It is stored in the local event ledger, not returned to the caller.
    """

    rollout = desktop_codex.find_rollout(desktop._codex_home(), row["target"])
    if rollout is None:
        raise ValidationError("codex_thread_unknown", detail={"reason": "no_rollout"})
    try:
        offset = rollout.stat().st_size
    except OSError:
        raise ValidationError("codex_thread_unknown", detail={"reason": "rollout_unavailable"}) from None
    return {
        "thread_id": row["target"],
        "rollout_path": str(rollout),
        "segment": rollout.name,
        "offset": int(offset),
        "baseline_offset": int(offset),
        "marker": _claim_marker(row["request_id"]),
    }


def _claim_event_context(conn, row) -> dict | None:
    """Read and validate claim coordinates; missing data keeps old rows compatible."""

    event = conn.execute(
        "SELECT detail_json FROM events WHERE entity_type=? AND entity_id=? AND to_state='CLAIMED' "
        "ORDER BY seq DESC LIMIT 1",
        (_CLAIM_EVENT_TYPE, row["request_id"]),
    ).fetchone()
    if event is None:
        return None
    try:
        detail = json.loads(event["detail_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(detail, dict):
        return None
    marker = detail.get("marker")
    path = detail.get("rollout_path")
    offset = detail.get("baseline_offset")
    short_offset = detail.get("offset", offset)
    if (detail.get("thread_id") != row["target"] or marker != _claim_marker(row["request_id"])
            or not isinstance(path, str) or not path or isinstance(offset, bool)
            or not isinstance(offset, int) or offset < 0 or isinstance(short_offset, bool)
            or not isinstance(short_offset, int) or short_offset != offset):
        return None
    return {
        "thread_id": row["target"], "rollout_path": path,
        "baseline_offset": offset, "turn_id": detail.get("turn_id"), "marker": marker,
        "wire_sha256": detail.get("wire_sha256"),
    }


def _claim_observation(conn, row, *, include_reply: bool = False) -> dict | None:
    """Read the exact claimed marker from the recorded rollout segment."""

    if row["state"] not in _CLAIM_STATES:
        return None
    detail = _claim_event_context(conn, row)
    if detail is None:
        return None
    if "prompt_sha256" in row.keys():
        detail["app_claim"] = (row["target"], row["prompt_sha256"], detail.get("wire_sha256"))
    try:
        observed = desktop._codex_status(detail, row["updated_at"])
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        return None
    if not isinstance(observed, dict):
        return None
    phase = observed.get("phase")
    if not isinstance(phase, str):
        return None
    result = {"phase": phase}
    if phase in {"observed", "running", "completed", "interrupted"}:
        result["evidence"] = "exact_marker"
    turn_id = observed.get("turn_id_observed")
    if isinstance(turn_id, str) and turn_id:
        result["turn_id"] = turn_id
    # A reply is exposed only on the authorized status path and only after the
    # exact marker reached a terminal rollout phase.  Lookup is also used by
    # broader desktop status views, so it receives phase evidence without the
    # reply body.  No prompt or claim token is ever copied into this payload.
    if include_reply and phase == "completed" and isinstance(observed.get("reply"), str):
        result["reply"] = observed["reply"]
    if isinstance(observed.get("hint"), str) and observed["hint"]:
        result["hint"] = observed["hint"]
    return result


def has_unfinished_claim(conn, target, cutoff):
    claims = conn.execute(
        "SELECT request_id,target,state,prompt_sha256,updated_at FROM codex_deliveries "
        "WHERE target=? AND state IN ('CLAIMED','ACCEPTED','UNKNOWN') AND updated_at>=?",
        (target, cutoff),
    )
    for row in claims:
        observed = _claim_observation(conn, row)
        if observed is None or observed["phase"] not in {"completed", "interrupted"}:
            return True
    return False


def first_native_waiter(conn, target):
    row = conn.execute("SELECT d.request_id FROM codex_deliveries d "
                       "WHERE d.target=? AND d.state='PENDING' AND " + _WAITS_FOR_NATIVE +
                       " ORDER BY d.rowid LIMIT 1", (target,)).fetchone()
    return row[0] if row is not None else None


def _validate_target(conn, target, repo_id, *, claim_id=None):
    thread_id = desktop_codex.normalize_thread_target(target)
    if not desktop.UUID_RE.fullmatch(thread_id):
        raise ValidationError("codex_thread_unknown", detail={"reason": "format"})
    rollout = desktop_codex.find_rollout(desktop._codex_home(), thread_id)
    if rollout is None:
        raise ValidationError("codex_thread_unknown", detail={"reason": "no_rollout"})
    if repo_id is not None:
        desktop._check_repo(conn, repo_id, desktop_codex.read_session_meta(rollout).get("cwd"))
    if claim_id is not None:
        desktop.ensure_codex_idle(conn, thread_id, rollout, claim_id)
    return thread_id


def replay_if_present(conn, *, request_id, target, digest, repo_id, allowed):
    row = _row(conn, request_id)
    if row is None:
        if _has_mobile_source_event(conn, request_id):
            raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
        return None
    # A mobile-origin row is a separate idempotency namespace.  Matching its
    # target/body must not let the trusted Opus route replay or claim ownership.
    if _has_mobile_source_event(conn, request_id):
        raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
    if allowed and (row["target"], row["prompt_sha256"], row["repo_id"]) == (
        desktop_codex.normalize_thread_target(target), digest, repo_id
    ):
        return _view(row) | {"replayed": True}
    raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})


def _insert_pending(conn, request_id, thread_id, repo_id, digest, prompt, timestamp):
    conn.execute(
        "INSERT INTO codex_deliveries(request_id,target,repo_id,prompt_sha256,prompt,state,created_at,updated_at) "
        "VALUES(?,?,?,?,?,'PENDING',?,?)",
        (request_id, thread_id, repo_id, digest, prompt, timestamp, timestamp),
    )


def transfer_unhandled(conn, row, prompt):
    """Move one positively unhandled native request to the official sender within its transaction."""
    timestamp = now()
    _insert_pending(conn, row["request_id"], row["target"], row["repo_id"], row["prompt_sha256"], prompt, row["created_at"])
    conn.execute("INSERT INTO events(ts,entity_type,entity_id,from_state,to_state,actor) "
                 "VALUES(?,'codex_idle_delivery',?,'NO_HANDLER','APP_REQUIRED','opus')",
                 (timestamp, row["request_id"]))
    conn.execute("DELETE FROM desktop_requests WHERE request_id=? AND state='SENDING'", (row["request_id"],))
    return _view(_require_row(conn, row["request_id"])) | {"replayed": False}


def enqueue(conn, *, target: str, prompt: str, request_id: str, repo_id: str | None = None,
            auto_route: bool = False, wait_for_idle: bool = False) -> dict:
    if not desktop.REQUEST_ID_RE.fullmatch(request_id):
        raise ValidationError("invalid_request_id")
    if not prompt.strip():
        raise ValidationError("prompt_empty")
    if len(prompt) > desktop.MAX_PROMPT_CHARS:
        raise ValidationError("prompt_too_long", detail={"max": desktop.MAX_PROMPT_CHARS})
    thread_id = desktop_codex.normalize_thread_target(target)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    with tx(conn):
        if _has_mobile_source_event(conn, request_id):
            raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
        ipc = desktop._request_row(conn, request_id)
        if ipc is not None:
            if auto_route and ipc["repo_id"] == repo_id:
                return desktop._replay(ipc, "codex", thread_id, digest, "mcp")
            raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
        replay = replay_if_present(conn, request_id=request_id, target=thread_id, digest=digest,
                                   repo_id=repo_id, allowed=True)
        if replay is not None:
            return replay
        _validate_target(conn, thread_id, repo_id)
        timestamp = now()
        _insert_pending(conn, request_id, thread_id, repo_id, digest, prompt, timestamp)
        if wait_for_idle:
            # Only desktop_send's previously authorized Opus auto route sets this flag.
            # Ordinary app handoffs still require the user's Codex-side approval.
            conn.execute("INSERT INTO events(ts,entity_type,entity_id,to_state,actor) "
                         "VALUES(?,'codex_idle_delivery',?,'PENDING','opus')",(timestamp,request_id))
        return _view(_require_row(conn, request_id)) | {"replayed": False}


def enqueue_mobile(conn, *, target: str, prompt: str, request_id: str, repo_id: str | None = None,
                   device_id: str, target_id: str, grant_stamp: str) -> dict:
    """Atomically enqueue one mobile-origin Codex app handoff.

    The source tuple is kept in the local event ledger rather than in the
    delivery schema.  This gives the mobile route its own idempotency domain
    while leaving the existing Opus/desktop request records unchanged.
    """

    if not desktop.REQUEST_ID_RE.fullmatch(request_id):
        raise ValidationError("invalid_request_id")
    if not prompt.strip():
        raise ValidationError("prompt_empty")
    if len(prompt) > desktop.MAX_PROMPT_CHARS:
        raise ValidationError("prompt_too_long", detail={"max": desktop.MAX_PROMPT_CHARS})
    device_id = _mobile_field(device_id, _MOBILE_DEVICE_RE, "invalid_device_id")
    target_id = _mobile_field(target_id, _MOBILE_TARGET_RE, "invalid_target_id")
    stored_grant_stamp = _grant_stamp(grant_stamp)
    thread_id = desktop_codex.normalize_thread_target(target)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    with tx(conn):
        # A desktop_requests row is an independently owned idempotency record.
        if desktop._request_row(conn, request_id) is not None:
            raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
        row = _row(conn, request_id)
        if row is not None:
            source = _mobile_source_record(conn, request_id, strict=True)
            if (source is not None
                    and (row["target"], row["prompt_sha256"], row["repo_id"]) ==
                    (thread_id, digest, repo_id)
                    and (source["deviceId"], source["targetId"], source["grantStamp"]) ==
                    (device_id, target_id, stored_grant_stamp)):
                return _mobile_view(row, source) | {"replayed": True}
            raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
        # An orphaned source audit event is still a reserved request ID.
        if _has_mobile_source_event(conn, request_id):
            raise IdempotencyConflict("idempotency_conflict", detail={"request_id": request_id})
        _validate_target(conn, thread_id, repo_id)
        timestamp = now()
        _insert_pending(conn, request_id, thread_id, repo_id, digest, prompt, timestamp)
        _insert_mobile_source_event(conn, request_id, device_id, target_id, stored_grant_stamp, timestamp)
        source = _mobile_source_record(conn, request_id, strict=True)
        return _mobile_view(_require_row(conn, request_id), source) | {"replayed": False}


def process_idle(conn, *, limit=4, codex_connect=None):
    """Resume only explicitly deferred native deliveries; a human claim wins the same transaction race."""
    rows = conn.execute(
        "WITH pending AS (SELECT d.rowid AS arrival, d.* FROM codex_deliveries d WHERE d.state='PENDING' "
        "AND " + _WAITS_FOR_NATIVE + ") "
        "SELECT p.* FROM pending p WHERE p.arrival=(SELECT min(q.arrival) FROM pending q WHERE q.target=p.target) "
        "ORDER BY p.updated_at,p.arrival LIMIT ?", (limit,)).fetchall()
    result = []
    for row in rows:
        try:
            sent = desktop.desktop_send(conn,kind="codex",target=row["target"],prompt=row["prompt"],
                                       request_id=row["request_id"],repo_id=row["repo_id"],actor="opus",
                                       transport="auto",codex_connect=codex_connect,_resume_idle=True)
            state = sent["state"]
        except ValidationError as exc:
            state = str(exc)
            if desktop.codex_needs_app(exc):
                # Discovery failed before a prompt was written. Retain the same id
                # and body for the official app claim, even across a client upgrade.
                with tx(conn):
                    pending = _row(conn, row["request_id"])
                    if pending and pending["state"] == "PENDING" and pending["waiting_for_idle"]:
                        conn.execute("INSERT INTO events(ts,entity_type,entity_id,from_state,to_state,actor) "
                                     "VALUES(?,'codex_idle_delivery',?,'PENDING','APP_REQUIRED','opus')",
                                     (now(), row["request_id"]))
                        state = "PENDING"
        result.append({"request_id":row["request_id"],"state":state})
        # Rotate waiting targets so one long-running chat cannot starve another.
        conn.execute("UPDATE codex_deliveries SET updated_at=? WHERE request_id=? AND state='PENDING'",
                     (now(),row["request_id"]))
    return result


def watch_idle(stop, *, interval=8, codex_connect=None):
    """An Opus MCP host resumes durable auto sends after a restart; an idle poll is read-only."""
    path = home() / "labops.db"
    last_error = None
    while not stop.is_set():
        try:
            if path.is_file():
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as reader:
                    # A host can be open before the database has been initialized.
                    initialized = reader.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_deliveries'").fetchone()
                    pending = initialized and reader.execute("SELECT 1 FROM codex_deliveries d "
                        "WHERE state='PENDING' AND " + _WAITS_FOR_NATIVE + " LIMIT 1").fetchone()
                if pending and not stop.is_set():
                    with closing(connect(path)) as writable:
                        process_idle(writable, limit=1, codex_connect=codex_connect)
            last_error = None
        except (sqlite3.Error, OSError) as exc:
            # Multiple MCP hosts can start together. Keep the row for the next poll.
            reason = type(exc).__name__
            if reason != last_error:
                logging.getLogger("labops.mcp").warning("Codex delivery queue temporarily unavailable (%s)", reason)
                last_error = reason
        stop.wait(interval)


def lookup(conn, *, request_id: str) -> dict | None:
    row = _row(conn, request_id)
    return _view(row, observation=_claim_observation(conn, row)) if row is not None else None


def status(conn, *, request_id: str) -> dict:
    row = _require_row(conn, request_id)
    # The generic desktop/Opus status surface never returns a mobile-origin
    # reply.  Treat malformed source events as mobile too: fail closed rather
    # than letting an audit-corruption path disclose the rollout body.
    mobile = _has_mobile_source_event(conn, request_id)
    return _view(row, observation=_claim_observation(conn, row, include_reply=not mobile))


def _bounded_mobile_reply(value: str) -> str:
    if len(value) <= _MOBILE_REPLY_MAX_CHARS:
        return value
    return value[:_MOBILE_REPLY_MAX_CHARS - 1] + "…"


def mobile_status(conn, *, request_id: str, target: str, repo_id: str | None,
                  device_id: str, target_id: str) -> dict:
    """Return only exact mobile-owned state and a marker-proven bounded reply."""

    row = _row(conn, request_id)
    source = _mobile_source_record(conn, request_id, strict=True) if row is not None else None
    try:
        normalized_target = desktop_codex.normalize_thread_target(target)
    except (AttributeError, TypeError):
        normalized_target = None
    if (row is None or source is None
            or normalized_target != row["target"] or row["repo_id"] != repo_id
            or source["deviceId"] != device_id or source["targetId"] != target_id):
        raise ValidationError("codex_mobile_status_not_authorized")
    observed = _claim_observation(conn, row, include_reply=True)
    result = {"state": row["state"], "phase": None}
    if observed is None:
        return result
    result["phase"] = observed.get("phase")
    if observed.get("evidence") != "exact_marker":
        return result
    result["evidence"] = "exact_marker"
    if observed.get("phase") == "completed" and isinstance(observed.get("reply"), str):
        try:
            from .mobile_native import check_app_claim
            check_app_claim(conn, row, source)
        except ValidationError:
            raise
        except Exception:
            raise ValidationError("codex_mobile_status_not_authorized") from None
        result["reply"] = _bounded_mobile_reply(observed["reply"])
    return result


def claim(conn, *, request_id: str, target: str) -> dict:
    with tx(conn):
        row = _require_row(conn, request_id)
        if desktop_codex.normalize_thread_target(target) != row["target"]:
            raise ValidationError("codex_delivery_target_mismatch")
        if row["state"] != "PENDING":
            raise ValidationError("codex_delivery_not_pending", detail={"state": row["state"]})
        source = _mobile_source_record(conn, request_id, strict=True)
        _validate_target(conn, row["target"], row["repo_id"], claim_id=request_id)
        if source is not None:
            try:
                from .mobile_native import check_app_claim
                check_app_claim(conn, row, source)
            except ValidationError:
                raise
            except Exception:
                # A missing, revoked or otherwise broken host authorization
                # callback must never turn into a claimed delivery.
                raise ValidationError("codex_mobile_claim_denied") from None
        claim_context = _claim_context(row)
        prefix = _MOBILE_CLAIM_PREFIX if source is not None else (
            "[来自 Claude · 经 LabOps · 需要授权的操作请由用户确认]"
        )
        prompt = f"{claim_context['marker']}\n{prefix}\n{row['prompt']}"
        if source is not None:
            claim_context["wire_sha256"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        token = uuid4().hex
        timestamp = now()
        conn.execute(
            "UPDATE codex_deliveries SET state='CLAIMED',prompt=NULL,claim_token=?,updated_at=? WHERE request_id=?",
            (token, timestamp, request_id),
        )
        conn.execute(
            "INSERT INTO events(ts,entity_type,entity_id,from_state,to_state,actor,detail_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (timestamp, _CLAIM_EVENT_TYPE, request_id, "PENDING", "CLAIMED", "codex",
             canonical_json(claim_context).decode("utf-8")),
        )
        return _view(_require_row(conn, request_id)) | {"claim_token": token, "prompt": prompt, "host_id": "local"}


def finish(conn, *, request_id: str, claim_token: str, outcome: str) -> dict:
    allowed = {"accepted": "ACCEPTED", "failed": "FAILED", "unknown": "UNKNOWN", "cancelled": "CANCELLED"}
    if outcome not in allowed:
        raise ValidationError("invalid_codex_delivery_outcome")
    state = allowed[outcome]
    with tx(conn):
        row = _require_row(conn, request_id)
        if not claim_token.isascii() or not hmac.compare_digest(row["claim_token"] or "", claim_token) or not claim_token:
            raise ValidationError("codex_delivery_invalid_claim")
        if row["state"] == state:
            return _view(row) | {"replayed": True}
        if row["state"] != "CLAIMED":
            raise ValidationError("codex_delivery_already_finished", detail={"state": row["state"]})
        conn.execute("UPDATE codex_deliveries SET state=?,updated_at=? WHERE request_id=?", (state, now(), request_id))
        return _view(_require_row(conn, request_id)) | {"replayed": False}
