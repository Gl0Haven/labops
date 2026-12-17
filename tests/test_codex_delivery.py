import asyncio
import hashlib
import importlib.util
import json
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from labops import cli, codex_delivery, desktop, desktop_codex, mcp_worker
from labops import mobile_native
from labops.db import connect, migrate
from labops.errors import IdempotencyConflict, ValidationError
from tests.test_desktop import (
    FakeCodexStream, FastIpcClient, SESSION_ID, THREAD_ID, append_jsonl, desktop_fixture,
    rollout_event,
)
from tests.helpers import ROOT


class CodexDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enterContext(desktop_fixture())
        self.conn = self.fixture.conn
        self.request = {"kind": "codex", "transport": "codex_app", "target": f"codex://threads/{THREAD_ID.upper()}",
                        "prompt": "relay body", "request_id": "relay-test-01"}
        self.identity = {"request_id": self.request["request_id"]}

    def send(self, **overrides):
        return mcp_worker._dispatch("desktop_send", self.request | overrides, "opus")

    def mobile_send(self, **overrides):
        values = {
            "target": THREAD_ID,
            "prompt": "mobile body",
            "request_id": "mobile-test-01",
            "repo_id": None,
            "device_id": "phone-1",
            "target_id": "target-1",
            "grant_stamp": hashlib.sha256(b"stored-grant-hash").hexdigest(),
        }
        values.update(overrides)
        return codex_delivery.enqueue_mobile(self.conn, **values)

    def test_mobile_source_is_atomic_and_has_a_separate_idempotency_namespace(self):
        first = self.mobile_send()
        replay = self.mobile_send()
        self.assertFalse(first["replayed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(codex_delivery.mobile_source(self.conn, "mobile-test-01"),
                         {"deviceId": "phone-1", "targetId": "target-1"})
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='codex_delivery_source' AND entity_id=?",
            ("mobile-test-01",),
        ).fetchone()[0], 1)
        detail = json.loads(self.conn.execute(
            "SELECT detail_json FROM events WHERE entity_type='codex_delivery_source' AND entity_id=?",
            ("mobile-test-01",),
        ).fetchone()[0])
        self.assertEqual(detail["grantStamp"], hashlib.sha256(b"stored-grant-hash").hexdigest())
        with self.assertRaises(IdempotencyConflict):
            self.mobile_send(prompt="changed body")
        with self.assertRaises(IdempotencyConflict):
            self.mobile_send(target_id="target-2")
        # The trusted Opus enqueue/replay path cannot adopt a mobile row.
        with self.assertRaises(IdempotencyConflict):
            self.send(request_id="mobile-test-01", prompt="mobile body")
        # Nor can a mobile request adopt an independently-owned desktop row.
        self.conn.execute(
            "INSERT INTO desktop_requests(request_id,kind,target,actor,repo_id,prompt_sha256,prompt_chars,"
            "state,detail_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'FAILED','{}','t','t')",
            ("desktop-owned-01", "codex", THREAD_ID, "opus", None, "digest", 1),
        )
        with self.assertRaises(IdempotencyConflict):
            self.mobile_send(request_id="desktop-owned-01")

    def test_mobile_claim_fails_closed_on_revocation_and_uses_communication_prefix(self):
        self.mobile_send(request_id="mobile-revoke-01")
        with patch.object(mobile_native, "check_app_claim",
                          side_effect=ValidationError("mobile_claim_revoked")):
            with self.assertRaisesRegex(ValidationError, "mobile_claim_revoked"):
                codex_delivery.claim(self.conn, request_id="mobile-revoke-01", target=THREAD_ID)
        row = self.conn.execute(
            "SELECT state,prompt,claim_token FROM codex_deliveries WHERE request_id=?",
            ("mobile-revoke-01",),
        ).fetchone()
        self.assertEqual((row["state"], row["prompt"], row["claim_token"]),
                         ("PENDING", "mobile body", None))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='codex_delivery' AND entity_id=?",
            ("mobile-revoke-01",),
        ).fetchone()[0], 0)
        with patch.object(mobile_native, "check_app_claim", return_value=None):
            claimed = codex_delivery.claim(self.conn, request_id="mobile-revoke-01", target=THREAD_ID)
        self.assertIn("仅用于通信", claimed["prompt"])
        self.assertIn("不构成训练批准", claimed["prompt"])
        self.assertIn("执行批准", claimed["prompt"])
        self.assertEqual(claimed["prompt"].count("[labops:codex-delivery:mobile-revoke-01]"), 1)

    def test_mobile_status_requires_exact_tuple_and_only_returns_marker_verified_reply(self):
        self.mobile_send(request_id="mobile-status-01")
        with patch.object(mobile_native, "check_app_claim", return_value=None):
            claimed = codex_delivery.claim(self.conn, request_id="mobile-status-01", target=THREAD_ID)
        for wrong in (
            {"device_id": "other-phone"},
            {"target_id": "other-target"},
            {"repo_id": "other-repo"},
            {"target": SESSION_ID},
        ):
            values = {"target": THREAD_ID, "repo_id": None, "device_id": "phone-1", "target_id": "target-1"}
            values.update(wrong)
            with self.subTest(wrong=wrong), self.assertRaisesRegex(
                ValidationError, "codex_mobile_status_not_authorized"
            ):
                codex_delivery.mobile_status(self.conn, request_id="mobile-status-01", **values)

        event = self.conn.execute(
            "SELECT detail_json FROM events WHERE entity_type='codex_delivery' AND entity_id=? "
            "AND to_state='CLAIMED' ORDER BY seq DESC LIMIT 1", ("mobile-status-01",)
        ).fetchone()
        marker = json.loads(event["detail_json"])["marker"]
        append_jsonl(self.fixture.rollout,
                     rollout_event("task_started", "unrelated-turn"),
                     rollout_event("task_complete", "unrelated-turn", last_agent_message="private ghost"))
        pending_observation = codex_delivery.mobile_status(
            self.conn, request_id="mobile-status-01", target=THREAD_ID,
            repo_id=None, device_id="phone-1", target_id="target-1",
        )
        self.assertEqual(pending_observation["phase"], "not_seen")
        self.assertNotIn("reply", pending_observation)
        append_jsonl(
            self.fixture.rollout,
            {"type": "event_msg", "payload": {"type": "user_message",
                                                 "message": claimed["prompt"],
                                                 "turn_id": "mobile-turn"}},
            rollout_event("task_started", "mobile-turn"),
            rollout_event("task_complete", "mobile-turn", last_agent_message="R" * 2000),
        )
        with patch.object(mobile_native, "check_app_claim", return_value=None):
            observed = codex_delivery.mobile_status(
                self.conn, request_id="mobile-status-01", target=f"codex://threads/{THREAD_ID.upper()}",
                repo_id=None, device_id="phone-1", target_id="target-1",
            )
        self.assertEqual((observed["state"], observed["phase"], observed["evidence"]),
                         ("CLAIMED", "completed", "exact_marker"))
        self.assertEqual(len(observed["reply"]), 1500)
        self.assertTrue(observed["reply"].endswith("…"))
        self.assertNotIn("prompt", observed)
        self.assertNotIn("target", observed)
        self.assertNotIn("repo_id", observed)
        self.assertNotIn("turn_id", observed)
        self.assertNotIn("hint", observed)
        with patch.object(mobile_native, "check_app_claim",
                          side_effect=ValidationError("device_revoked")):
            with self.assertRaisesRegex(ValidationError, "device_revoked"):
                codex_delivery.mobile_status(
                    self.conn, request_id="mobile-status-01", target=THREAD_ID,
                    repo_id=None, device_id="phone-1", target_id="target-1",
                )
        # Generic desktop/Opus status stays reply-free for a mobile row.
        self.assertNotIn("reply", codex_delivery.lookup(self.conn, request_id="mobile-status-01"))
        self.assertNotIn("reply", codex_delivery.status(self.conn, request_id="mobile-status-01"))

    def test_concurrent_hosts_resuming_one_busy_delivery_write_once(self):
        request = {**self.request, "actor": "opus", "transport": "auto"}
        append_jsonl(self.fixture.rollout, rollout_event("task_started", "busy"))
        queued = desktop.desktop_send(self.conn, **request, codex_connect=self.fail)
        self.assertEqual(queued["state"], "PENDING")
        append_jsonl(self.fixture.rollout, rollout_event("task_complete", "busy"))
        hosts_ready = Barrier(2, timeout=5)

        def worker(stream):
            def open_fake(_):
                hosts_ready.wait()
                return FastIpcClient(stream)
            with closing(connect()) as conn:
                return codex_delivery.process_idle(conn, codex_connect=open_fake)

        streams = [FakeCodexStream(), FakeCodexStream()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, streams))
        self.assertTrue(all(batch and batch[0]["state"] in ("SENDING", "SENT") for batch in results))
        methods = [json.loads(frame[4:]).get("method") for stream in streams for frame in stream.take_frames()]
        self.assertEqual(methods.count("thread-follower-start-turn"), 1)
        replay = desktop.desktop_send(self.conn, **request, codex_connect=self.fail)
        self.assertEqual((replay["state"], replay["replayed"]), ("SENT", True))

    def test_worker_handoff_and_outcome_replay(self):
        pending = self.send()
        self.assertEqual((pending["state"], pending["target"]), ("PENDING", THREAD_ID))
        self.assertNotIn("prompt", pending)
        claimed = mcp_worker._dispatch("codex_delivery_claim", self.identity | {"target": THREAD_ID}, "codex")
        self.assertEqual((claimed["state"], claimed["host_id"]), ("CLAIMED", "local"))
        self.assertTrue(claimed["prompt"].startswith("[labops:codex-delivery:relay-test-01]\n"))
        self.assertTrue(claimed["prompt"].endswith("\nrelay body"))
        self.assertIsNone(self.conn.execute("SELECT prompt FROM codex_deliveries").fetchone()[0])
        with self.assertRaisesRegex(ValidationError, "codex_delivery_not_pending"):
            codex_delivery.claim(self.conn, target=THREAD_ID, **self.identity)
        for actor in ("opus", "codex"):
            visible = mcp_worker._dispatch("desktop_status", self.identity, actor)
            self.assertNotIn("claim_token", visible)
            self.assertNotIn("prompt", visible)
        with self.assertRaisesRegex(ValidationError, "request_not_found"):
            mcp_worker._dispatch("desktop_status", self.identity, "secretary")
        finish = self.identity | {"claim_token": claimed["claim_token"], "outcome": "accepted"}
        self.assertEqual(mcp_worker._dispatch("codex_delivery_finish", finish, "codex")["state"], "ACCEPTED")
        self.assertTrue(mcp_worker._dispatch("codex_delivery_finish", finish, "codex")["replayed"])

    def test_replay_cannot_change_body_or_transport(self):
        self.send()
        self.assertTrue(self.send()["replayed"])
        with self.assertRaises(IdempotencyConflict):
            self.send(prompt="different")
        with self.assertRaises(IdempotencyConflict):
            self.send(transport="ipc")

    def test_default_worker_replays_handoff_even_after_pipe_returns(self):
        request = self.request.copy()
        del request["transport"]
        result = mcp_worker._dispatch("desktop_send", request, "opus")
        self.assertEqual(result["next_action"], "await_user_authorization_in_codex")
        self.assertIn(THREAD_ID, result["hint"])
        self.assertIn(request["request_id"], result["hint"])
        with patch.object(desktop_codex, "connect", side_effect=AssertionError("replay opened IPC")):
            self.assertTrue(mcp_worker._dispatch("desktop_send", request, "opus")["replayed"])
            for change in ({"prompt": "changed"}, {"target": SESSION_ID}, {"repo_id": "other"}):
                with self.subTest(change=change), self.assertRaises(IdempotencyConflict):
                    mcp_worker._dispatch("desktop_send", request | change, "opus")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM desktop_requests").fetchone()[0], 0)

    def test_absent_start_handler_preserves_one_request_on_official_route(self):
        args = self.request | {"transport": "auto", "actor": "opus"}
        stream = FakeCodexStream(mode="start_no_handler")
        result = desktop.desktop_send(self.conn, **args, codex_connect=lambda _: FastIpcClient(stream))
        self.assertEqual((result["state"], result["next_action"]), ("PENDING", "await_user_authorization_in_codex"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM desktop_requests").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM codex_deliveries").fetchone()[0], 1)
        self.assertTrue(desktop.desktop_send(self.conn, **args, codex_connect=self.fail)["replayed"])
        self.assertEqual(codex_delivery.process_idle(self.conn, codex_connect=self.fail), [])
        self.assertEqual(codex_delivery.claim(self.conn, target=THREAD_ID, **self.identity)["state"], "CLAIMED")

    def test_owner_without_external_input_capability_never_receives_a_message(self):
        stream = FakeCodexStream(mode="unsupported_input")
        args = self.request | {"transport": "auto", "actor": "opus"}
        result = desktop.desktop_send(self.conn, **args, codex_connect=lambda _: FastIpcClient(stream))
        self.assertEqual(result["next_action"], "await_user_authorization_in_codex")
        methods = [json.loads(frame[4:]).get("method") for frame in stream.take_frames()]
        self.assertNotIn("thread-follower-start-turn", methods)

    def test_idle_queue_switches_once_only_on_absent_start_handler(self):
        args = self.request | {"transport": "auto", "actor": "opus"}
        append_jsonl(self.fixture.rollout, rollout_event("task_started", "existing"))
        pending = desktop.desktop_send(self.conn, **args, codex_connect=self.fail)
        self.assertEqual(pending["next_action"], "wait_for_idle")
        append_jsonl(self.fixture.rollout, rollout_event("task_complete", "existing"))
        codex_delivery.process_idle(self.conn, codex_connect=lambda _: FastIpcClient(FakeCodexStream(mode="start_no_handler")))
        self.assertEqual(codex_delivery.status(self.conn, **self.identity)["next_action"], "await_user_authorization_in_codex")
        self.assertEqual(codex_delivery.process_idle(self.conn, codex_connect=self.fail), [])

    def test_auto_handoff_only_handles_missing_pipe_for_opus(self):
        for reason in ("access_denied", "pipe_busy", "open_failed"):
            error = ValidationError("codex_ipc_unavailable", detail={"reason": reason})
            with self.subTest(reason=reason), patch.object(desktop_codex, "connect", side_effect=error):
                with self.assertRaises(ValidationError) as raised:
                    self.send(transport="auto")
                self.assertEqual(raised.exception.detail, {"reason": reason})
        for actor, origin in (("gemini", "mcp"), ("secretary", "wechat")):
            with self.subTest(actor=actor), self.assertRaisesRegex(ValidationError, "codex_ipc_unavailable"):
                desktop.desktop_send(self.conn, **(self.request | {"transport": "auto"}), actor=actor, origin=origin)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM codex_deliveries").fetchone()[0], 0)

    def test_competing_auto_and_explicit_requests_use_the_first_committed_route(self):
        args = self.request | {"transport": "auto", "actor": "opus"}

        def handoff_before_ipc_reservation(_):
            self.send()
            return FastIpcClient(stream)

        stream = FakeCodexStream()
        result = desktop.desktop_send(self.conn, **args, codex_connect=handoff_before_ipc_reservation)
        self.assertTrue(result["replayed"])
        self.assertEqual(result["state"], "PENDING")
        self.assertTrue(stream.closed)
        self.assertNotIn("thread-follower-start-turn", [json.loads(frame[4:]).get("method")
                                                        for frame in stream.take_frames()])

        def ipc_before_handoff_reservation(_):
            desktop.desktop_send(self.conn, **(args | {"transport": "ipc"}),
                                 codex_connect=lambda _: FastIpcClient(FakeCodexStream()))
            raise ValidationError("codex_ipc_unavailable", detail={"reason": "pipe_not_found"})

        args["request_id"] = "second-route-test"
        result = desktop.desktop_send(self.conn, **args, codex_connect=ipc_before_handoff_reservation)
        self.assertTrue(result["replayed"])
        self.assertEqual(result["state"], "SENT")
        self.assertIsNone(codex_delivery.lookup(self.conn, request_id=args["request_id"]))

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "mcp not installed")
    def test_claude_stdio_send_without_transport_gets_pending_handoff(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def roundtrip():
            env = dict(os.environ, LABOPS_ACTOR="opus", PYTHONPATH=str(ROOT / "src"),
                       LABOPS_CODEX_IPC_PIPE=str(self.fixture.root / "missing-ipc"))
            params = StdioServerParameters(command=sys.executable, args=["-m", "labops.mcp_server"], env=env)
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                request = self.request.copy()
                del request["transport"]
                sent = await session.call_tool("desktop_send", request)
                self.assertFalse(sent.is_error, sent.content)
                result = json.loads(sent.content[0].text)
                self.assertEqual((result["state"], result["transport"]), ("PENDING", "codex_app"))
                status = await session.call_tool("desktop_status", self.identity)
                self.assertFalse(status.is_error, status.content)
                self.assertEqual(json.loads(status.content[0].text)["next_action"], result["next_action"])

        asyncio.run(roundtrip())

    def test_cli_selects_codex_app_transport(self):
        args = cli.build_parser().parse_args(["desktop", "send", "--kind", "codex", "--transport", "codex_app",
                                              "--target", THREAD_ID, "--request-id", "relay-cli-01", "--prompt", "fixture"])
        self.assertEqual(cli.dispatch(args)["state"], "PENDING")

    def test_upgrade_from_v16_preserves_original_desktop_requests(self):
        self.conn.execute("DROP TABLE codex_deliveries")
        self.conn.execute("UPDATE meta SET value='16' WHERE key='schema_version'")
        self.conn.execute(
            "INSERT INTO desktop_requests(request_id,kind,target,actor,prompt_sha256,prompt_chars,state,"
            "detail_json,created_at,updated_at) VALUES('old-send','codex',?,'opus','sha',1,'FAILED','{}','t','t')",
            (THREAD_ID,),
        )
        migrate(self.conn)
        self.assertEqual(self.conn.execute("SELECT state FROM desktop_requests").fetchone()[0], "FAILED")
        self.assertEqual(self.send()["state"], "PENDING")

    def test_target_and_repo_validation(self):
        with self.assertRaisesRegex(ValidationError, "codex_thread_unknown"):
            self.send(target=SESSION_ID)
        self.conn.execute("INSERT INTO repos(repo_id,path,created_at) VALUES('test',?,'t')",
                          (str(self.fixture.root / "other"),))
        with self.assertRaisesRegex(ValidationError, "target_repo_mismatch"):
            self.send(repo_id="test")
        self.send()
        with self.assertRaisesRegex(ValidationError, "codex_delivery_target_mismatch"):
            codex_delivery.claim(self.conn, target=SESSION_ID, **self.identity)
        self.assertEqual(codex_delivery.status(self.conn, **self.identity)["state"], "PENDING")

    def test_wrong_claim_and_ambiguous_send_cannot_be_reclaimed(self):
        self.send()
        claimed = codex_delivery.claim(self.conn, target=THREAD_ID, **self.identity)
        with self.assertRaisesRegex(ValidationError, "codex_delivery_invalid_claim"):
            codex_delivery.finish(self.conn, claim_token="wrong", outcome="accepted", **self.identity)
        finish = self.identity | {"claim_token": claimed["claim_token"]}
        self.assertEqual(codex_delivery.finish(self.conn, outcome="unknown", **finish)["state"], "UNKNOWN")
        with self.assertRaisesRegex(ValidationError, "codex_delivery_already_finished"):
            codex_delivery.finish(self.conn, outcome="accepted", **finish)
        with self.assertRaisesRegex(ValidationError, "codex_delivery_not_pending"):
            codex_delivery.claim(self.conn, target=THREAD_ID, **self.identity)

    def test_claim_records_marker_coordinates_and_status_does_not_infer_completion(self):
        self.send()
        claimed = codex_delivery.claim(self.conn, target=THREAD_ID, **self.identity)
        event = self.conn.execute(
            "SELECT detail_json FROM events WHERE entity_type='codex_delivery' AND entity_id=? "
            "AND to_state='CLAIMED' ORDER BY seq DESC LIMIT 1",
            (self.request["request_id"],),
        ).fetchone()
        detail = json.loads(event["detail_json"])
        self.assertEqual(detail["thread_id"], THREAD_ID)
        self.assertEqual(detail["segment"], Path(detail["rollout_path"]).name)
        self.assertEqual(detail["marker"], "[labops:codex-delivery:relay-test-01]")
        self.assertEqual(detail["offset"], detail["baseline_offset"])
        self.assertIsInstance(detail["baseline_offset"], int)
        self.assertNotIn("prompt", detail)
        self.assertNotIn("claim_token", detail)
        self.assertNotIn("prompt", codex_delivery.status(self.conn, **self.identity))
        self.assertEqual(codex_delivery.status(self.conn, **self.identity)["phase"], "not_seen")

        append_jsonl(self.fixture.rollout, rollout_event("task_started", "ghost"),
                     rollout_event("task_complete", "ghost", last_agent_message="ghost reply"))
        ghost = codex_delivery.lookup(self.conn, request_id=self.request["request_id"])
        self.assertEqual((ghost["state"], ghost["phase"]), ("CLAIMED", "not_seen"))
        self.assertNotIn("reply", ghost)

        marker = detail["marker"]
        append_jsonl(
            self.fixture.rollout,
            {"type": "event_msg", "payload": {"type": "user_message",
                                                   "message": marker + "\nactual input",
                                                   "turn_id": "handoff-turn"}},
            rollout_event("task_started", "handoff-turn"),
        )
        running = codex_delivery.status(self.conn, **self.identity)
        self.assertEqual((running["state"], running["phase"], running["evidence"]),
                         ("CLAIMED", "running", "exact_marker"))
        append_jsonl(self.fixture.rollout,
                     rollout_event("task_complete", "handoff-turn", last_agent_message="real reply"))
        completed = codex_delivery.lookup(self.conn, request_id=self.request["request_id"])
        self.assertEqual((completed["state"], completed["phase"]), ("CLAIMED", "completed"))
        self.assertNotIn("reply", completed)
        self.assertEqual(codex_delivery.status(self.conn, **self.identity)["reply"], "real reply")
        self.assertNotIn("reply", mcp_worker._dispatch("desktop_status", self.identity, "opus"))
        self.assertEqual(self.conn.execute(
            "SELECT state FROM codex_deliveries WHERE request_id=?", (self.request["request_id"],)
        ).fetchone()[0], "CLAIMED")

        next_request = self.request | {"request_id": "relay-next-01", "prompt": "next body"}
        self.assertEqual(self.send(**{"request_id": next_request["request_id"],
                                      "prompt": next_request["prompt"]})["state"], "PENDING")
        next_claim = codex_delivery.claim(self.conn, request_id="relay-next-01", target=THREAD_ID)
        self.assertEqual(next_claim["state"], "CLAIMED")

    def test_accepted_claim_requires_same_marker_before_next_claim_and_interrupted_releases(self):
        self.send()
        claimed = codex_delivery.claim(self.conn, target=THREAD_ID, **self.identity)
        finish = self.identity | {"claim_token": claimed["claim_token"], "outcome": "accepted"}
        self.assertEqual(codex_delivery.finish(self.conn, **finish)["state"], "ACCEPTED")
        self.assertEqual(codex_delivery.status(self.conn, **self.identity)["phase"], "not_seen")

        self.send(request_id="relay-next-02", prompt="second body")
        with self.assertRaisesRegex(ValidationError, "codex_send_in_progress"):
            codex_delivery.claim(self.conn, request_id="relay-next-02", target=THREAD_ID)

        event = self.conn.execute(
            "SELECT detail_json FROM events WHERE entity_type='codex_delivery' AND entity_id=? "
            "AND to_state='CLAIMED' ORDER BY seq DESC LIMIT 1", (self.request["request_id"],)
        ).fetchone()
        marker = json.loads(event["detail_json"])["marker"]
        append_jsonl(
            self.fixture.rollout,
            {"type": "event_msg", "payload": {"type": "user_message",
                                                   "message": marker + "\naccepted body",
                                                   "turn_id": "accepted-turn"}},
            rollout_event("task_started", "accepted-turn"),
            rollout_event("task_complete", "accepted-turn", last_agent_message="accepted reply"),
        )
        observed = codex_delivery.status(self.conn, **self.identity)
        self.assertEqual((observed["state"], observed["phase"], observed["reply"]),
                         ("ACCEPTED", "completed", "accepted reply"))
        self.assertEqual(codex_delivery.claim(
            self.conn, request_id="relay-next-02", target=THREAD_ID,
        )["state"], "CLAIMED")

        self.send(request_id="relay-next-03", prompt="third body")
        with self.assertRaisesRegex(ValidationError, "codex_send_in_progress"):
            codex_delivery.claim(self.conn, request_id="relay-next-03", target=THREAD_ID)
        second_event = self.conn.execute(
            "SELECT detail_json FROM events WHERE entity_type='codex_delivery' AND entity_id=? "
            "AND to_state='CLAIMED' ORDER BY seq DESC LIMIT 1", ("relay-next-02",)
        ).fetchone()
        second_marker = json.loads(second_event["detail_json"])["marker"]
        append_jsonl(
            self.fixture.rollout,
            {"type": "event_msg", "payload": {"type": "user_message",
                                                   "message": second_marker + "\nsecond body",
                                                   "turn_id": "interrupted-turn"}},
            rollout_event("task_started", "interrupted-turn"),
            rollout_event("turn_aborted", "interrupted-turn"),
        )
        interrupted = codex_delivery.lookup(self.conn, request_id="relay-next-02")
        self.assertEqual((interrupted["state"], interrupted["phase"]), ("CLAIMED", "interrupted"))
        self.assertEqual(codex_delivery.claim(
            self.conn, request_id="relay-next-03", target=THREAD_ID,
        )["state"], "CLAIMED")
