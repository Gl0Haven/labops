import errno
import hashlib
import json
import queue
import re
import struct
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import desktop
from .errors import ValidationError

_MAX_FRAME_BYTES = 32 * 1024 * 1024


class IpcTimeout(Exception):
    pass


class IpcError(Exception):
    pass


class IpcClient:
    def __init__(self, stream):
        self.stream = stream
        self.client_id: str | None = None
        self.last_response: dict = {}  # full envelope of the last successful response
        self._queue = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()

    def _read_exact(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            part = self.stream.read(size - len(data))
            if not part:
                break
            data.extend(part)
        return bytes(data)

    def _reader(self) -> None:
        try:
            while True:
                header = self._read_exact(4)
                if len(header) < 4:
                    break
                length = struct.unpack("<I", header)[0]
                if length > _MAX_FRAME_BYTES:
                    self._queue.put(("error", "frame_too_large"))
                    return
                body = self._read_exact(length)
                if len(body) < length:
                    break
                try:
                    frame = json.loads(body.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(frame, dict):
                    self._queue.put(("frame", frame))
        except OSError:
            pass
        self._queue.put(("eof", None))

    def _send(self, frame: dict) -> None:
        body = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        payload = struct.pack("<I", len(body)) + body
        try:
            if self.stream.write(payload) != len(payload):
                raise OSError("short IPC write")
        except OSError:
            raise IpcError("write") from None

    def request(self, method, params, *, version=1, target=None, timeout=20.0) -> dict:
        request_id = str(uuid4())
        envelope = {"type": "request", "requestId": request_id, "method": method, "params": params,
                    "sourceClientId": self.client_id or "initializing-client", "version": version}
        if target:
            envelope["targetClientId"] = target
        self._send(envelope)

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IpcTimeout
            try:
                kind, frame = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise IpcTimeout from None
            if kind != "frame":
                raise IpcError(frame or "closed")
            if frame.get("type") == "response" and frame.get("requestId") == request_id:
                if frame.get("resultType") == "success":
                    self.last_response = frame
                    return frame.get("result") or {}
                raise IpcError(str(frame.get("error"))[:200])
            if frame.get("type") == "client-discovery-request":
                # Codex 26.1111.9664 asks every client whether it can handle a routed request and
                # waits up to timeoutMs for the answer; we never handle any (DESK-3).
                self._send({"type": "client-discovery-response", "requestId": frame.get("requestId"),
                            "response": {"canHandle": False}})
                continue
            if frame.get("type") == "request":
                response = {"type": "response", "requestId": frame.get("requestId"),
                            "sourceClientId": self.client_id}
                if frame.get("method") == "client-discovery-request":
                    response.update(resultType="success", result={"canHandle": False})
                else:
                    response.update(resultType="error", error="no-handler-for-request")
                self._send(response)


class _PolledPipe:
    """Duplex stream over a synchronous Windows pipe handle.

    Windows serializes I/O on a handle opened without FILE_FLAG_OVERLAPPED: while the reader
    thread sits in a blocking ReadFile, WriteFile from the caller cannot proceed. Reads therefore
    poll PeekNamedPipe and only call ReadFile for bytes already available, so no read ever blocks.
    """

    POLL_S = 0.01

    def __init__(self, raw):
        import msvcrt

        self._raw = raw
        self._handle = msvcrt.get_osfhandle(raw.fileno())
        self._closed = False

    def read(self, size: int) -> bytes:
        import _winapi

        while not self._closed:
            try:
                available, _left = _winapi.PeekNamedPipe(self._handle, 0)
                if available:
                    data, _err = _winapi.ReadFile(self._handle, min(size, available))
                    return data
            except OSError:
                return b""
            time.sleep(self.POLL_S)
        return b""

    def write(self, data: bytes) -> int:
        return self._raw.write(data)

    def close(self) -> None:
        self._closed = True
        self._raw.close()


def connect(pipe_path: str) -> IpcClient:
    try:
        stream = open(pipe_path, "r+b", buffering=0)
    except OSError as exc:
        # FileIO may preserve only errno for a Windows pipe open failure.
        winerror = getattr(exc, "winerror", None)
        if winerror is not None:
            reason = {2: "pipe_not_found", 3: "pipe_not_found", 5: "access_denied",
                      231: "pipe_busy"}.get(winerror, "open_failed")
        else:
            reason = {errno.ENOENT: "pipe_not_found", errno.EACCES: "access_denied",
                      errno.EPERM: "access_denied", errno.EBUSY: "pipe_busy"}.get(exc.errno, "open_failed")
        detail = {"reason": reason}
        if exc.errno is not None:
            detail["errno"] = exc.errno
        if winerror is not None:
            detail["winerror"] = winerror
        raise ValidationError("codex_ipc_unavailable", detail=detail) from None
    return IpcClient(_PolledPipe(stream))


def find_rollout(codex_home: Path, thread_id: str) -> Path | None:
    """Return the rollout file Codex is currently appending to for this thread.

    Long-lived threads are split: older segments are compressed to .jsonl.zst and the active
    one is named rollout-<ts>-<thread>_<segment>.jsonl. Only uncompressed files can receive new
    events, so pick the newest of those whose first line names this thread.
    """
    name_re = re.compile(rf"^rollout-.+-{re.escape(thread_id)}(?:_[0-9a-f-]{{36}})?\.jsonl$", re.I)
    candidates = []
    for path in (codex_home / "sessions").rglob(f"rollout-*-{thread_id}*.jsonl"):
        if name_re.fullmatch(path.name):
            try:
                candidates.append((path.stat().st_mtime_ns, path))
            except FileNotFoundError:
                continue  # The desktop can rotate a segment during discovery.
    for _, path in sorted(candidates, reverse=True):
        if str(read_session_meta(path).get("id") or "").lower() == thread_id.lower():
            return path
    return None


def normalize_thread_target(target: str) -> str:
    """Accept codex://threads/<id> links as well as the bare thread id."""
    value = target.strip()
    match = re.match(r"^codex://threads/([^/?#]+)", value, re.I)
    return (match[1] if match else value).lower()


def read_session_meta(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as source:
            record = json.loads(source.readline())
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return {}
    return {key: payload.get(key) for key in ("id", "cwd", "cli_version")}


def list_threads(codex_home: Path, limit: int) -> list[dict]:
    paths = (codex_home / "sessions").rglob("rollout-*.jsonl")
    recent = sorted(((path.stat().st_mtime, path) for path in paths), key=lambda item: item[0], reverse=True)
    threads = []
    seen = set()
    for modified, path in recent:
        if len(threads) >= limit:
            break
        meta = read_session_meta(path)
        thread_id = meta.get("id") or path.stem[-36:]
        if thread_id in seen:  # a split thread has several segment files; list it once
            continue
        seen.add(thread_id)
        threads.append({"thread_id": thread_id, "cwd": meta.get("cwd"),
                        "cli_version": meta.get("cli_version"),
                        "updated_at": datetime.fromtimestamp(modified, timezone.utc).isoformat().replace("+00:00", "Z")})
    return threads


def extract_turn_id(result) -> str | None:
    if not isinstance(result, dict):
        return None
    if isinstance(result.get("result"), dict):
        result = result["result"]
    turn_id = result.get("turnId")
    if not turn_id and isinstance(result.get("turn"), dict):
        turn_id = result["turn"].get("id")
    return turn_id if isinstance(turn_id, str) and turn_id else None


_START = {"task_started", "turn_started"}
_DONE = {"task_complete", "turn_completed"}
_ABORT = {"turn_interrupted", "turn_aborted"}


def turn_availability(path: Path) -> str:
    """Read lifecycle records, ignoring uncommitted tails, before a follower requests a new turn."""
    size = path.stat().st_size
    start = max(0, size - desktop.STATUS_READ_MAX_BYTES)
    # The first line of a truncated window can start in the middle of a UTF-8 character.
    active = None
    known = False
    unidentified = False
    # Rollouts contain large tool outputs. Decode only candidate lifecycle records.
    with path.open("rb") as source:
        source.seek(start)
        tail = source.read(desktop.STATUS_READ_MAX_BYTES)
    needles = tuple(('"'+event+'"').encode() for event in _START | _DONE | _ABORT)
    for line in tail.split(b"\n")[:-1]:
        if b'"event_msg"' not in line or not any(item in line for item in needles):
            continue
        try:
            rec = json.loads(line)
        except (UnicodeDecodeError,ValueError):
            continue
        if not isinstance(rec,dict):
            continue
        data = rec.get("payload")
        if rec.get("type") != "event_msg" or not isinstance(data,dict):
            continue
        event, tid = data.get("type"), _payload_turn_id(data)
        if event in _START | _DONE | _ABORT and tid is None:
            # An unidentified lifecycle event cannot certify an idle target.
            # Wait for a new identified turn before resuming queued input.
            active, known, unidentified = None, False, True
            continue
        if event in _START:
            active, known, unidentified = tid, True, False
        elif event in _DONE | _ABORT and not unidentified and (active is None or active == tid):
            active, known = None, True
    if active is not None:
        return "busy"
    if tail and not tail.endswith(b"\n"):
        # The writer may be midway through publishing the next turn's start.
        return "unverified"
    if known:
        return "idle"
    if unidentified or start or re.search(r"_[a-f0-9-]{36}\.jsonl$",path.name,re.I):
        return "unverified"
    return "idle"


def _user_marker(record, payload, marker, wire_digest=None):
    if not marker:
        return False
    if record.get("type") == "event_msg" and payload.get("type") == "user_message":
        texts = [payload.get("message")]
    elif record.get("type") == "response_item" and payload.get("role") == "user":
        texts = [part.get("text") for part in payload.get("content") or [] if isinstance(part,dict)]
    else:
        return False
    return any(isinstance(text,str) and text.partition("\n")[0].rstrip("\r") == marker
               and (not wire_digest or hashlib.sha256(text.encode("utf-8")).hexdigest() == wire_digest)
               for text in texts)


def _payload_turn_id(payload):
    for key in ("turn_id", "turnId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


_APP_ENVELOPE = re.compile(
    r"<codex_delegation>\s*<source_thread_id>([0-9a-fA-F-]{36})</source_thread_id>"
    r"\s*<input>(.*)</input>\s*</codex_delegation>", re.DOTALL,
)


def _app_input(record, payload, marker, app_claim):
    if not app_claim or record.get("type") != "event_msg" or payload.get("type") != "item_completed":
        return False
    thread, digest, wire_digest = app_claim
    item = payload.get("item")
    if (payload.get("thread_id") != thread or not _payload_turn_id(payload) or not isinstance(item, dict)
            or (item.get("type"), item.get("namespace"), item.get("name")) !=
            ("FunctionCallOutput", "codex_app", "send_message_to_thread")):
        return False
    output = item.get("output")
    if not isinstance(output, str) or len(output) > desktop.MAX_PROMPT_CHARS + 1024:
        return False
    match = _APP_ENVELOPE.fullmatch(output)
    if not match or not desktop.UUID_RE.fullmatch(match[1]):
        return False
    if wire_digest:
        return hashlib.sha256(match[2].encode("utf-8")).hexdigest() == wire_digest
    lines = match[2].split("\n", 2)
    return (len(lines) == 3 and lines[0] == marker and
            hashlib.sha256(lines[2].encode("utf-8")).hexdigest() == digest)


def _rollout_windows(path: Path, offset: int):
    """Read the baseline and latest bounded window, fencing context across a gap."""
    tail_offset = path.stat().st_size - desktop.STATUS_READ_MAX_BYTES
    yield from desktop.read_complete_lines(path, offset)
    if tail_offset > offset:
        yield None
        yield from desktop.read_complete_lines(path, tail_offset)


def scan_rollout(path: Path, baseline_offset: int, turn_id: str | None, *, marker: str | None = None,
                 client_message_id: str | None = None, initial_phase: str | None = None,
                 include_evidence: bool = False, app_claim=None) -> dict:
    phase = initial_phase if initial_phase in {"observed", "running"} else "not_seen"
    reply = None
    current = None
    input_seen = phase != "not_seen"
    started = set()
    foreign_turns = set()
    for record in _rollout_windows(path, baseline_offset):
        if record is None:
            current = None
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        item = payload.get("item")
        observed = _payload_turn_id(payload)
        native_id = (item.get("client_id") if record.get("type") == "event_msg"
                     and payload.get("type") == "item_completed" and isinstance(item, dict)
                     and item.get("type") == "UserMessage" else None)
        receipt = bool(client_message_id and native_id == client_message_id)
        if client_message_id and isinstance(native_id, str) and native_id and not receipt:
            foreign_turn = observed or current
            if foreign_turn is not None:
                foreign_turns.add(foreign_turn)
                if foreign_turn == turn_id and phase not in {"completed", "interrupted"}:
                    # Another input can invalidate an ACK. Only an exact match
                    # to our input may assign the user-visible observed state.
                    turn_id = turn_id if input_seen else None
                    phase, reply = ("observed" if input_seen else "not_seen"), None
        elif (receipt or _user_marker(record, payload, marker, app_claim[2] if app_claim else None)
              or _app_input(record, payload, marker, app_claim)):
            input_seen = True
            candidate = observed or current or turn_id
            if candidate in foreign_turns:
                turn_id, reply, phase = candidate, None, "observed"
            elif candidate != turn_id or phase not in {"completed", "interrupted"}:
                turn_id, reply = candidate, None
                # A committed user input can belong to a turn that was already
                # running at the baseline. Its completion is not a fresh reply.
                phase = "running" if turn_id in started else "observed"
        elif (marker and not input_seen and current and turn_id == current
              and record.get("type") == "event_msg" and payload.get("type") == "user_message"
              and isinstance(payload.get("message"), str)):
            # A user may start typing between the idle check and the IPC ack.
            # A different committed input invalidates that ack as evidence of our turn.
            turn_id, phase, reply = None, "not_seen", None
        if record.get("type") == "turn_context" and observed is not None:
            current = observed
        if record.get("type") != "event_msg":
            continue
        event = payload.get("type")
        if event in _START and isinstance(observed,str):
            current = observed
            started.add(observed)
        elif event in _DONE | _ABORT and observed == current:
            current = None
        if turn_id is None or observed != turn_id:
            continue
        if event in _START and phase in {"not_seen", "observed"} and observed not in foreign_turns:
            phase = "running"
        elif event in _DONE and (phase == "running" or (marker is None and client_message_id is None)):
            phase = "completed"
            reply = payload.get("last_agent_message")
        elif event in _ABORT and (phase == "running" or (marker is None and client_message_id is None)):
            phase = "interrupted"
    result = {"phase": phase, "reply": reply, "turn_id_observed": turn_id}
    if include_evidence:
        result["exact_input"] = input_seen
    return result
