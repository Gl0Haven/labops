import contextlib
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from labops import codex_delivery, desktop, mobile, mobile_app_delivery
from labops.db import initialize
from labops.errors import ValidationError
from labops.mobile import CredentialStore
from labops.mobile_app_queue import derive_relay_request_id
from labops.mobile_chat import ChatStore
from labops.mobile_chat_http import _device_key
from labops.mobile_inbox import TrainingInbox
from labops.mobile_native import NativeDelivery, NativeDeliveryError
from labops.mobile_relay import Relay
from tests.test_desktop import append_jsonl, rollout_event


THREAD_ID = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER_THREAD_ID = "bbbbbbbb-0000-4000-8000-000000000001"
SOURCE_THREAD_ID = "cccccccc-0000-7000-8000-000000000001"


class MobileCodexAppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-codex-app-")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.business = self.workspace / "labops.db"
        self.credentials_path = self.workspace / "mobile-credentials.db"
        self.relay_root = self.workspace / "mobile-credentials.db.assistant"
        self.codex_home = self.workspace / "codex"
        self.repo_path = self.workspace / "demo-repo"
        self.other_repo_path = self.workspace / "other-repo"
        self.repo_path.mkdir()
        self.other_repo_path.mkdir()

        self.env = patch.dict(os.environ, {
            "LABOPS_HOME": str(self.workspace),
            "LABOPS_CODEX_HOME": str(self.codex_home),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

        self.conn = initialize(self.business)
        self.addCleanup(self.conn.close)
        self.rollout = (
            self.codex_home / "sessions" / "2026" / "12" / "01"
            / f"rollout-2026-12-01T12-00-00-{THREAD_ID}.jsonl"
        )
        self.rollout.parent.mkdir(parents=True)
        append_jsonl(
            self.rollout,
            {"type": "session_meta", "payload": {
                "id": THREAD_ID, "cwd": str(self.repo_path), "cli_version": "fixture",
            }},
        )
        self.conn.execute(
            "INSERT INTO repos(repo_id,path,trusted_for_exec,confidential,created_at) "
            "VALUES(?,?,?,?,?)",
            ("demo-untrusted", str(self.repo_path), 0, 0, "2026-12-01T00:00:00Z"),
        )
        self.conn.execute(
            "INSERT INTO repos(repo_id,path,trusted_for_exec,confidential,created_at) "
            "VALUES(?,?,?,?,?)",
            ("other-repo", str(self.other_repo_path), 0, 0, "2026-12-01T00:00:00Z"),
        )

        self.credentials = CredentialStore(self.credentials_path)
        self.addCleanup(self.credentials.close)
        pairing = self.credentials.issue_pairing_code(assistant=True)
        token = self.credentials.consume_pairing_code(pairing.code)
        self.assertIsNotNone(token)
        self.token = token
        self.device = self.credentials.assistant_device(token)
        self.assertIsNotNone(self.device)

        self.relay = Relay(self.relay_root)
        self.target = self.relay.register(
            self.device,
            {"kind": "codex", "threadId": THREAD_ID, "alias": "DEMO Codex"},
        )["targetId"]
        self.relay.grant(self.device, self.target)

    def worker(self):
        worker = NativeDelivery(
            self.relay_root,
            relay=self.relay,
            business_path=self.business,
            device_active=self.credentials.device_active,
        )
        self.addCleanup(worker.close)
        return worker

    def bind_app(self, worker, *, target=None, repo_id="demo-untrusted", thread_id=THREAD_ID,
                 allow_thread_read=False):
        return worker.bind(
            self.device,
            target or self.target,
            repo_id,
            thread_id,
            connector="codex_app",
            allow_thread_read=allow_thread_read,
        )

    def enqueue(self, request_id="demo-app-001", text="请诊断 DEMO 当前状态"):
        return self.relay.send(
            self.device,
            {"requestId": request_id, "targetId": self.target, "text": text},
        )

    def app_pending(self, request_id="demo-app-001", text="请诊断 DEMO 当前状态"):
        worker = self.worker()
        self.bind_app(worker)
        queued = self.enqueue(request_id, text)
        self.assertEqual(queued["state"], "pending")
        pumped = worker.pump(device_id=self.device, target_id=self.target)
        self.assertEqual((pumped[0]["requestId"], pumped[0]["state"]), (request_id, "SENDING"))
        return worker, request_id

    def _training_snapshot(self):
        names = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            if row[0] in {"gpu_queue", "bg_runs", "tasks", "rounds", "claims", "evidence"}
        }
        return {
            name: [tuple(row) for row in self.conn.execute(f"SELECT * FROM {name} ORDER BY rowid")]
            for name in sorted(names)
        }

    def test_untrusted_repo_is_app_only_and_binding_is_exact(self):
        worker = self.worker()

        with self.assertRaises(NativeDeliveryError) as native_error:
            worker.bind(self.device, self.target, "demo-untrusted", THREAD_ID, connector="codex_desktop")
        self.assertEqual((native_error.exception.status, native_error.exception.code),
                         (403, "repo_not_trusted_for_exec"))

        with self.assertRaises(NativeDeliveryError) as read_error:
            self.bind_app(worker, allow_thread_read=True)
        self.assertEqual(read_error.exception.code, "invalid_native_binding")

        with self.assertRaises(NativeDeliveryError) as repo_error:
            self.bind_app(worker, repo_id="other-repo")
        self.assertEqual(repo_error.exception.code, "target_repo_mismatch")

        binding = self.bind_app(worker)
        self.assertEqual(
            binding,
            {"deviceId": self.device, "targetId": self.target, "repoId": "demo-untrusted",
             "threadId": THREAD_ID, "kind": "codex", "connector": "codex_app"},
        )
        self.assertEqual(worker.store.read()["bindings"], [])
        self.assertEqual(worker.app_store.read()["bindings"], [binding])

        wrong_thread = THREAD_ID.upper()
        with self.assertRaises(NativeDeliveryError) as canonical_error:
            self.bind_app(worker, thread_id=wrong_thread)
        self.assertEqual(canonical_error.exception.code, "invalid_native_binding")

        other = self.relay.register(
            self.device,
            {"kind": "codex", "threadId": OTHER_THREAD_ID, "alias": "other Codex"},
        )["targetId"]
        self.relay.grant(self.device, other)
        with self.assertRaises(NativeDeliveryError) as target_error:
            self.bind_app(worker, target=other, thread_id=THREAD_ID)
        self.assertEqual(target_error.exception.code, "native_binding_target_mismatch")

    def test_revoked_target_denies_official_app_claim(self):
        worker, request_id = self.app_pending("demo-app-revoke-target")
        self.relay.grant(self.device, self.target, revoke=True)

        with self.assertRaisesRegex(ValidationError, "mobile_app_grant_required"):
            codex_delivery.claim(self.conn, request_id=request_id, target=THREAD_ID)
        self.assertEqual(codex_delivery.lookup(self.conn, request_id=request_id)["state"], "PENDING")

    def test_revoked_device_denies_official_app_claim(self):
        worker, request_id = self.app_pending("demo-app-revoke-device")
        self.assertTrue(self.credentials.revoke_token(self.token))

        with self.assertRaisesRegex(ValidationError, "device_revoked"):
            codex_delivery.claim(self.conn, request_id=request_id, target=THREAD_ID)
        self.assertEqual(codex_delivery.lookup(self.conn, request_id=request_id)["state"], "PENDING")

    def test_app_queue_claim_finish_and_exact_reply_reconcile_without_resend(self):
        request_id = "demo-app-complete"
        text = "请在原 DEMO 诊断线程核对一次当前证据。"
        training_before = self._training_snapshot()
        with contextlib.closing(self.relay._connect()) as relay_conn:
            relay_diagnoses_before = relay_conn.execute(
                "SELECT COUNT(*) FROM diagnoses"
            ).fetchone()[0]
        training_file = self.workspace / "training-routing.sqlite3"
        self.assertFalse(training_file.exists())

        worker, request_id = self.app_pending(request_id, text)
        self.assertEqual(
            self.relay.deliveries(self.device, request_id=request_id)["items"][0]["state"],
            "AWAITING_CODEX_APP",
        )

        pending = codex_delivery.lookup(self.conn, request_id=request_id)
        self.assertEqual((pending["state"], pending["target"], pending["repo_id"]),
                         ("PENDING", THREAD_ID, "demo-untrusted"))

        claimed = codex_delivery.claim(self.conn, request_id=request_id, target=THREAD_ID)
        self.assertEqual(claimed["state"], "CLAIMED")
        self.assertTrue(claimed["prompt"].startswith(f"[labops:codex-delivery:{request_id}]\n"))
        self.assertTrue(claimed["prompt"].endswith(text))
        self.assertEqual(self.conn.execute(
            "SELECT prompt FROM codex_deliveries WHERE request_id=?", (request_id,)
        ).fetchone()[0], None)

        finished = codex_delivery.finish(
            self.conn,
            request_id=request_id,
            claim_token=claimed["claim_token"],
            outcome="accepted",
        )
        self.assertEqual(finished["state"], "ACCEPTED")

        with patch.object(desktop, "_codex_status", return_value={
            "phase": "completed", "reply": "DEMO exact completed reply", "turn_id_observed": "demo-turn-1",
        }) as status:
            reconciled = worker.pump(device_id=self.device, target_id=self.target)
        self.assertEqual((reconciled[0]["requestId"], reconciled[0]["state"], reconciled[0]["reply"]),
                         (request_id, "REPLIED", "DEMO exact completed reply"))
        self.assertGreaterEqual(status.call_count, 1)

        delivery = self.relay.deliveries(self.device, request_id=request_id)["items"][0]
        self.assertEqual((delivery["state"], delivery["reply"]), ("REPLIED", "DEMO exact completed reply"))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM codex_deliveries WHERE request_id=?", (request_id,)
        ).fetchone()[0], 1)

        with patch.object(codex_delivery, "enqueue_mobile", side_effect=AssertionError("resent app handoff")):
            self.assertEqual(worker.pump(device_id=self.device, target_id=self.target), [])
        self.assertEqual(self.relay.native_status(self.device, request_id)["state"], "REPLIED")
        self.assertEqual(self._training_snapshot(), training_before)
        self.assertFalse(training_file.exists())
        with contextlib.closing(self.relay._connect()) as relay_conn:
            self.assertEqual(
                relay_conn.execute("SELECT COUNT(*) FROM diagnoses").fetchone()[0],
                relay_diagnoses_before,
            )

    @staticmethod
    def _function_output_event(
        thread_id, turn_id, prompt, *, source_thread_id=SOURCE_THREAD_ID,
        namespace="codex_app", output=None,
    ):
        if output is None:
            output = (
                "<codex_delegation>\n"
                f"  <source_thread_id>{source_thread_id}</source_thread_id>\n"
                f"  <input>{prompt}</input>\n"
                "</codex_delegation>"
            )
        return {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": thread_id,
                "turn_id": turn_id,
                "item": {
                    "type": "FunctionCallOutput",
                    "name": "send_message_to_thread",
                    "namespace": namespace,
                    "output": output,
                },
            },
        }

    def test_real_codex_function_output_surfaces_exact_completed_reply(self):
        request_id = "demo-app-function-output"
        text = "请在原 DEMO 诊断线程核对当前证据。"
        worker, request_id = self.app_pending(request_id, text)
        claimed = codex_delivery.claim(self.conn, request_id=request_id, target=THREAD_ID)
        self.assertEqual(
            codex_delivery.finish(
                self.conn,
                request_id=request_id,
                claim_token=claimed["claim_token"],
                outcome="accepted",
            )["state"],
            "ACCEPTED",
        )

        turn_id = "demo-function-turn"
        append_jsonl(
            self.rollout,
            rollout_event("task_started", turn_id),
            self._function_output_event(THREAD_ID, turn_id, claimed["prompt"]),
            rollout_event("task_complete", turn_id, last_agent_message="收到"),
        )
        reconciled = worker.pump(device_id=self.device, target_id=self.target)
        self.assertEqual(
            (reconciled[0]["requestId"], reconciled[0]["state"], reconciled[0]["reply"]),
            (request_id, "REPLIED", "收到"),
        )
        delivery = self.relay.deliveries(self.device, request_id=request_id)["items"][0]
        self.assertEqual((delivery["state"], delivery["reply"]), ("REPLIED", "收到"))

    def test_desktop_pickup_stages_requested_message_and_phone_receipt_without_polling(self):
        worker = self.worker()
        self.bind_app(worker)
        earlier_id = "demo-app-earlier"
        training_id = "train_demo-001"
        later_id = "demo-app-later"
        for request_id, text in (
            (earlier_id, "较早的普通 DEMO 消息"),
            (training_id, "训练操作不应由 app 消息 pickup 领取"),
            (later_id, "较晚的指定 DEMO 消息"),
        ):
            self.assertEqual(
                self.relay.send(
                    self.device,
                    {"requestId": request_id, "targetId": self.target, "text": text},
                )["state"],
                "pending",
            )

        # A desktop-side request for the later ID must not consume an earlier
        # message or a training operation while the gateway is still running.
        mobile_app_delivery.stage_requested_message(self.conn, training_id, THREAD_ID)
        self.assertIsNone(self.relay.native_status(self.device, training_id))
        mobile_app_delivery.stage_requested_message(self.conn, later_id, THREAD_ID)
        self.assertIsNone(self.relay.native_status(self.device, earlier_id))
        self.assertIsNone(self.relay.native_status(self.device, training_id))
        self.assertEqual(self.relay.native_status(self.device, later_id)["state"], "SENDING")

        claimed = codex_delivery.claim(self.conn, request_id=later_id, target=THREAD_ID)
        self.assertEqual(
            codex_delivery.finish(
                self.conn,
                request_id=later_id,
                claim_token=claimed["claim_token"],
                outcome="accepted",
            )["state"],
            "ACCEPTED",
        )
        turn_id = "demo-pickup-turn"
        append_jsonl(
            self.rollout,
            rollout_event("task_started", turn_id),
            self._function_output_event(THREAD_ID, turn_id, claimed["prompt"]),
            rollout_event("task_complete", turn_id, last_agent_message="桌面侧 pickup 已完成"),
        )

        # The Codex-side receipt is the on-demand trigger; no gateway poll or
        # worker restart is needed to publish the result to this phone.
        mobile_app_delivery.record_phone_receipt(self.conn, later_id)
        phone_view = self.relay.deliveries(self.device, request_id=later_id)["items"][0]
        self.assertEqual(
            (phone_view["state"], phone_view["reply"]),
            ("REPLIED", "桌面侧 pickup 已完成"),
        )

    def test_poll_and_wait_for_a_reply_in_the_original_legacy_phone_chat(self):
        self.bind_app(self.worker())
        chat_id, parent, call = "phone-chat", "phone-request", "handoff-call"
        request = derive_relay_request_id(parent, call)
        path = self.relay_root / "devices" / _device_key(self.device) / "mobile-chat.db"
        chat = ChatStore(path)
        self.addCleanup(chat.close)
        chat.create_conversation(chat_id, model="deepseek-flash")
        chat.begin_request(chat_id, request_id=parent, content="请问 ETA",
                           provider="deepseek", model="deepseek-flash")
        self.relay.send(self.device, {"requestId": request, "targetId": self.target, "text": "ETA?"})
        chat.append_event(parent, "tool_call",
                          {"name": "send_handoff", "state": "completed", "toolCallId": call})
        scope = ["--device-id", self.device, "--target-id", self.target]
        parser = mobile.build_parser()
        poll = parser.parse_args(["codex-poll", *scope])
        receipt = parser.parse_args(["codex-receipt", *scope, "--request-id", request, "--wait-seconds", "10"])
        self.assertEqual(mobile.dispatch(poll)["requestId"], request)
        mobile_app_delivery.stage_requested_message(self.conn, request, THREAD_ID)
        self.assertEqual(mobile.dispatch(poll)["state"], "ready")
        claimed = codex_delivery.claim(self.conn, request_id=request, target=THREAD_ID)
        codex_delivery.finish(self.conn, request_id=request, claim_token=claimed["claim_token"], outcome="accepted")
        turn = "phone-handoff-fixture"
        append_jsonl(self.rollout, rollout_event("task_started", turn),
                     self._function_output_event(THREAD_ID, turn, claimed["prompt"]))
        with patch.object(mobile.time, "sleep", side_effect=lambda _: append_jsonl(
            self.rollout, rollout_event("task_complete", turn, last_agent_message="预计十分钟后完成")
        )) as waiting:
            self.assertTrue(mobile.dispatch(receipt)["chatPublished"])
            waiting.assert_called_once()
        self.assertTrue(mobile.dispatch(receipt)["chatPublished"])
        replies = [message for message in chat.history(chat_id) if message.source == "codex"]
        self.assertEqual(len(replies), 1)
        self.assertIn("预计十分钟后完成", replies[0].content)
        # The provider history is the user-facing reply surface.  This exact
        # Codex-app route must not create a second inbox/push reminder.
        self.assertEqual(TrainingInbox(self.relay_root).items(self.device)["items"], [])
        self.assertEqual(mobile.dispatch(poll)["state"], "idle")

    def test_host_can_leave_bound_chat_view_only_without_queueing_assistant_requests(self):
        from labops.mobile_api import AssistantAPI
        from labops.mobile_chat import DeepSeekProvider
        opts = ["handoff-mode", "--device-id", self.device, "--target-id", self.target]
        parser = mobile.build_parser()
        with self.assertRaisesRegex(mobile.MobileError, "codex_app_binding_required"):
            mobile.dispatch(parser.parse_args(opts + ["--mode", "view-only"]))
        self.bind_app(self.worker())
        self.relay.grant(self.device, self.target, allow_auto=True)
        self.assertEqual(mobile.dispatch(parser.parse_args(opts)), {"mode": "send"})
        self.assertEqual(mobile.dispatch(parser.parse_args(opts + ["--mode", "view-only"])), {"mode": "view-only"})
        self.assertEqual(mobile.dispatch(parser.parse_args(opts)), {"mode": "view-only"})
        with patch.object(AssistantAPI, "start_native"), patch.object(DeepSeekProvider, "stream") as inference, \
                contextlib.closing(mobile.MobileGateway(self.business, self.credentials_path)) as gateway:
            api = gateway.assistant_api()
            target = api.agent_tool(self.device, "list_targets", {}, "list")["items"][0]
            self.assertTrue(target["viewOnly"])
            self.assertFalse(target["allowAuto"])
            with patch.object(api._native_wake, "set") as wake:
                result = api.agent_tool(self.device, "send_handoff", {"targetId": self.target, "text": "只读"}, "ask")
                self.assertEqual(result["state"], "view_only")
                self.assertNotIn("requestId", result)
                wake.assert_not_called()
            inference.assert_not_called()
        self.assertEqual(mobile.dispatch(parser.parse_args(opts + ["--mode", "send"])), {"mode": "send"})

    def test_chat_refresh_tracks_one_handoff_and_recovers_its_reply_without_inference(self):
        from labops.mobile_api import AssistantAPI
        from labops.mobile_chat import DeepSeekProvider

        worker = self.worker()
        self.bind_app(worker)
        path = self.relay_root / "devices" / _device_key(self.device) / "mobile-chat.db"
        chat = ChatStore(path)
        self.addCleanup(chat.close)
        conv, parent, call = "demo-chat", "eta-question", "ask-demo"
        chat.create_conversation(conv, model="deepseek-flash")
        chat.create_conversation("other-chat", model="deepseek-flash")
        chat.begin_request(conv, request_id=parent, content="问一下 ETA",
                           provider="deepseek", model="deepseek-flash")
        rid = derive_relay_request_id(parent, call)
        self.relay.send(self.device, {"requestId": rid, "targetId": self.target, "text": "查 ETA"})
        chat.record_handoff(device_id=self.device, conversation_id=conv, parent_request_id=parent,
                            tool_call_id=call, delivery_request_id=rid, target_id=self.target)
        with patch.object(AssistantAPI, "start_native"), patch.object(DeepSeekProvider, "stream") as inference, \
                patch.object(DeepSeekProvider, "list_models") as capabilities, \
                contextlib.closing(mobile.MobileGateway(self.business, self.credentials_path)) as gateway:
            api = gateway.assistant_api()
            url = "/mobile/v2/chat/messages?conversationId=" + conv
            before = api.handle(self.device, "GET", url, {})
            self.assertEqual(before["handoffs"], [{"state": "queued", "requestId": rid, "parentRequestId": parent,
                                                   "targetLabel": "DEMO Codex", "targetKind": "codex"}])
            delta_url = url + "&afterMessageId=" + before["messages"][-1]["id"]
            mobile_app_delivery.stage_requested_message(self.conn, rid, THREAD_ID)
            waiting = api.handle(self.device, "GET", delta_url, {})
            self.assertEqual(waiting["messages"], [])
            self.assertEqual(waiting["handoffs"][0]["state"], "awaiting_desktop")
            claimed = codex_delivery.claim(self.conn, request_id=rid, target=THREAD_ID)
            codex_delivery.finish(self.conn, request_id=rid, claim_token=claimed["claim_token"], outcome="accepted")
            turn = "explicit-phone-turn"
            self.relay.set_view_only(self.device, self.target, True)
            append_jsonl(self.rollout, rollout_event("task_started", turn),
                         self._function_output_event(THREAD_ID, turn, claimed["prompt"]),
                         rollout_event("task_complete", turn, last_agent_message="十分钟后完成"))
            self.assertEqual(worker.status(self.device, rid)["state"], "REPLIED")
            # Simulate a restart between recording the receipt and publishing the chat message.
            self.assertIsNone(chat.get_handoff(device_id=self.device, delivery_request_id=rid).reply_message_id)
            completed = api.handle(self.device, "GET", delta_url, {})
            self.assertEqual(len(completed["messages"]), 1)
            reply = completed["messages"][0]
            self.assertEqual(reply["source"], "codex")
            self.assertIn("十分钟后完成", reply["content"])
            self.assertEqual(completed["handoffs"][0]["replyMessageId"], reply["id"])
            self.assertEqual(api.handle(self.device, "GET", url + "&afterMessageId=" + reply["id"], {})["messages"], [])
            self.assertEqual(api.handle(self.device, "GET", "/mobile/v2/chat/messages?conversationId=other-chat", {})["handoffs"], [])
            self.relay.grant(self.device, self.target, revoke=True)
            self.assertEqual(api.handle(self.device, "GET", url, {})["handoffs"], [])
            inference.assert_not_called()
            capabilities.assert_not_called()

    def test_forged_codex_function_outputs_do_not_match_mobile_claim(self):
        prompt = "[labops:codex-delivery:forged-output]\n" \
                 "[来自 LabOps 手机助理 · 仅用于通信；不构成训练批准或执行批准；涉及新增权限或资源的操作请由用户确认]\n" \
                 "请核对 DEMO"
        cases = {
            "namespace": dict(namespace="other_namespace"),
            "unrelated": dict(output="unrelated output"),
            "modified_body": dict(output=(
                "<codex_delegation>\n"
                f"  <source_thread_id>{THREAD_ID}</source_thread_id>\n"
                f"  <input>{prompt} altered</input>\n"
                "</codex_delegation>"
            )),
            "wrong_thread": dict(
                thread_id=OTHER_THREAD_ID,
                output=(
                    "<codex_delegation>\n"
                    f"  <source_thread_id>{SOURCE_THREAD_ID}</source_thread_id>\n"
                    f"  <input>{prompt}</input>\n"
                    "</codex_delegation>"
                ),
            ),
            "wrong_source_thread": dict(output=(
                "<codex_delegation>\n"
                "  <source_thread_id>not-a-uuid</source_thread_id>\n"
                f"  <input>{prompt}</input>\n"
                "</codex_delegation>"
            )),
        }
        for label, options in cases.items():
            with self.subTest(case=label):
                path = self.workspace / f"forged-{label}-{THREAD_ID}.jsonl"
                append_jsonl(
                    path,
                    {"type": "session_meta", "payload": {
                        "id": THREAD_ID, "cwd": str(self.repo_path), "cli_version": "fixture",
                    }},
                )
                baseline = path.stat().st_size
                turn_id = f"forged-turn-{label}"
                event_thread = options.get("thread_id", THREAD_ID)
                event_options = {key: value for key, value in options.items() if key != "thread_id"}
                append_jsonl(
                    path,
                    rollout_event("task_started", turn_id),
                    self._function_output_event(
                        event_thread,
                        turn_id,
                        prompt,
                        **event_options,
                    ),
                    rollout_event("task_complete", turn_id, last_agent_message="收到"),
                )
                detail = {
                    "thread_id": THREAD_ID,
                    "rollout_path": str(path),
                    "baseline_offset": baseline,
                    "turn_id": None,
                    "marker": "[labops:codex-delivery:forged-output]",
                    "app_claim": (
                        THREAD_ID,
                        "unused-for-wire-digest",
                        hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                    ),
                }
                observed = desktop._codex_status(detail, "2026-12-03T00:00:00Z")
                self.assertEqual((observed["phase"], observed["reply"]), ("not_seen", None))


if __name__ == "__main__":
    unittest.main()
