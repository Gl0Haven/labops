import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from labops.mobile import CredentialStore
from labops.mobile_app_queue import (
    derive_relay_request_id,
    dispatch,
    find_send_handoff_provenance,
    poll_queue,
    wait_for_queue,
)
from labops.mobile_chat import ChatStore
from labops.mobile_chat_http import _device_key
from labops.mobile_native import AppBindingStore
from labops.mobile_native import NativeDeliveryError
from labops.mobile_relay import Relay


THREAD_ID = "aaaaaaaa-0000-4000-8000-000000000001"


class MobileAppQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-app-queue-")
        self.addCleanup(self.temp.cleanup)
        workspace = Path(self.temp.name)
        self.root = workspace / "mobile-credentials.db.assistant"
        self.credentials_path = workspace / "mobile-credentials.db"
        self.chat_root = workspace / "chat-root"
        self.business = workspace / "labops.db"

        self.credentials = CredentialStore(self.credentials_path)
        self.addCleanup(self.credentials.close)
        pairing = self.credentials.issue_pairing_code(assistant=True)
        token = self.credentials.consume_pairing_code(pairing.code)
        self.device = self.credentials.assistant_device(token)
        self.assertIsNotNone(self.device)

        self.relay = Relay(self.root)
        self.target = self.relay.register(
            self.device, {"kind": "codex", "threadId": THREAD_ID, "alias": "fixture"}
        )["targetId"]
        self.relay.grant(self.device, self.target)
        AppBindingStore(self.root, create=True).bind({
            "deviceId": self.device,
            "targetId": self.target,
            "repoId": "fixture-repo",
            "threadId": THREAD_ID,
            "kind": "codex",
            "connector": "codex_app",
        })
        self.chat_db = self.chat_root / "devices" / _device_key(self.device) / "mobile-chat.db"

    def add_chat_handoff(self, chat_request_id, tool_call_id, *, materialize=False):
        store = ChatStore(self.chat_db)
        try:
            try:
                store.create_conversation("fixture-conversation", model="deepseek-flash")
            except Exception as exc:
                if getattr(exc, "code", None) != "conversation_exists":
                    raise
            store.begin_request(
                "fixture-conversation",
                request_id=chat_request_id,
                content="请转交给 Codex",
                provider="deepseek",
                model="deepseek-flash",
            )
            request_id = derive_relay_request_id(chat_request_id, tool_call_id)
            if materialize:
                store.record_handoff(
                    device_id=self.device,
                    conversation_id="fixture-conversation",
                    parent_request_id=chat_request_id,
                    tool_call_id=tool_call_id,
                    delivery_request_id=request_id,
                    target_id=self.target,
                )
                store.materialize_handoff_reply(
                    device_id=self.device,
                    delivery_request_id=request_id,
                    target_id=self.target,
                    reply="fixture reply",
                )
            store.append_event(
                chat_request_id,
                "tool_call",
                {
                    "toolCallId": tool_call_id,
                    "name": "send_handoff",
                    "state": "completed",
                    "resultDigest": "fixture-digest",
                },
            )
        finally:
            store.close()
        return request_id

    def enqueue(self, chat_request_id, tool_call_id, *, text="private body", automatic=False,
                materialize=False):
        request_id = self.add_chat_handoff(
            chat_request_id, tool_call_id, materialize=materialize,
        )
        result = self.relay.send(
            self.device,
            {"requestId": request_id, "targetId": self.target, "text": text},
            automatic=automatic,
        )
        return request_id, result

    def poll(self, *, since=None):
        return poll_queue(
            self.root,
            self.business,
            device_id=self.device,
            target_id=self.target,
            chat_root=self.chat_root,
            credentials_db=self.credentials_path,
            since=since,
        )

    def test_ready_requires_same_device_event_and_returns_flat_metadata(self):
        request_id, result = self.enqueue("chat-ready", "call-ready")
        self.assertEqual(result["state"], "pending")
        self.relay.send(self.device, {
            "requestId": "ds_host-created-request",
            "targetId": self.target,
            "text": "host body",
        })
        result = self.poll()
        self.assertEqual(result, {
            "state": "ready",
            "requestId": request_id,
            "threadId": THREAD_ID,
            "nextAction": "codex_delivery_claim",
        })
        self.assertNotIn("private body", json.dumps(result))
        self.assertNotIn("claimToken", json.dumps(result))

    def test_training_event_and_unrelated_prefix_are_ignored(self):
        self.relay.send(self.device, {
            "requestId": "ds_training-request",
            "targetId": self.target,
            "text": "training body",
        })
        store = ChatStore(self.chat_db)
        try:
            store.create_conversation("training-conversation", model="deepseek-flash")
            store.begin_request(
                "training-conversation", request_id="chat-training", content="训练",
                provider="deepseek", model="deepseek-flash",
            )
            store.append_event("chat-training", "tool_call", {
                "toolCallId": "call-training", "name": "request_training", "state": "completed",
            })
        finally:
            store.close()
        self.assertEqual(self.poll(), {"state": "idle", "nextAction": "idle"})

    def test_staged_or_review_work_is_not_claimed_by_poll(self):
        request_id, result = self.enqueue("chat-staged", "call-staged")
        self.assertEqual(result["state"], "pending")
        self.relay.native_claim(self.device, self.target)
        self.assertEqual(self.poll()["state"], "idle")

        request_id, result = self.enqueue(
            "chat-review", "call-review", automatic=True,
        )
        self.assertEqual(result["state"], "review")
        self.assertEqual(self.poll()["state"], "idle")

    def test_unknown_does_not_block_newer_ready_request(self):
        old_id, _ = self.enqueue("chat-old", "call-old", text="old")
        claim = self.relay.native_claim(self.device, self.target)
        self.relay.native_transition(
            self.device, old_id, claim["claimToken"], "unknown", error="connection_lost",
        )
        new_id, _ = self.enqueue("chat-new", "call-new", text="new")
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("ready", new_id))

    def test_newer_reconcile_does_not_block_older_ready_request(self):
        old_id, _ = self.enqueue("chat-old-ready", "call-old-ready", text="old")
        new_id, _ = self.enqueue("chat-new-sent", "call-new-sent", text="new")
        claim = self.relay.native_claim(self.device, self.target, request_id=new_id)
        self.assertEqual(claim["item"]["requestId"], new_id)
        self.relay.native_transition(
            self.device, new_id, claim["claimToken"], "sent",
            receipt={"transport": "codex_app", "state": "ACCEPTED"},
        )
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("ready", old_id))

    def test_newer_unknown_does_not_block_older_receipt_reconciliation(self):
        older_id, _ = self.enqueue("chat-older-sent", "call-older-sent", text="old")
        older_claim = self.relay.native_claim(
            self.device, self.target, request_id=older_id,
        )
        self.relay.native_transition(
            self.device, older_id, older_claim["claimToken"], "sent",
            receipt={"transport": "codex_app", "state": "ACCEPTED"},
        )
        newer_id, _ = self.enqueue("chat-newer-unknown", "call-newer-unknown", text="new")
        newer_claim = self.relay.native_claim(
            self.device, self.target, request_id=newer_id,
        )
        self.relay.native_transition(
            self.device, newer_id, newer_claim["claimToken"], "unknown",
            error="connection_lost",
        )
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("reconcile", older_id))
        self.assertEqual(result["nextAction"], "reconcile_codex_app_receipt")

    def test_oldest_ready_request_wins_when_multiple_are_pending(self):
        old_id, _ = self.enqueue("chat-oldest", "call-oldest", text="old")
        new_id, _ = self.enqueue("chat-newest", "call-newest", text="new")
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("ready", old_id))

    def test_legacy_event_is_not_lost_when_another_row_has_provenance_mapping(self):
        mapped_id, _ = self.enqueue(
            "chat-mapped", "call-mapped", materialize=True,
        )
        self.relay.decide(self.device, mapped_id, cancel=True)
        legacy_id, _ = self.enqueue("chat-legacy", "call-legacy", text="legacy")
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("ready", legacy_id))
        audit = find_send_handoff_provenance(self.chat_root, self.device, legacy_id)
        self.assertEqual(audit["chatRequestId"], "chat-legacy")
        self.assertEqual(audit["toolCallId"], "call-legacy")

    def test_source_verified_staged_codex_pending_remains_ready(self):
        request_id, _ = self.enqueue("chat-staged-codex", "call-staged-codex")
        detail = json.dumps({
            "source": "mobile", "deviceId": self.device, "targetId": self.target,
        })
        conn = sqlite3.connect(self.business)
        try:
            conn.executescript(
                "CREATE TABLE codex_deliveries(request_id TEXT PRIMARY KEY, state TEXT);"
                "CREATE TABLE events(entity_type TEXT, entity_id TEXT, actor TEXT, "
                "to_state TEXT, detail_json TEXT);"
            )
            conn.execute(
                "INSERT INTO codex_deliveries(request_id,state) VALUES(?,?)",
                (request_id, "PENDING"),
            )
            conn.execute(
                "INSERT INTO events(entity_type,entity_id,actor,to_state,detail_json) "
                "VALUES(?,?,?,?,?)",
                ("codex_delivery_source", request_id, "mobile", "MOBILE", detail),
            )
            conn.commit()
        finally:
            conn.close()
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("ready", request_id))

        native_claim = self.relay.native_claim(
            self.device, self.target, request_id=request_id,
        )
        self.assertEqual(self.relay.native_status(self.device, request_id)["state"], "CLAIMED")
        claimed_stage = self.poll()
        self.assertEqual((claimed_stage["state"], claimed_stage["requestId"]), ("ready", request_id))
        self.relay.native_transition(
            self.device, request_id, native_claim["claimToken"], "sending",
        )
        self.assertEqual(self.relay.native_status(self.device, request_id)["state"], "SENDING")
        staged = self.poll()
        self.assertEqual((staged["state"], staged["requestId"]), ("ready", request_id))

        conn = sqlite3.connect(self.business)
        try:
            conn.execute("UPDATE codex_deliveries SET state='FAILED' WHERE request_id=?", (request_id,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.poll(), {"state": "idle", "nextAction": "idle"})

        conn = sqlite3.connect(self.business)
        try:
            conn.execute("UPDATE codex_deliveries SET state='CANCELLED' WHERE request_id=?", (request_id,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.poll(), {"state": "idle", "nextAction": "idle"})

    def test_sent_and_unpublished_replied_are_reconcile_actions(self):
        sent_id, _ = self.enqueue("chat-sent", "call-sent")
        claim = self.relay.native_claim(self.device, self.target)
        self.relay.native_transition(
            self.device, sent_id, claim["claimToken"], "sent",
            receipt={"transport": "codex_app", "state": "ACCEPTED"},
        )
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("reconcile", sent_id))
        self.assertEqual(result["nextAction"], "reconcile_codex_app_receipt")

        replied_id, _ = self.enqueue("chat-replied", "call-replied")
        claim = self.relay.native_claim(self.device, self.target)
        self.relay.native_transition(
            self.device, replied_id, claim["claimToken"], "replied",
            receipt={"transport": "codex_app", "state": "REPLIED"},
        )
        result = self.poll()
        self.assertEqual((result["state"], result["requestId"]), ("reconcile", replied_id))
        self.assertEqual(result["nextAction"], "record_phone_receipt")

    def test_materialized_reply_and_revoke_are_idle(self):
        request_id, _ = self.enqueue(
            "chat-published", "call-published", materialize=True,
        )
        claim = self.relay.native_claim(self.device, self.target)
        self.relay.native_transition(
            self.device, request_id, claim["claimToken"], "replied",
            receipt={"transport": "codex_app", "state": "REPLIED"},
        )
        self.assertEqual(self.poll(), {"state": "idle", "nextAction": "idle"})

        self.relay.grant(self.device, self.target, revoke=True)
        self.assertEqual(self.poll(), {"state": "idle", "nextAction": "idle"})

    def test_since_uses_relay_or_chat_event_time_and_cli_shape(self):
        request_id, _ = self.enqueue("chat-since", "call-since")
        self.assertEqual(self.poll(since="2000-01-01T00:00:00Z")["requestId"], request_id)
        self.assertEqual(self.poll(since="2999-01-01T00:00:00Z"),
                         {"state": "idle", "nextAction": "idle"})
        args = type("Args", (), {
            "root": str(self.root), "business_db": str(self.business),
            "chat_root": str(self.chat_root), "credentials_db": str(self.credentials_path),
            "command": "poll", "device_id": self.device, "target_id": self.target,
            "since": "2000-01-01T00:00:00Z",
        })()
        self.assertEqual(dispatch(args)["requestId"], request_id)

    def test_wait_returns_ready_immediately(self):
        request_id, _ = self.enqueue("chat-wait-ready", "call-wait-ready")
        started = time.monotonic()
        result = wait_for_queue(
            self.root,
            self.business,
            device_id=self.device,
            target_id=self.target,
            chat_root=self.chat_root,
            credentials_db=self.credentials_path,
            wait_seconds=1,
        )
        self.assertLess(time.monotonic() - started, 0.75)
        self.assertEqual((result["state"], result["requestId"]), ("ready", request_id))

    def test_wait_timeout_does_not_rescan_queue_without_commit(self):
        with patch("labops.mobile_app_queue.poll_queue", wraps=poll_queue) as checked:
            result = wait_for_queue(
                self.root,
                self.business,
                device_id=self.device,
                target_id=self.target,
                chat_root=self.chat_root,
                credentials_db=self.credentials_path,
                wait_seconds=0.35,
            )
        self.assertEqual(result, {"state": "idle", "nextAction": "idle"})
        self.assertEqual(checked.call_count, 1)

    def test_wait_wakes_on_concurrent_relay_commit(self):
        result = {}

        def run_wait():
            result["value"] = wait_for_queue(
                self.root,
                self.business,
                device_id=self.device,
                target_id=self.target,
                chat_root=self.chat_root,
                credentials_db=self.credentials_path,
                wait_seconds=2,
            )

        worker = threading.Thread(target=run_wait)
        worker.start()
        time.sleep(0.15)
        request_id, _ = self.enqueue("chat-wait-concurrent", "call-wait-concurrent")
        worker.join(1.5)
        self.assertFalse(worker.is_alive())
        self.assertEqual((result["value"]["state"], result["value"]["requestId"]),
                         ("ready", request_id))

    def test_wait_can_be_cancelled(self):
        stop = threading.Event()
        result = {}

        def run_wait():
            result["value"] = wait_for_queue(
                self.root,
                self.business,
                device_id=self.device,
                target_id=self.target,
                chat_root=self.chat_root,
                credentials_db=self.credentials_path,
                wait_seconds=2,
                stop_event=stop,
            )

        worker = threading.Thread(target=run_wait)
        worker.start()
        time.sleep(0.05)
        stop.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result["value"], {"state": "idle", "nextAction": "idle"})

    def test_wait_seconds_is_bounded(self):
        with self.assertRaisesRegex(NativeDeliveryError, "invalid_wait_seconds"):
            wait_for_queue(
                self.root,
                self.business,
                device_id=self.device,
                target_id=self.target,
                chat_root=self.chat_root,
                credentials_db=self.credentials_path,
                wait_seconds=301,
            )


if __name__ == "__main__":
    unittest.main()
