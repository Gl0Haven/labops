"""Read bounded excerpts from desktop threads explicitly shared with the mobile assistant."""
from __future__ import annotations

import io
import json
import os
import re
from datetime import datetime, timezone

from . import desktop, desktop_claude, desktop_codex
from .mobile_thread_shares import discover, in_scope
from .mobile_api import ApiError
from .mobile_chat import SECRET_PATH_RE
from .mobile_native import NativeBindingStore, NativeDeliveryError


_MAX_TARGETS = 12
_WINDOW_BYTES = 2 * 1024 * 1024
_PREVIEW_CHARS = 640
_PRIVATE = re.compile(
    r"(?i)(?:-----BEGIN [^-]*PRIVATE KEY-----|\bBearer\s+[A-Za-z0-9._~+/=-]+|"
    r"\b(?:sk-[\w-]{8,}|gh[pousr]_[\w-]{8,}|github_pat_[\w-]+|"
    r"labops_(?:peer|mobile|bearer)_[\w-]+|native_[\w-]{32,}|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:AKIA|ASIA)[A-Z0-9]{16})|"
    r"""(?:token|secret|client[\s_-]*secret|password|passwd|api[_ -]?key|credential|密钥|密码|令牌)["']?\s*[:：=＝]"""
    r"|(?:client[\s_-]*secret|密钥|密码|令牌)\s*(?:是|为)?\s+[\w+/.=-]{12,})"
)
_BARE_TOKEN = re.compile(r"""^\s*["'\x60]*[a-zA-Z0-9_+/=.-]{32,}["'\x60]*\s*$""")
_LOCATION = re.compile(r"""(?i)(?:[a-z]:[\\/]|\\\\|https?://|file://|(?<!\w)/(?:[\w.-]+/))[^\s"'<>()，。；]*""")
_INTERNAL = re.compile(r"(?i)^\s*(?:# AGENTS\.md instructions|<(?:environment_context|system[-_]reminder|"
                       r"local-command-(?:stdout|stderr|caveat)|command-name|subagent_notification|"
                       r"teammate-message|permissions instructions)(?:\s|>))")


def _display(text):
    if (not isinstance(text, str) or SECRET_PATH_RE.search(text) or _PRIVATE.search(text)
            or _BARE_TOKEN.match(text) or _INTERNAL.match(text)):
        return ""
    text = _LOCATION.sub("[位置已省略]", text).replace("\\", " ")
    return " ".join(text.split())


def _record(line):
    try:
        value = json.loads(line)
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeError, RecursionError):
        return {}


def _source(kind, thread):
    if kind == "codex":
        thread = desktop_codex.normalize_thread_target(thread)
    if not desktop.UUID_RE.fullmatch(thread):
        raise ApiError(503, "thread_source_unavailable")
    if kind == "codex":
        root = desktop._codex_home().resolve() / "sessions"
        pattern = f"**/rollout-*-{thread}*.jsonl*"
        filename = re.compile(rf"rollout-.+-{re.escape(thread)}(?:_[a-f0-9-]{{36}})?\.jsonl(?:\.zst)?", re.I)
    else:
        root = desktop._claude_home().resolve() / "projects"
        pattern = f"*/{thread}.jsonl"
        filename = re.compile(re.escape(f"{thread}.jsonl"), re.I)
    if root.resolve() != root:
        raise ApiError(503, "thread_source_unavailable")
    files = []
    archived = False
    for path in root.glob(pattern):
        if not filename.fullmatch(path.name) or path.resolve() != path:
            continue
        if path.suffix == ".zst":
            archived = True
        elif path.is_file():
            # A linked transcript can otherwise point outside the host's archive.
            stat = path.stat()
            if stat.st_nlink == 1:
                files.append((stat.st_mtime_ns, path))
    if not files or (kind == "claude" and len(files) != 1):
        raise ApiError(503, "thread_source_unavailable")
    return max(files)[1], thread, archived or len(files) > 1


def _messages(candidate, confidential):
    kind, thread, roots = candidate.kind, candidate.thread, candidate.roots
    path, partial = candidate.path, candidate.partial
    if path is None:
        path, thread, partial = _source(kind, thread)
    if path.suffix == ".zst":
        try:
            from compression import zstd
        except ImportError as exc:
            raise ApiError(503, "thread_source_unavailable") from exc
        try:
            with zstd.open(path, "rb", options={zstd.DecompressionParameter.window_log_max: 26}) as archive:
                data = archive.read(_WINDOW_BYTES + 1)
        except (zstd.ZstdError, EOFError, OSError) as exc:
            raise ApiError(503, "thread_source_unavailable") from exc
        # Bound decompression of archived segments. Only complete rows enter the view.
        stream = io.BytesIO(data[:_WINDOW_BYTES])
        partial = len(data) > _WINDOW_BYTES
    else:
        stream = path.open("rb")
        if kind == "codex" and candidate.path is not None:
            partial = any(path.parent.glob(f"rollout-*-{thread}*.jsonl.zst"))
    with stream:
        if kind == "codex":
            header = _record(stream.readline(_WINDOW_BYTES))
            meta = header.get("payload")
            if (header.get("type") != "session_meta" or not isinstance(meta, dict)
                    or str(meta.get("id")).lower() != thread.lower()):
                raise ApiError(503, "thread_source_unavailable")
            if not in_scope(meta.get("cwd"), roots, confidential, candidate.exact_cwd):
                raise ApiError(403, "thread_access_denied")
        start = max(0, stream.seek(0, os.SEEK_END) - _WINDOW_BYTES)
        midline = False
        if start:
            stream.seek(start - 1)
            midline = stream.read(1) != b"\n"
        else:
            stream.seek(0)
        lines = stream.read(_WINDOW_BYTES).split(b"\n")
        previous_cwd = None
        if start and kind == "codex":
            back = min(start, 4 * _WINDOW_BYTES)
            stream.seek(start - back)
            for line in reversed(stream.read(back).split(b"\n")[:-1]):
                if b'"turn_context"' in line:
                    context = _record(line)
                    if context.get("type") == "turn_context" and isinstance(context.get("payload"), dict):
                        previous_cwd = context["payload"].get("cwd")
                        break
    # Skip incomplete writes and the partial leading line after a seek.
    partial |= bool(start or lines[-1])
    current_repo = not start or in_scope(previous_cwd, roots, confidential, candidate.exact_cwd)
    results = []
    for line in lines[int(midline):-1]:
        row = _record(line)
        kind_of_row = row.get("type")
        if kind == "claude":
            if (kind_of_row not in ("assistant", "user") or row.get("sessionId") != thread
                    or row.get("isSidechain") or row.get("isMeta") or row.get("isCompactSummary")
                    or not in_scope(row.get("cwd"), roots, confidential, candidate.exact_cwd)):
                continue
            message = row.get("message")
            if not isinstance(message, dict) or message.get("role") != kind_of_row:
                continue
            role, raw = kind_of_row, desktop_claude._text(message.get("content"))
        else:
            payload = row.get("payload")
            if not isinstance(payload, dict):
                continue
            if kind_of_row == "turn_context":
                current_repo = in_scope(payload.get("cwd"), roots, confidential, candidate.exact_cwd)
            if kind_of_row != "event_msg" or not current_repo:
                continue
            event_type = payload.get("type")
            if event_type == "item_completed":
                item = payload.get("item")
                if (not isinstance(item, dict) or item.get("type") not in ("UserMessage", "AgentMessage")
                        or item.get("phase") not in (None, "commentary", "final", "final_answer")):
                    continue
                role = "user" if item["type"] == "UserMessage" else "assistant"
                blocks = item.get("content")
                if not isinstance(blocks, list):
                    continue
                raw = "\n".join(b["text"] for b in blocks if isinstance(b, dict)
                                and b.get("type") in ("text", "Text") and isinstance(b.get("text"), str))
            elif event_type in ("user_message", "agent_message") and payload.get("phase") in (
                    None, "commentary", "final", "final_answer"):
                role = "user" if event_type == "user_message" else "assistant"
                raw = payload.get("message")
            else:
                continue
        safe = _display(raw)
        if safe:
            stamp = row.get("timestamp")
            try:
                when = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
                stamp = when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if when and when.tzinfo else None
            except (ValueError, OSError, OverflowError):
                stamp = None
            results.append((role, safe, stamp))
    return reversed(results), partial


def _candidates(api, device, *, kind=None, target_id=None):
    if not api.gateway.credentials.device_active(device):
        raise ApiError(403, "device_revoked")
    try:
        eligible = []
        bindings = [] if target_id and target_id.startswith("history_") else [
            b for b in NativeBindingStore(api.root).read()["bindings"]
            if b["deviceId"] == device and b.get("allowThreadRead")
            and target_id in (None, b["targetId"])
        ]
        granted = {row["targetId"]: row for row in api.relay.targets(device)["items"] if row["granted"]} if bindings else {}
        for binding in bindings:
            target = granted.get(binding["targetId"])
            if target and (target["kind"], target["threadId"]) == (binding["kind"], binding["threadId"]):
                eligible.append((binding, target))
        return discover(api, device, eligible, kind=kind, target_id=target_id)
    except (NativeDeliveryError, OSError, RuntimeError) as exc:
        raise ApiError(503, "thread_source_unavailable") from exc


def _public_target(candidate):
    return candidate.public() | {"alias": _display(candidate.alias)[:96] or candidate.kind.capitalize()}


def list_threads(api, device, *, kind=None, query="", limit=12, offset=0):
    """Page through the device's readable targets. Relay uses a separate target list."""
    if (kind not in (None, "codex", "claude") or not isinstance(query, str) or len(query) > 160
            or "\0" in query or type(limit) is not int or not 1 <= limit <= 12
            or type(offset) is not int or not 0 <= offset <= 10000):
        raise ApiError(400, "invalid_thread_query")
    candidates, _, partial = _candidates(api, device, kind=kind)
    query = query.strip().casefold()
    rows = []
    for target in candidates:
        row = _public_target(target)
        if ((kind is None or kind == target.kind)
                and (query in row["alias"].casefold() or query in target.repo_id.casefold())):
            rows.append(row)
    end = offset + limit
    return {"items": rows[offset:end], "nextOffset": end if end < len(rows) else None, "partial": partial}


def query_threads(api, device, *, kind=None, query="", target_id=None, limit=6, offset=0):
    """Search recent shared threads or page through one exact readable target."""
    if (kind not in (None, "claude", "codex") or not isinstance(query, str)
            or len(query) > 160 or "\0" in query or (not query.strip() and not target_id)
            or (target_id is not None and (not isinstance(target_id, str) or not target_id or len(target_id) > 80))
            or type(limit) is not int or not 1 <= limit <= 12 or type(offset) is not int or not 0 <= offset <= 10000):
        raise ApiError(400, "invalid_thread_query")
    eligible, confidential, partial = _candidates(api, device, kind=kind, target_id=target_id)
    if target_id is not None:
        eligible = [item for item in eligible if item.target_id == target_id]
        if not eligible:
            raise ApiError(403, "thread_access_denied")
        partial = False
    query = query.strip().lower()
    items = []
    matched = 0
    opened = 0
    partial |= len(eligible) > _MAX_TARGETS
    source_missing = False
    for candidate in eligible[:_MAX_TARGETS]:
        try:
            messages, clipped = _messages(candidate, confidential)
        except (OSError, RuntimeError, ApiError) as exc:
            if isinstance(exc, ApiError) and exc.code == "thread_access_denied":
                continue
            source_missing = partial = True
            continue
        opened += 1
        partial |= clipped
        for role, text, stamp in messages:
            index = text.lower().find(query)
            if index < 0:
                continue
            matched += 1
            if matched <= offset:
                continue
            if len(items) == limit:
                next_offset = offset + limit
                return {"items": items, "nextOffset": next_offset if next_offset <= 10000 else None,
                        "partial": partial or next_offset > 10000}
            start = max(0, index - 100)
            excerpt = text[start:start + _PREVIEW_CHARS]
            items.append(_public_target(candidate) | {"role": role,
                         "text": ("…" if start else "") + excerpt + ("…" if start + len(excerpt) < len(text) else "")})
            if stamp:
                items[-1]["messageAt"] = stamp
    if eligible and not opened:
        if source_missing:
            raise ApiError(503, "thread_source_unavailable")
        raise ApiError(403, "thread_access_denied")
    return {"items": items, "nextOffset": None, "partial": partial}
