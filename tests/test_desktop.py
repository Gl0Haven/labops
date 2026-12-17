import contextlib
import errno
import hashlib
import io
import json
import os
import queue
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from labops import desktop as service, desktop_claude as claude, desktop_codex as codex
from labops.cli import build_parser, dispatch
from labops.db import connect
from labops.errors import IdempotencyConflict, UsageError, ValidationError
from labops.runs import ProcessInfoUnavailable

PID = 24128
SESSION_ID = "dddddddd-0000-4000-8000-000000000001"
HOST_ID = f"local_{SESSION_ID}"
THREAD_ID = "aaaaaaaa-0000-4000-8000-000000000001"
PROC_START = "134080633460000000"
PIPE = r"\\.\pipe\LOCAL\cc-msg-fc134a6574a6a1298cf65667900efbc7"
TOKEN = "a" * 32
PROMPT = '请回复 "OK"\n第二行'


def append_jsonl(path, *records):
    with path.open("ab") as handle:
        for record in records:
            handle.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))


def transcript_record(kind, content, **fields):
    return {"type": kind, "message": {"content": content}, **fields}


def rollout_event(event, turn_id="t1", **fields):
    return {"type": "event_msg", "payload": {"type": event, "turn_id": turn_id, **fields}}


@contextlib.contextmanager
def desktop_fixture():
    with tempfile.TemporaryDirectory(prefix="labops-desktop-") as directory:
        root = Path(directory)
        home = root / "labops"
        with patch.dict(os.environ, {"LABOPS_HOME": str(home), "LABOPS_CLAUDE_HOME": str(root / "claude"),
                                     "LABOPS_CODEX_HOME": str(root / "codex"),
                                     "LABOPS_CODEX_IPC_PIPE": "fake-codex-ipc"}):
            dispatch(build_parser().parse_args(["init", "--test-instance"]))
            with contextlib.closing(connect()) as conn:
                yield DesktopFixture(root, conn)


class DesktopFixture:
    def __init__(self, root, conn):
        self.root = root
        self.conn = conn
        self.claude_home = root / "claude"
        self.sessions = self.claude_home / "sessions"
        self.sessions.mkdir(parents=True)
        self.registration = {
            "pid": PID, "sessionId": SESSION_ID, "hostSessionId": HOST_ID, "cwd": str(root),
            "version": "2.1.fake", "entrypoint": "claude-desktop", "status": "idle", "name": "desk",
            "messagingSocketPath": PIPE, "procStart": PROC_START,
        }
        self.registration_path = self.sessions / f"{PID}.json"
        self.write_registration()
        self.key = self.sessions / claude.canonical_pipe_key_name(PID, PIPE)
        self.key.write_text(json.dumps({"peerToken": TOKEN, "procStartFt": PROC_START,
                                        "pidDomain": "win32:fixture"}), encoding="utf-8")
        self.transcript = self.claude_home / "projects" / "fake-repo" / f"{SESSION_ID}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        append_jsonl(self.transcript, transcript_record("assistant", "old Claude reply"))

        self.codex_home = root / "codex"
        self.rollout = (self.codex_home / "sessions" / "2026" / "11" / "18"
                        / f"rollout-2026-11-18T12-00-00-{THREAD_ID}.jsonl")
        self.rollout.parent.mkdir(parents=True)
        append_jsonl(self.rollout, {"type": "session_meta",
                                    "payload": {"id": THREAD_ID, "cwd": str(root), "cli_version": "fake"}})

    def write_registration(self):
        self.registration_path.write_text(json.dumps(self.registration), encoding="utf-8")

    def process_info(self, pid):
        if pid == PID:
            return {"id": pid, "start_utc": claude.filetime_to_iso(PROC_START), "command_line": ""}

    def send(self, kind, *, target=None, request_id="request-123", prompt=PROMPT, **kwargs):
        return service.desktop_send(self.conn, kind=kind, target=target or (HOST_ID if kind == "claude" else THREAD_ID),
                                    request_id=request_id, prompt=prompt, actor="opus",
                                    process_info=self.process_info, **kwargs)

    def status(self, request_id="request-123"):
        return service.desktop_status(self.conn, request_id=request_id, process_info=self.process_info)


class ClaudeSink(io.BytesIO):
    payload: bytes

    def close(self):
        if not self.closed:
            self.payload = self.getvalue()
        super().close()


def encode_frame(frame):
    body = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack("<I", len(body)) + body


class FakeCodexStream:
    def __init__(self, *, mode="success"):
        self.mode = mode
        self.from_client = queue.Queue()
        self.to_client = queue.Queue()
        self._buffer = bytearray()
        self.closed = False

    def read(self, size):
        if not self._buffer:
            data = self.to_client.get()
            if data is None:
                return b""
            self._buffer.extend(data)
        count = min(size, 7, len(self._buffer))
        chunk = self._buffer[:count]
        del self._buffer[:count]
        return bytes(chunk)

    def write(self, frame):
        self.from_client.put(frame)
        if frame[:4] != struct.pack("<I", len(frame) - 4):
            raise AssertionError("expected little-endian frame prefix")
        request = json.loads(frame[4:])
        if request["type"] in ("response", "client-discovery-response"):
            return len(frame)

        response = {"type": "response", "requestId": request["requestId"], "resultType": "success"}
        method = request["method"]
        if method == "initialize":
            response["result"] = {"clientId": "client-fixture"}
        elif method == "thread-owner-discovery":
            self.to_client.put(encode_frame({"type": "broadcast", "method": "ignore-me"}))
            self.to_client.put(encode_frame({"type": "request", "requestId": "discover-fixture",
                                            "method": "client-discovery-request"}))
            self.to_client.put(encode_frame({"type": "request", "requestId": "unknown-fixture",
                                            "method": "unknown-method"}))
            # Shape observed on live Codex 26.1111.2228: owner on the envelope, not in result.
            response["result"] = {"supportsUntrustedAppInput": True}
            if self.mode == "unsupported_input":
                response["result"] = {"supportsUntrustedAppInput": False}
            if self.mode == "no_handler":
                response.update(resultType="error", error="no-handler-for-request")
            if self.mode != "no_owner":
                response["handledByClientId"] = "owner-fixture"
        elif method == "thread-follower-start-turn":
            if self.mode == "disconnect_after_receipt":
                self.to_client.put(None)
                return len(frame)
            if self.mode == "timeout":
                return len(frame)
            if self.mode == "discovery_first":
                # New-style probe seen on Codex 26.1111.9664 before the start-turn answer.
                self.to_client.put(encode_frame({"type": "client-discovery-request", "requestId": "probe-new",
                                                 "request": {"type": "request", "method": "ide-context",
                                                             "version": 0}, "timeoutMs": 5000}))
            if self.mode == "failure":
                response.update(resultType="error", error="rejected")
            elif self.mode == "start_no_handler":
                response.update(resultType="error", error="no-handler-for-request")
            elif self.mode == "indeterminate":
                response.update(resultType="error", error="desktop-handler-exited")
            elif self.mode == "turn_timeout":
                response.update(resultType="error", error="thread-follower-start-turn-timeout")
            else:
                response["result"] = {"result": {"turnId": "t1"}}
        else:
            raise AssertionError(f"unexpected fake request {method}")
        self.to_client.put(encode_frame(response))
        return len(frame)

    def close(self):
        self.closed = True
        self.to_client.put(None)

    def take_frames(self):
        result = []
        while not self.from_client.empty():
            result.append(self.from_client.get_nowait())
        return result


class FastIpcClient(codex.IpcClient):
    def request(self, method, params, *, version=1, target=None, timeout=20.0):
        return super().request(method, params, version=version, target=target, timeout=min(timeout, 0.2))


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enterContext(desktop_fixture())

    def test_canonical_pipe_key_name(self):
        canonical = r"\\.\pipe\local\cc-msg-fc134a6574a6a1298cf65667900efbc7"
        expected = f"{PID}.{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}.key"
        self.assertEqual(claude.canonical_pipe_key_name(PID, PIPE), expected)
        self.assertEqual(claude.canonical_pipe_key_name(PID, PIPE.replace("\\", "/")), expected)
        with self.assertRaisesRegex(ValidationError, "key_unusable"):
            claude.canonical_pipe_key_name(PID, "not-a-pipe")

    def test_build_lines_preserves_unicode_quotes_and_newline(self):
        data = claude.build_lines(TOKEN, SESSION_ID, PROMPT, "id-one", "uuid-two")
        self.assertEqual(data.count(b"\n"), 2)
        auth, message = [json.loads(line) for line in data.splitlines()]
        self.assertEqual(auth, {"type": "auth", "token": TOKEN})
        self.assertEqual(message["message"], {"role": "user", "content": PROMPT})

    def test_list_and_resolve_claude(self):
        fixture = self.fixture
        sessions = claude.list_sessions(fixture.claude_home, process_info=fixture.process_info, limit=50)
        for key in (SESSION_ID, HOST_ID, "desk"):
            self.assertEqual(claude.resolve_target(sessions, key)["session_id"], SESSION_ID)
        public = service.desktop_list(fixture.conn, kind="claude", process_info=fixture.process_info)
        self.assertNotIn("messaging_socket_path", public["sessions"][0])
        self.assertTrue(public["sessions"][0]["alive"])
        with self.assertRaisesRegex(ValidationError, "target_not_found"):
            claude.resolve_target(sessions, "Desk")
        with self.assertRaisesRegex(ValidationError, "target_ambiguous") as ambiguous:
            claude.resolve_target(sessions * 2, "desk")
        self.assertEqual(len(ambiguous.exception.detail["candidates"]), 2)
        with self.assertRaisesRegex(ValidationError, "target_not_desktop"):
            claude.resolve_target([sessions[0] | {"entrypoint": "cli"}], SESSION_ID)
        for alive in (False, None):
            with self.assertRaisesRegex(ValidationError, "target_not_running") as dead:
                claude.resolve_target([sessions[0] | {"alive": alive}], SESSION_ID)
            self.assertEqual(dead.exception.detail, {"pid": PID, "alive": alive})

        def unavailable(pid):
            raise ProcessInfoUnavailable()
        offline = claude.list_sessions(fixture.claude_home, process_info=unavailable, limit=50)
        self.assertIsNone(offline[0]["alive"])

    def test_key_validation_does_not_expose_secret(self):
        fixture = self.fixture
        session = claude.list_sessions(fixture.claude_home, process_info=fixture.process_info, limit=50)[0]
        self.assertEqual(claude.read_peer_token(fixture.claude_home, session), TOKEN)
        for raw, reason in ((json.dumps({"peerToken": TOKEN + "!"}), "token"),
                            (json.dumps({"peerToken": TOKEN, "procStartFt": "0"}), "stale"),
                            (json.dumps({"peerToken": TOKEN}).ljust(4097), "read")):
            with self.subTest(reason=reason):
                fixture.key.write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(ValidationError, "key_unusable") as error:
                    claude.read_peer_token(fixture.claude_home, session)
                self.assertEqual(error.exception.detail, {"reason": reason})
                self.assertNotIn(TOKEN, str(error.exception))

    def test_claude_send_replays_and_status_uses_baseline(self):
        fixture = self.fixture
        sink = ClaudeSink()
        attempts = []

        def open_pipe(path):
            attempts.append(path)
            self.assertEqual(fixture.status()["state"], "SENDING")
            self.assertIsNone(fixture.status()["phase"])
            return sink

        sent = fixture.send("claude", claude_open=open_pipe)
        self.assertEqual((sent["state"], sent["replayed"]), ("SENT", False))
        self.assertEqual(set(sent["detail"]), {"session_id", "host_session_id", "pid", "proc_start", "cwd", "name",
                                              "claude_version", "transcript_path", "baseline_offset", "marker", "msg_id"})
        self.assertNotIn(TOKEN, json.dumps(sent))
        saved = fixture.conn.execute("SELECT * FROM desktop_requests").fetchone()
        self.assertEqual(saved["prompt_sha256"], hashlib.sha256(PROMPT.encode("utf-8")).hexdigest())
        self.assertNotIn(PROMPT, str(tuple(saved)))
        self.assertNotIn(TOKEN, str(tuple(saved)))
        message = json.loads(sink.payload.splitlines()[1])
        self.assertEqual(message["session_id"], SESSION_ID)
        self.assertEqual(message["msg_id"], sent["detail"]["msg_id"])
        self.assertEqual(message["message"]["content"], f"[labops:request-123]\n{PROMPT}")
        replayed = fixture.send("claude", target="desk", claude_open=open_pipe)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(attempts, [PIPE])
        with self.assertRaises(IdempotencyConflict):
            fixture.send("claude", prompt="different", claude_open=open_pipe)
        self.assertEqual(fixture.status()["phase"], "not_seen")
        fixture.registration["status"] = "busy"
        fixture.write_registration()
        append_jsonl(fixture.transcript, transcript_record("user", message["message"]["content"]))
        self.assertEqual(fixture.status()["phase"], "running")
        append_jsonl(fixture.transcript, transcript_record("assistant", "reply"))
        fixture.registration["status"] = "idle"
        fixture.write_registration()
        self.assertEqual((fixture.status()["phase"], fixture.status()["reply"]), ("completed", "reply"))

    def test_claude_busy_retry(self):
        fixture = self.fixture
        attempts = []

        def busy_twice(path):
            attempts.append(path)
            if len(attempts) < 3:
                error = OSError("busy")
                error.winerror = 231
                raise error
            return ClaudeSink()

        self.assertEqual(fixture.send("claude", claude_open=busy_twice)["state"], "SENT")
        self.assertEqual(attempts, [PIPE] * 3)

    def test_claude_failed_open_and_unknown_write(self):
        fixture = self.fixture
        calls = []
        fixture_key = fixture.key.read_text(encoding="utf-8")

        def failed_open(path):
            error = OSError("busy")
            error.winerror = 231
            raise error

        with self.assertRaisesRegex(ValidationError, "pipe_unavailable") as error:
            fixture.send("claude", request_id="failed-123", claude_open=failed_open)
        self.assertEqual(error.exception.detail, {"request_id": "failed-123"})
        self.assertEqual((fixture.status("failed-123")["state"], fixture.status("failed-123")["phase"]), ("FAILED", None))

        class UncertainSink(ClaudeSink):
            def write(self, payload):
                raise OSError(fixture_key)

        def open_sink(path):
            calls.append(path)
            return UncertainSink()

        with self.assertRaisesRegex(ValidationError, "pipe_unavailable") as unknown:
            fixture.send("claude", claude_open=open_sink)
        self.assertEqual(unknown.exception.detail, {"request_id": "request-123", "state": "UNKNOWN"})
        self.assertNotIn(TOKEN, str(unknown.exception))
        self.assertTrue(fixture.send("claude", claude_open=open_sink)["replayed"])
        self.assertEqual(calls, [PIPE])
        self.assertEqual(fixture.status()["state"], "UNKNOWN")

    def test_scan_transcript_stops_at_next_human_and_ignores_partial_line(self):
        path = self.fixture.transcript
        append_jsonl(path, transcript_record("user", "[labops:request-123] old"))
        offset = path.stat().st_size
        append_jsonl(path, transcript_record("assistant", "before"),
                     transcript_record("user", "[labops:request-123]\nhello", timestamp="stamp"),
                     transcript_record("assistant", "sidechain", isSidechain=True),
                     transcript_record("user", [{"type": "tool_result", "content": "tool result"}]),
                     transcript_record("assistant", [{"type": "text", "text": "main reply"},
                                                     {"type": "tool_use"}, {"type": "text", "text": "line two"}]))
        with path.open("ab") as writer:
            writer.write(json.dumps(transcript_record("assistant", "partial")).encode("utf-8"))
        expected = {"seen": True, "delivered_at": "stamp", "reply": "main reply\nline two"}
        self.assertEqual(claude.scan_transcript(path, offset, "[labops:request-123]"), expected)

        # Finish the malformed tail as one skipped line, then add a new user turn.
        with path.open("ab") as writer:
            writer.write(b"!\n")
        append_jsonl(path, transcript_record("user", "next person"),
                     transcript_record("assistant", "wrong reply"))
        self.assertEqual(claude.scan_transcript(path, offset, "[labops:request-123]"), expected)

    def test_codex_send_ipc_frames_replay_and_status(self):
        fixture = self.fixture
        fake = FakeCodexStream()
        connections = []

        def connector(path):
            connections.append(path)
            return codex.IpcClient(fake)

        result = fixture.send("codex", target=THREAD_ID.upper(), codex_connect=connector)
        self.assertTrue(fake.closed)
        self.assertEqual((result["target"], result["state"], result["detail"]["turn_id"]), (THREAD_ID, "SENT", "t1"))
        self.assertEqual(set(result["detail"]), {"thread_id", "owner_client_id", "turn_id", "client_user_message_id",
                                                "rollout_path", "baseline_offset", "marker", "cli_version", "cwd"})
        initialize, discovery, refusal, no_handler, start = [json.loads(frame[4:]) for frame in fake.take_frames()]
        self.assertEqual((initialize["method"], initialize["sourceClientId"], initialize["version"]),
                         ("initialize", "initializing-client", 1))
        self.assertEqual(initialize["params"], {"clientType": "labops"})
        self.assertEqual((discovery["method"], discovery["sourceClientId"]), ("thread-owner-discovery", "client-fixture"))
        self.assertEqual(discovery["params"], {"hostId": "local", "conversationId": THREAD_ID})
        self.assertEqual(refusal, {"type": "response", "requestId": "discover-fixture", "resultType": "success",
                                   "result": {"canHandle": False}, "sourceClientId": "client-fixture"})
        self.assertEqual((no_handler["resultType"], no_handler["error"]), ("error", "no-handler-for-request"))
        self.assertEqual((start["method"], start["version"], start["targetClientId"]),
                         ("thread-follower-start-turn", 2, "owner-fixture"))
        self.assertEqual(start["params"], {
            "conversationId": THREAD_ID,
            "turnStart": {
                "request": {"threadId": THREAD_ID, "input": [{"type": "text", "text": f"[labops:request-123]\n{PROMPT}",
                                                              "text_elements": []}],
                            "attachments": [], "clientUserMessageId": result["detail"]["client_user_message_id"],
                            "additionalContext": {}},
                "context": {"inheritThreadSettings": True},
            },
            "isSteering": False,
        })
        self.assertTrue(fixture.send("codex", codex_connect=connector)["replayed"])
        self.assertEqual(connections, ["fake-codex-ipc"])
        append_jsonl(fixture.rollout, rollout_event("task_started", "unrelated"), rollout_event("task_started"))
        self.assertEqual(fixture.status()["phase"], "running")
        append_jsonl(fixture.rollout, rollout_event("task_complete", last_agent_message="codex reply"))
        self.assertEqual((fixture.status()["phase"], fixture.status()["reply"]), ("completed", "codex reply"))

    def test_codex_error_timeout_and_no_owner(self):
        fixture = self.fixture
        for mode, expected_error, state in (("failure", "codex_start_turn_failed", "FAILED"),
                                            ("timeout", "codex_start_turn_failed", "UNKNOWN"),
                                            ("disconnect_after_receipt","codex_start_turn_failed","UNKNOWN"),
                                            ("indeterminate", "codex_start_turn_failed", "UNKNOWN"),
                                            ("no_owner", "codex_thread_not_open", None)):
            with self.subTest(mode=mode):
                fake = FakeCodexStream(mode=mode)
                client = FastIpcClient(fake)
                request_id = f"request-{mode}"
                with self.assertRaisesRegex(ValidationError, expected_error):
                    fixture.send("codex", request_id=request_id, transport="ipc", codex_connect=lambda _: client)
                self.assertTrue(fake.closed)
                if state is None:
                    with self.assertRaisesRegex(ValidationError, "request_not_found"):
                        fixture.status(request_id)
                else:
                    self.assertEqual(fixture.status(request_id)["state"], state)
                    replayed = fixture.send("codex", request_id=request_id, codex_connect=self.fail)
                    self.assertTrue(replayed["replayed"])
                    if state == "UNKNOWN":
                        append_jsonl(fixture.rollout, rollout_event("task_started", request_id),
                                     {"type":"event_msg","payload":{"type":"user_message",
                                      "message":f"[labops:{request_id}]\n{PROMPT}"}},
                                     rollout_event("task_complete", request_id))

    def test_target_without_a_native_owner_preserves_one_official_handoff(self):
        f = self.fixture
        stream = FakeCodexStream(mode="no_owner")
        handoff = f.send("codex", codex_connect=lambda _: FastIpcClient(stream))
        self.assertEqual((handoff["state"], handoff["next_action"], handoff["target"]),
                         ("PENDING", "await_user_authorization_in_codex", THREAD_ID))
        self.assertTrue(f.send("codex", codex_connect=self.fail)["replayed"])
        self.assertEqual(f.conn.execute("SELECT count(*) FROM desktop_requests").fetchone()[0], 0)
        self.assertFalse(any(json.loads(frame[4:]).get("method") == "thread-follower-start-turn"
                             for frame in stream.take_frames()))

    def test_codex_ipc_rejects_oversized_frame(self):
        fake = FakeCodexStream()
        self.addCleanup(fake.close)
        fake.to_client.put(struct.pack("<I", 32 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(codex.IpcError, "frame_too_large"):
            codex.IpcClient(fake).request("initialize", {}, timeout=0.2)

    def test_missing_ack_requires_exact_user_marker_and_handles_abort(self):
        path = self.fixture.rollout
        append_jsonl(path, rollout_event("task_started", "old"))
        offset = path.stat().st_size
        append_jsonl(path, rollout_event("task_started", "new"), rollout_event("task_complete", "other"))
        self.assertEqual(codex.scan_rollout(path, offset, None)["phase"], "not_seen")
        marker = "[labops:request-123]"
        append_jsonl(path, {"type":"response_item","payload":{"role":"assistant","content":[{"text":marker}]}},
                     {"type":"response_item","payload":{"role":"user","content":[{"text":"quote " + marker}]}})
        self.assertEqual(codex.scan_rollout(path, offset, None, marker=marker)["phase"], "not_seen")
        append_jsonl(path, {"type":"response_item","payload":{"role":"user","content":[{"text":marker + "\nhello"}]}})
        self.assertEqual(codex.scan_rollout(path, offset, None, marker=marker),
                         {"phase": "running", "reply": None, "turn_id_observed": "new"})
        append_jsonl(path, rollout_event("turn_aborted", "new"))
        self.assertEqual(codex.scan_rollout(path, offset, "new"),
                         {"phase": "interrupted", "reply": None, "turn_id_observed": "new"})
        self.assertEqual(codex.extract_turn_id({"turn": {"id": "alternate"}}), "alternate")

    def test_old_turn_ack_does_not_attach_the_wrong_reply(self):
        path = self.fixture.rollout
        append_jsonl(path, rollout_event("task_started", "existing"))
        offset = path.stat().st_size
        marker = "[labops:external-message]"
        append_jsonl(path, rollout_event("task_complete", "existing", last_agent_message="previous reply"))
        first = codex.scan_rollout(path, offset, "existing", marker=marker)
        self.assertEqual((first["phase"], first["reply"]), ("not_seen", None))
        append_jsonl(path, rollout_event("task_started", "actual"), {"type":"event_msg", "payload":{
                     "type":"user_message", "message":marker + "\nnext question"}},
                     rollout_event("task_complete", "actual", last_agent_message="actual reply"))
        actual = codex.scan_rollout(path, offset, "existing", marker=marker)
        self.assertEqual(actual, {"phase":"completed", "reply":"actual reply", "turn_id_observed":"actual"})

    def test_concurrent_user_turn_invalidates_its_ack_for_external_request(self):
        path = self.fixture.rollout
        offset = path.stat().st_size
        marker = "[labops:foreign-race]"
        append_jsonl(path, rollout_event("task_started", "racing-user"),
                     {"type": "event_msg", "payload": {"type": "user_message", "message": "human question"}},
                     rollout_event("task_complete", "racing-user", last_agent_message="unrelated answer"))
        result = codex.scan_rollout(path, offset, "racing-user", marker=marker)
        self.assertEqual((result["phase"], result["reply"]), ("not_seen", None))

    def test_busy_preflight_recognises_both_turn_id_spellings_and_incomplete_lifecycle(self):
        f = self.fixture
        append_jsonl(f.rollout, {"type": "event_msg", "payload": {"type": "task_started", "turnId": "manual"}})
        self.assertEqual(codex.turn_availability(f.rollout), "busy")
        self.assertEqual(f.send("codex", codex_connect=self.fail)["state"], "PENDING")
        append_jsonl(f.rollout, rollout_event("task_complete", "manual"),
                     {"type": "event_msg", "payload": {"type": "task_started"}},
                     rollout_event("task_complete", "older"))
        self.assertEqual(codex.turn_availability(f.rollout), "unverified")
        append_jsonl(f.rollout, rollout_event("task_started", "next"), rollout_event("task_complete", "next"))
        self.assertEqual(codex.turn_availability(f.rollout), "idle")

    def test_identified_input_in_old_turn_is_observed_without_exposing_old_reply(self):
        path = self.fixture.rollout
        append_jsonl(path, rollout_event("task_started", "prior"))
        offset = path.stat().st_size
        append_jsonl(path, {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "prior",
                     "item": {"type": "UserMessage", "client_id": "message-A"}}},
                     rollout_event("task_complete", "prior", last_agent_message="previous reply"))
        result = codex.scan_rollout(path, offset, "prior", client_message_id="message-A")
        self.assertEqual((result["phase"], result["reply"]), ("observed", None))
        miss = codex.scan_rollout(path, offset, None, client_message_id="different")
        self.assertEqual(miss["phase"], "not_seen")

    def test_structured_foreign_receipt_blocks_same_turn_but_allows_later_exact_turn(self):
        path = self.fixture.rollout
        offset = path.stat().st_size
        append_jsonl(
            path,
            rollout_event("task_started", "human-turn"),
            {"type": "event_msg", "payload": {
                "type": "item_completed", "turnId": "human-turn",
                "item": {"type": "UserMessage", "client_id": "human-client"},
            }},
            rollout_event("task_complete", "human-turn", last_agent_message="human reply"),
        )
        observed = codex.scan_rollout(path, offset, "human-turn", client_message_id="ours")
        self.assertEqual((observed["phase"], observed["reply"], observed["turn_id_observed"]),
                         ("not_seen", None, None))
        append_jsonl(path, rollout_event("item_completed", "human-turn",
                                         item={"type": "UserMessage", "client_id": "ours"}))
        observed = codex.scan_rollout(path, offset, "human-turn", client_message_id="ours")
        self.assertEqual((observed["phase"], observed["reply"]), ("observed", None))

        append_jsonl(
            path,
            rollout_event("task_started", "our-turn"),
            {"type": "event_msg", "payload": {
                "type": "item_completed", "turn_id": "our-turn",
                "item": {"type": "UserMessage", "client_id": "ours"},
            }},
            rollout_event("task_complete", "our-turn", last_agent_message="our reply"),
        )
        completed = codex.scan_rollout(path, offset, "human-turn", client_message_id="ours")
        self.assertEqual((completed["phase"], completed["reply"], completed["turn_id_observed"]),
                         ("completed", "our reply", "our-turn"))

    def test_codex_status_follows_same_turn_completion_into_new_segment(self):
        fixture = self.fixture
        old = fixture.rollout
        baseline = old.stat().st_size
        marker = "[labops:cross-segment]"
        append_jsonl(old, rollout_event("task_started", "cross-turn"),
                     {"type": "event_msg", "payload": {
                         "type": "user_message", "turn_id": "cross-turn",
                         "message": marker + "\nquestion"}})

        segment = old.with_name(old.stem + "_dddddddd-0000-7000-8000-000000000001.jsonl")
        append_jsonl(segment, {"type": "session_meta", "payload": {
            "id": THREAD_ID, "cwd": str(fixture.root), "cli_version": "fake"}},
                     rollout_event("task_complete", "cross-turn", last_agent_message="new segment reply"))
        stamp = old.stat().st_mtime + 30
        os.utime(segment, (stamp, stamp))
        detail = {"thread_id": THREAD_ID, "rollout_path": str(old),
                  "baseline_offset": baseline, "turn_id": None,
                  "marker": marker, "client_user_message_id": "cross-client"}
        result = service._codex_status(detail, "2026-12-01T00:00:00Z")
        self.assertEqual((result["phase"], result["reply"], result["turn_id_observed"]),
                         ("completed", "new segment reply", "cross-turn"))
        # Even when the old segment has a plausible native turn acknowledgement,
        # a completion across a rotation must be attached to the exact input.
        offset = old.stat().st_size
        append_jsonl(old, rollout_event("task_started", "ack-only"))
        append_jsonl(segment, rollout_event("task_complete", "ack-only", last_agent_message="human reply"))
        os.utime(segment, (stamp, stamp))
        wrong = service._codex_status({**detail, "turn_id": "ack-only", "baseline_offset": offset,
                                       "marker": "[labops:other]", "client_user_message_id": "other-client"},
                                      "2026-12-01T00:00:00Z")
        self.assertEqual((wrong["phase"], wrong["reply"]), ("not_seen", None))

    def test_marker_only_handoff_is_not_observed_from_a_human_native_receipt(self):
        path = self.fixture.rollout
        offset = path.stat().st_size
        append_jsonl(path, rollout_event("task_started", "person"),
                     rollout_event("item_completed", "person", item={"type": "UserMessage", "client_id": "manual"}),
                     rollout_event("task_complete", "person", last_agent_message="other reply"))
        status = codex.scan_rollout(path, offset, None, marker="[labops:codex-delivery:future]")
        self.assertEqual((status["phase"], status["reply"]), ("not_seen", None))

    def test_structured_input_receipt_after_a_large_tool_result_binds_correct_turn(self):
        path = self.fixture.rollout
        offset = path.stat().st_size
        append_jsonl(path, {"type": "response_item", "payload": {"role": "tool", "output": "x" * 2300}},
                     rollout_event("task_started", "fresh"),
                     {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "fresh",
                         "item": {"type": "UserMessage", "client_id": "message-B"}}},
                     rollout_event("task_complete", "fresh", last_agent_message="correct reply"))
        with patch.object(service, "STATUS_READ_MAX_BYTES", 650):
            result = codex.scan_rollout(path, offset, "stale", client_message_id="message-B")
        self.assertEqual((result["phase"], result["reply"], result["turn_id_observed"]),
                         ("completed", "correct reply", "fresh"))

    def test_wire_identity_is_stable_before_ledger_reservation(self):
        fixture = self.fixture
        connector = lambda _: FastIpcClient(FakeCodexStream())
        ids = []
        for request_id in ("request-retry", "request-retry", "request-other"):
            client, detail = service.prepare_codex(fixture.conn, THREAD_ID, None, request_id, connector)
            service._close_codex(client)
            ids.append(detail["client_user_message_id"])
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[0], ids[2])

    def test_long_external_turn_reads_only_its_own_completion_at_tail(self):
        path = self.fixture.rollout
        offset = path.stat().st_size
        append_jsonl(path, rollout_event("task_started", "exact"),
                     {"type":"response_item", "payload":{"role":"tool","output":"x" * 2500}},
                     rollout_event("task_complete", "someone-else", last_agent_message="other"),
                     rollout_event("task_complete", "exact", last_agent_message="own"))
        with patch.object(service, "STATUS_READ_MAX_BYTES", 512):
            scan = codex.scan_rollout(path, offset, "exact", marker="[labops:example]")
        self.assertEqual((scan["phase"], scan["reply"]), ("completed", "own"))

    def test_partial_turn_start_defers_send_until_record_commits(self):
        f = self.fixture
        append_jsonl(f.rollout, rollout_event("task_complete", "old"))
        start = json.dumps(rollout_event("task_started", "next")).encode()
        with f.rollout.open("ab") as writer:
            writer.write(start[:13])
        pending = f.send("codex", codex_connect=self.fail)
        self.assertEqual((pending["state"], pending["deferred_reason"]), ("PENDING", "codex_turn_state_unverified"))
        with f.rollout.open("ab") as writer:
            writer.write(start[13:] + b"\n")
        self.assertEqual(codex.turn_availability(f.rollout), "busy")

    def test_rotated_rollout_requires_the_same_external_input(self):
        f = self.fixture
        sent = f.send("codex", codex_connect=lambda _: FastIpcClient(FakeCodexStream()))
        marker = sent["detail"]["marker"]
        segment = f.rollout.with_name(f.rollout.stem + "_dddddddd-0000-7000-8000-000000000001.jsonl")
        f.rollout.rename(segment)
        append_jsonl(segment, rollout_event("task_started"), rollout_event("task_complete", last_agent_message="unrelated"))
        self.assertEqual((f.status()["phase"], f.status()["reply"]), ("not_seen", None))
        append_jsonl(segment, rollout_event("task_started", "ours"),
                     {"type": "event_msg", "payload": {"type": "user_message", "message": marker + "\nhello"}},
                     rollout_event("task_complete", "ours", last_agent_message="correct"))
        self.assertEqual((f.status()["phase"], f.status()["reply"]), ("completed", "correct"))

    def test_busy_thread_holds_external_message_until_idle_without_writing_twice(self):
        from labops import codex_delivery
        f = self.fixture
        append_jsonl(f.rollout,rollout_event("task_started","original-turn"))
        waiting = f.send("codex",codex_connect=self.fail)
        self.assertEqual((waiting["state"], waiting["deferred_reason"]),("PENDING","codex_thread_busy"))
        self.assertTrue(f.send("codex",codex_connect=self.fail)["replayed"])
        with self.assertRaisesRegex(ValidationError,"codex_thread_busy"):
            codex_delivery.claim(f.conn,request_id="request-123",target=THREAD_ID)
        with self.assertRaisesRegex(ValidationError,"codex_thread_busy"):
            f.send("codex",request_id="explicit-123",transport="ipc",codex_connect=self.fail)
        self.assertEqual(f.conn.execute("SELECT count(*) FROM desktop_requests").fetchone()[0],0)
        self.assertEqual(f.conn.execute("SELECT count(*) FROM codex_deliveries").fetchone()[0],1)
        append_jsonl(f.rollout,rollout_event("task_complete","unrelated"))
        self.assertEqual(codex.turn_availability(f.rollout),"busy")
        append_jsonl(f.rollout,rollout_event("task_complete","original-turn"))
        claim = codex_delivery.claim(f.conn,request_id="request-123",target=THREAD_ID)
        self.assertEqual(claim["state"],"CLAIMED")
        with self.assertRaisesRegex(ValidationError,"not_pending"):
            codex_delivery.claim(f.conn,request_id="request-123",target=THREAD_ID)

    def test_worker_resumes_only_busy_native_route_once_and_keeps_same_request(self):
        from labops import codex_delivery
        f = self.fixture
        append_jsonl(f.rollout,rollout_event("task_started","active-turn"))
        f.send("codex",codex_connect=self.fail)
        codex_delivery.enqueue(f.conn,target=THREAD_ID,prompt="manual",request_id="manual-app-request")
        self.assertEqual(codex_delivery.process_idle(f.conn,codex_connect=self.fail)[0]["state"],"codex_thread_busy")
        append_jsonl(f.rollout,rollout_event("task_complete","active-turn"))
        stream = FakeCodexStream()
        done = codex_delivery.process_idle(f.conn,codex_connect=lambda _: FastIpcClient(stream))
        self.assertEqual(done,[{"request_id":"request-123","state":"SENT"}])
        self.assertEqual(codex_delivery.process_idle(f.conn,codex_connect=self.fail),[])
        self.assertTrue(f.send("codex",codex_connect=self.fail)["replayed"])
        self.assertEqual(codex_delivery.status(f.conn,request_id="manual-app-request")["state"],"PENDING")
        frames = [json.loads(frame[4:]) for frame in stream.take_frames()]
        self.assertEqual(sum(frame.get("method") == "thread-follower-start-turn" for frame in frames),1)

    def test_second_message_waits_between_ack_and_rollout(self):
        from labops import codex_delivery
        f = self.fixture
        first = FakeCodexStream()
        f.send("codex", codex_connect=lambda _: FastIpcClient(first))
        second = f.send("codex", request_id="second-request", codex_connect=self.fail)
        self.assertEqual((second["state"], second["deferred_reason"]), ("PENDING", "codex_send_in_progress"))
        with self.assertRaisesRegex(ValidationError, "codex_send_in_progress"):
            codex_delivery.claim(f.conn, request_id="second-request", target=THREAD_ID)
        append_jsonl(f.rollout, rollout_event("task_started", "other"), rollout_event("task_complete", "other"))
        self.assertEqual(codex_delivery.process_idle(f.conn, codex_connect=self.fail)[0]["state"], "codex_send_in_progress")
        append_jsonl(f.rollout, rollout_event("task_started"), rollout_event("task_complete"))
        following = FakeCodexStream()
        done = codex_delivery.process_idle(f.conn, codex_connect=lambda _: FastIpcClient(following))
        self.assertEqual(done, [{"request_id":"second-request","state":"SENT"}])
        self.assertEqual(codex_delivery.process_idle(f.conn, codex_connect=self.fail), [])
        for stream in (first, following):
            self.assertEqual(sum(json.loads(frame[4:]).get("method") == "thread-follower-start-turn"
                                 for frame in stream.take_frames()), 1)

    def test_new_arrival_after_idle_transition_cannot_overtake_waiter(self):
        from labops import codex_delivery

        f = self.fixture
        append_jsonl(f.rollout, rollout_event("task_started", "existing"))
        first = f.send("codex", request_id="first-pending", codex_connect=self.fail)
        append_jsonl(f.rollout, rollout_event("task_complete", "existing"))
        late = f.send("codex", request_id="second-arrival", codex_connect=self.fail)
        self.assertEqual((first["state"], late["state"]), ("PENDING", "PENDING"))
        with self.assertRaisesRegex(ValidationError, "codex_send_in_progress"):
            codex_delivery.claim(f.conn, request_id="second-arrival", target=THREAD_ID)
        stream = FakeCodexStream()
        reserved = codex_delivery.process_idle(f.conn, codex_connect=lambda _: FastIpcClient(stream))
        self.assertEqual(reserved, [{"request_id": "first-pending", "state": "SENT"}])
        self.assertEqual(f.status("second-arrival")["state"], "PENDING")
        starts = [json.loads(frame[4:]) for frame in stream.take_frames()
                  if json.loads(frame[4:]).get("method") == "thread-follower-start-turn"]
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0]["params"]["turnStart"]["request"]["input"][0]["text"].startswith(
            "[labops:first-pending]\n"))

    def test_restarted_mcp_watcher_drains_oldest_request_for_idle_target(self):
        from labops import codex_delivery
        f = self.fixture
        append_jsonl(f.rollout, rollout_event("task_started", "original"))
        for rid in ("z-request-first", "a-request-next"):
            self.assertEqual(f.send("codex", request_id=rid, codex_connect=self.fail)["state"], "PENDING")
        append_jsonl(f.rollout, rollout_event("task_complete", "original"))
        stop = threading.Event()
        with patch.object(stop, "wait", side_effect=lambda timeout: stop.set()):
            fake = FakeCodexStream()
            codex_delivery.watch_idle(stop, codex_connect=lambda _: FastIpcClient(fake))
        self.assertEqual(f.status("z-request-first")["state"], "SENT")
        self.assertEqual(f.status("a-request-next")["state"], "PENDING")
        frames = [json.loads(frame[4:]) for frame in fake.take_frames()]
        self.assertEqual(sum(frame.get("method") == "thread-follower-start-turn" for frame in frames), 1)

    def test_client_upgrade_keeps_one_handoff_if_native_discovery_disappears(self):
        from labops import codex_delivery
        f = self.fixture
        append_jsonl(f.rollout, rollout_event("task_started", "original"))
        f.send("codex", codex_connect=self.fail)
        append_jsonl(f.rollout, rollout_event("task_complete", "original"))
        stream = FakeCodexStream(mode="no_handler")
        codex_delivery.process_idle(f.conn, codex_connect=lambda _: FastIpcClient(stream))
        self.assertEqual(f.status()["next_action"], "await_user_authorization_in_codex")
        self.assertEqual(codex_delivery.process_idle(f.conn, codex_connect=self.fail), [])
        claim = codex_delivery.claim(f.conn, request_id="request-123", target=THREAD_ID)
        self.assertTrue(claim["prompt"].endswith(PROMPT))
        self.assertFalse(any(json.loads(frame[4:]).get("method") == "thread-follower-start-turn"
                             for frame in stream.take_frames()))

    def test_mobile_reply_is_only_available_to_the_mobile_channel(self):
        from labops.notify import scan_desktop_replies
        f = self.fixture
        stream = FakeCodexStream()
        args = dict(kind="codex", target=THREAD_ID, prompt="mobile fixture",
                    request_id="mobile-request", origin="mobile", transport="ipc")
        with self.assertRaisesRegex(ValidationError, "desktop_transport_not_allowed"):
            service.desktop_send(f.conn, actor="opus", **args)
        service.desktop_send(f.conn, actor="secretary", codex_connect=lambda _: FastIpcClient(stream), **args)
        append_jsonl(f.rollout, rollout_event("task_started"),
                     rollout_event("task_complete", last_agent_message="mobile reply"))
        self.assertEqual(f.status("mobile-request")["reply"], "mobile reply")
        self.assertEqual(scan_desktop_replies(f.conn), 0)
        self.assertEqual(f.conn.execute("SELECT count(*) FROM notifications").fetchone()[0], 0)

    def test_validation_repo_scope_and_codex_list(self):
        fixture = self.fixture
        with self.assertRaisesRegex(ValidationError, "invalid_kind"):
            fixture.send("unknown")
        with self.assertRaisesRegex(ValidationError, "invalid_request_id"):
            fixture.send("codex", request_id="short")
        with self.assertRaisesRegex(ValidationError, "prompt_empty"):
            fixture.send("codex", prompt=" \n")
        with self.assertRaisesRegex(ValidationError, "prompt_too_long"):
            fixture.send("codex", prompt="X" * 20001)
        with self.assertRaisesRegex(ValidationError, "invalid_limit"):
            service.desktop_list(fixture.conn, kind="codex", limit=51)
        with self.assertRaisesRegex(ValidationError, "codex_thread_unknown") as invalid:
            fixture.send("codex", target="invalid")
        self.assertEqual(invalid.exception.detail, {"reason": "format"})
        with self.assertRaisesRegex(ValidationError, "codex_thread_unknown") as missing:
            fixture.send("codex", target=SESSION_ID)
        self.assertEqual(missing.exception.detail, {"reason": "no_rollout"})
        fixture.conn.execute("INSERT INTO repos(repo_id,path,created_at) VALUES('other',?,'t')",
                             (str(fixture.root / "other"),))
        for kind in ("claude", "codex"):
            with self.assertRaisesRegex(ValidationError, "target_repo_mismatch"):
                fixture.send(kind, repo_id="other")
        self.assertEqual(fixture.conn.execute("SELECT COUNT(*) FROM desktop_requests").fetchone()[0], 0)
        result = service.desktop_list(fixture.conn, kind="codex")
        self.assertEqual(result["threads"][0]["thread_id"], THREAD_ID)

    def test_codex_connection_error_reports_os_reason_without_recording_send(self):
        missing = FileNotFoundError(errno.ENOENT, "test detail")
        busy = OSError(errno.EINVAL, "test detail")
        busy.winerror = 231
        denied = PermissionError(errno.EACCES, "test detail")
        cases = (
            (missing, {"reason": "pipe_not_found", "errno": errno.ENOENT, "retry_transport": "codex_app"}),
            (busy, {"reason": "pipe_busy", "errno": errno.EINVAL, "winerror": 231}),
            (denied, {"reason": "access_denied", "errno": errno.EACCES}),
            (OSError(errno.EIO, "test detail"), {"reason": "open_failed", "errno": errno.EIO}),
        )
        for error, detail in cases:
            with self.subTest(reason=detail["reason"]), patch("builtins.open", side_effect=error):
                with self.assertRaisesRegex(ValidationError, "^codex_ipc_unavailable$") as raised:
                    self.fixture.send("codex", transport="ipc", codex_connect=codex.connect)
                self.assertEqual(raised.exception.detail, detail)
        self.assertEqual(self.fixture.conn.execute("SELECT COUNT(*) FROM desktop_requests").fetchone()[0], 0)


    def test_cli_requires_one_prompt_and_reads_status(self):
        fixture = self.fixture
        parser = build_parser()
        send = ["desktop", "send", "--kind", "claude", "--target", SESSION_ID, "--request-id", "request-123"]
        with self.assertRaises(UsageError):
            parser.parse_args(send)
        with self.assertRaises(UsageError):
            parser.parse_args(send + ["--prompt", "x", "--prompt-file", "file.txt"])
        def offline_pipe(_):
            raise OSError("fixture pipe unavailable")

        with self.assertRaisesRegex(ValidationError, "pipe_unavailable"):
            fixture.send("claude", claude_open=offline_pipe)
        status = dispatch(parser.parse_args(["desktop", "status", "--request-id", "request-123"]))
        self.assertEqual((status["kind"], status["state"], status["phase"]), ("claude", "FAILED", None))

    @unittest.skipUnless(os.name == "nt", "Windows named pipe")
    def test_codex_connect_writes_while_reader_waits_on_real_pipe(self):
        # Regression for DESK-1: a private local pipe, never a desktop pipe. A blocking ReadFile on a
        # synchronous handle used to hold up WriteFile, so initialize never reached the server.
        import _winapi
        import threading
        import time
        import uuid

        name = "\\\\.\\pipe\\labops-test-" + uuid.uuid4().hex
        server_handle = _winapi.CreateNamedPipe(name, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT,
                                                1, 65536, 65536, 0, _winapi.NULL)
        self.addCleanup(_winapi.CloseHandle, server_handle)
        received = []

        def read_frame():
            header, _ = _winapi.ReadFile(server_handle, 4)
            body, _ = _winapi.ReadFile(server_handle, struct.unpack("<I", header)[0])
            return json.loads(body)

        def server():
            _winapi.ConnectNamedPipe(server_handle, False)
            request = read_frame()
            received.append(request["method"])
            _winapi.WriteFile(server_handle, encode_frame({"type": "request", "requestId": "probe",
                                                          "method": "client-discovery-request"}))
            received.append(read_frame())
            _winapi.WriteFile(server_handle, encode_frame({"type": "response", "requestId": request["requestId"],
                                                          "resultType": "success", "result": {"clientId": "c1"}}))

        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        client = codex.connect(name)
        self.addCleanup(client.stream.close)
        time.sleep(0.2)  # let the reader thread start waiting before the first write
        outcome = {}
        caller = threading.Thread(target=lambda: outcome.update(
            result=client.request("initialize", {"clientType": "labops"}, timeout=5)), daemon=True)
        caller.start()
        caller.join(10)  # a blocked WriteFile ignores the request timeout, so bound it here
        self.assertFalse(caller.is_alive(), "request blocked: write held up by the pending read")
        self.assertEqual(outcome.get("result"), {"clientId": "c1"})
        thread.join(5)
        self.assertEqual(received[0], "initialize")
        self.assertEqual((received[1]["requestId"], received[1]["result"]), ("probe", {"canHandle": False}))

    def test_codex_start_turn_timeout_error_is_unknown_not_failed(self):
        # DESK-3: the desktop answered "thread-follower-start-turn-timeout" although the turn ran.
        fake = FakeCodexStream(mode="turn_timeout")
        client = FastIpcClient(fake)
        with self.assertRaisesRegex(ValidationError, "codex_start_turn_failed"):
            self.fixture.send("codex", request_id="request-turn-timeout", codex_connect=lambda _: client)
        self.assertEqual(self.fixture.status("request-turn-timeout")["state"], "UNKNOWN")
        replayed = self.fixture.send("codex", request_id="request-turn-timeout", codex_connect=self.fail)
        self.assertTrue(replayed["replayed"])

    def test_codex_answers_new_style_client_discovery_request(self):
        fake = FakeCodexStream(mode="discovery_first")
        result = self.fixture.send("codex", request_id="request-discovery",
                                   codex_connect=lambda _: codex.IpcClient(fake))
        self.assertEqual(result["state"], "SENT")
        answers = [json.loads(frame[4:]) for frame in fake.take_frames()
                   if json.loads(frame[4:])["type"] == "client-discovery-response"]
        self.assertEqual(answers, [{"type": "client-discovery-response", "requestId": "probe-new",
                                    "response": {"canHandle": False}}])

    def test_find_rollout_uses_active_suffixed_segment_of_split_thread(self):
        # Live 2026-11-21: a long-lived thread had its old segment compressed to .jsonl.zst and kept
        # writing to rollout-<ts>-<thread>_<segment>.jsonl, so find_rollout returned None.
        home = self.fixture.codex_home
        old = self.fixture.rollout
        compressed = old.with_name(old.name + ".zst")
        old.rename(compressed)
        segment = (home / "sessions" / "2026" / "11" / "19"
                   / f"rollout-2026-11-19T08-00-00-{THREAD_ID}_dddddddd-0000-7000-8000-000000000001.jsonl")
        segment.parent.mkdir(parents=True)
        append_jsonl(segment, {"type": "session_meta", "payload": {"id": THREAD_ID, "cwd": "x", "cli_version": "f"}})
        other = segment.with_name(f"rollout-2026-11-19T09-00-00-{THREAD_ID}_ffffffff-0000-0000-0000-000000000000.jsonl")
        append_jsonl(other, {"type": "session_meta", "payload": {"id": "someone-else", "cwd": "x"}})
        os.utime(other, (segment.stat().st_mtime + 10,) * 2)
        self.assertEqual(codex.find_rollout(home, THREAD_ID), segment)
        listed = [row["thread_id"] for row in codex.list_threads(home, 10)]
        self.assertEqual(listed.count(THREAD_ID), 1)

    def test_codex_target_accepts_codex_thread_link_and_replays_with_bare_id(self):
        fake = FakeCodexStream()
        link = f"codex://threads/{THREAD_ID.upper()}"
        result = self.fixture.send("codex", target=link, codex_connect=lambda _: codex.IpcClient(fake))
        self.assertEqual((result["target"], result["state"]), (THREAD_ID, "SENT"))
        replayed = self.fixture.send("codex", target=THREAD_ID, codex_connect=self.fail)
        self.assertTrue(replayed["replayed"])
