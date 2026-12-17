import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

from labops import desktop
from labops.errors import ValidationError
from labops.mobile import MobileGateway
from labops.mobile_api import AssistantAPI
from labops.mobile_native import (
    CodexDesktopConnector,
    NativeBusy,
    NativeDelivery,
    NativeDeliveryError,
    build_parser,
    dispatch,
)
from labops.mobile_relay import Relay


THREAD_ID = "aaaaaaaa-0000-4000-8000-000000000001"


class FakeConnector:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [{"state": "SENT", "receipt": {"state": "accepted"}}])
        self.calls = []

    def send(self, binding, item):
        self.calls.append((dict(binding), dict(item)))
        outcome = self.outcomes.pop(0) if self.outcomes else {"state": "SENT"}
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class ReconcileConnector(FakeConnector):
    def __init__(self, outcomes=None, statuses=None):
        super().__init__(outcomes)
        self.statuses = list(statuses or [])
        self.status_calls = []

    def status(self, binding, item):
        self.status_calls.append((dict(binding), dict(item)))
        return self.statuses.pop(0) if self.statuses else {"state": "SENT", "phase": "running"}


class BlockingConnector(FakeConnector):
    def __init__(self, started, release):
        super().__init__([{"state": "SENT"}])
        self.started = started
        self.release = release

    def send(self, binding, item):
        self.calls.append((dict(binding), dict(item)))
        self.started.set()
        self.release.wait(5)
        return {"state": "SENT", "receipt": {"accepted": True}}


class MobileNativeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-native-")
        self.root = Path(self.temp.name)
        self.relay = Relay(self.root)
        self.target = self.relay.register(
            "phone-a", {"kind": "codex", "threadId": THREAD_ID, "alias": "fixture Codex"}
        )["targetId"]
        self.relay.grant("phone-a", self.target)

    def tearDown(self):
        self.temp.cleanup()

    def bind(self, worker, *, kind="codex", connector=None, target=None, thread=None, replace=False):
        return worker.bind(
            "phone-a", target or self.target, "toy", thread or THREAD_ID,
            kind=kind, connector=connector, replace=replace,
        )

    def enqueue(self, request_id="native-001", text="fixture native delivery", target=None):
        return self.relay.send(
            "phone-a", {"requestId": request_id, "targetId": target or self.target, "text": text}
        )

    def test_bind_is_operator_local_and_checks_device_target_thread_grant(self):
        fake = FakeConnector()
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": fake})
        binding = self.bind(worker)
        self.assertEqual(
            binding,
            {"deviceId": "phone-a", "targetId": self.target, "repoId": "toy",
             "threadId": THREAD_ID, "kind": "codex", "connector": "codex_desktop"},
        )
        self.assertNotIn("token", json.dumps(worker.bindings()).lower())
        with self.assertRaises(NativeDeliveryError) as error:
            worker.bind("phone-b", self.target, "toy", THREAD_ID)
        self.assertEqual((error.exception.status, error.exception.code), (404, "target_not_found"))
        with self.assertRaises(NativeDeliveryError) as error:
            worker.bind("phone-a", self.target, "toy", THREAD_ID + "-wrong")
        self.assertEqual((error.exception.status, error.exception.code), (409, "native_binding_target_mismatch"))

    def test_pump_claims_once_and_terminal_state_is_replayed_without_send(self):
        fake = FakeConnector()
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": fake})
        self.bind(worker)
        self.enqueue()
        first = worker.pump()
        self.assertEqual((first[0]["state"], first[0]["source"], first[0]["actor"]),
                         ("SENT", "mobile", "secretary"))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(worker.pump(), [])
        status = worker.status("phone-a", "native-001")
        self.assertEqual(status["state"], "SENT")

    def test_peer_cannot_claim_native_reserved_item(self):
        self.enqueue("native-peer-01")
        token = self.relay.grant("phone-a", self.target)["peerToken"]
        claimed = self.relay.native_claim("phone-a", self.target)
        self.assertFalse(claimed["replayed"])
        peer = self.relay.peer(token, "claim", {"threadId": THREAD_ID}, lambda _owner: True)
        self.assertIsNone(peer["item"])
        self.assertEqual(self.relay.native_status("phone-a", "native-peer-01")["state"], "CLAIMED")

    def test_busy_can_be_retried_by_same_worker_but_never_by_another_worker(self):
        fake = FakeConnector([NativeBusy(), {"state": "SENT"}])
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": fake})
        self.bind(worker)
        self.enqueue("native-busy-1")
        self.assertEqual(worker.pump()[0]["state"], "BUSY")
        other = NativeDelivery(self.root, relay=self.relay, connectors={"codex": FakeConnector()})
        self.bind(other, replace=True)
        self.assertEqual(other.pump()[0]["state"], "BUSY")
        self.assertEqual(len(other._connectors["codex"].calls), 0)
        self.assertEqual(worker.pump()[0]["state"], "SENT")
        self.assertEqual(len(fake.calls), 2)

    def test_receipt_and_errors_are_redacted_to_bounded_metadata(self):
        fake = FakeConnector([{"state": "FAILED", "error": "api_key=fixture-secret", "receipt": {
            "turnId": "turn-1", "secret": "fixture-secret"
        }}])
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": fake})
        self.bind(worker)
        self.enqueue("native-redact-1")
        result = worker.pump()[0]
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(result["error"], "native_connector_error")
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("fixture-secret", encoded)

    def test_exact_status_beyond_first_eight_and_next_target_progress(self):
        sender = FakeConnector()
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": sender})
        self.bind(worker)
        for i in range(10):
            self.enqueue(f"native-backlog-{i:02d}")
            self.assertEqual(worker.pump(limit=1)[0]["state"], "SENT")

        reader = ReconcileConnector(statuses=[{"state": "SENT", "phase": "completed", "reply": "ninth reply"}])
        resumed = NativeDelivery(self.root, relay=self.relay, connectors={"codex": reader})
        exact = "native-backlog-09"
        status = resumed.status("phone-a", exact)
        self.assertEqual((status["requestId"], status["reply"]), (exact, "ninth reply"))
        self.assertEqual([item["requestId"] for _, item in reader.status_calls], [exact])
        with self.assertRaises(NativeDeliveryError):
            resumed.status("phone-b", exact)
        self.assertEqual(reader.calls, [])

        other = self.relay.register("phone-a", {"kind": "codex", "threadId": "thread-two", "alias": "second"})["targetId"]
        self.relay.grant("phone-a", other)
        self.bind(resumed, target=other, thread="thread-two")
        self.enqueue("native-next-target", target=other)
        for _ in range(2):
            self.assertLessEqual(len(resumed.pump(limit=1)), 1)
        self.assertEqual([item["requestId"] for _, item in reader.calls], ["native-next-target"])

    def test_sent_is_reconciled_to_read_only_reply_after_restart(self):
        first = ReconcileConnector()
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": first})
        self.bind(worker)
        self.enqueue("native-reconcile-1")
        self.assertEqual(worker.pump()[0]["state"], "SENT")

        second = ReconcileConnector(statuses=[
            {"state": "SENT", "phase": "running"},
            {"state": "SENT", "phase": "completed", "reply": "fixture completion"},
        ])
        restarted = NativeDelivery(self.root, relay=self.relay, connectors={"codex": second})
        self.bind(restarted, replace=True)
        self.assertEqual(restarted.pump()[0]["state"], "SENT")
        completed = restarted.pump()[0]
        self.assertEqual((completed["state"], completed["reply"]), ("REPLIED", "fixture completion"))
        delivery = self.relay.deliveries("phone-a")["items"][0]
        self.assertEqual((delivery["state"], delivery["reply"]), ("REPLIED", "fixture completion"))
        self.assertEqual(len(second.calls), 0)

    def test_concurrent_workers_do_not_turn_live_sending_into_unknown_or_send_twice(self):
        started = threading.Event()
        release = threading.Event()
        first_connector = BlockingConnector(started, release)
        second_connector = FakeConnector()
        first = NativeDelivery(self.root, relay=self.relay, connectors={"codex": first_connector})
        second = NativeDelivery(self.root, relay=self.relay, connectors={"codex": second_connector})
        self.bind(first)
        self.bind(second, replace=True)
        self.enqueue("native-concurrent-1")
        first_result = []
        thread = threading.Thread(target=lambda: first_result.extend(first.pump()), daemon=True)
        thread.start()
        self.assertTrue(started.wait(2))
        second_result = second.pump()
        self.assertEqual(second_result[0]["state"], "SENDING")
        self.assertEqual(len(second_connector.calls), 0)
        release.set()
        thread.join(3)
        self.assertEqual(first_result[0]["state"], "SENT")
        self.assertEqual(len(first_connector.calls), 1)

    def test_gateway_mount_starts_one_native_worker_and_returns_relay_state(self):
        fake = FakeConnector()
        instances = []
        temp = tempfile.TemporaryDirectory(prefix="labops-mobile-native-gateway-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        business = root / "business.sqlite3"
        credentials = root / "devices.sqlite3"
        sqlite3.connect(business).close()
        gateway = MobileGateway(business, credentials)
        self.addCleanup(gateway.close)
        api = AssistantAPI(
            gateway,
            native_factory=lambda worker_root, relay, business_path, connectors: (
                instances.append(NativeDelivery(worker_root, relay=relay, connectors={"codex": fake}))
                or instances[-1]
            ),
        )
        self.addCleanup(api.close)
        target = api.relay.register(
            "phone-gateway", {"kind": "codex", "threadId": THREAD_ID, "alias": "gateway fixture"}
        )["targetId"]
        api.relay.grant("phone-gateway", target)
        api.native.bind("phone-gateway", target, "toy", THREAD_ID)
        api.handle("phone-gateway", "GET", "/mobile/v2/deliveries", {})
        api.handle("phone-gateway", "POST", "/mobile/v2/deliveries/send", {
            "requestId": "native-gateway-1", "targetId": target, "text": "fixture gateway",
        })
        deadline = time.time() + 3
        while not fake.calls and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(instances), 1)
        self.assertEqual(len(fake.calls), 1)
        delivery = api.relay.deliveries("phone-gateway")["items"][0]
        self.assertEqual((delivery["state"], delivery["source"], delivery["actor"]),
                         ("SENT", "mobile", "secretary"))

    def test_unknown_is_durable_and_not_retried_after_worker_restart(self):
        fake = FakeConnector([RuntimeError("connection lost")])
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": fake})
        self.bind(worker)
        self.enqueue("native-unknown-1")
        self.assertEqual(worker.pump()[0]["state"], "UNKNOWN")
        restarted = NativeDelivery(self.root, relay=self.relay, connectors={"codex": FakeConnector()})
        self.bind(restarted, replace=True)
        self.assertEqual(restarted.pump(), [])
        self.assertEqual(restarted.status("phone-a", "native-unknown-1")["retrySafe"], False)

    def test_unknown_reconciles_read_only_to_same_request_without_resend(self):
        first = FakeConnector([RuntimeError("connection lost")])
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": first})
        self.bind(worker)
        self.enqueue("native-uncertain-1")
        self.assertEqual(worker.pump()[0]["state"], "UNKNOWN")

        second = ReconcileConnector(statuses=[
            {"state": "UNKNOWN", "phase": "completed", "reply": "fixture completion"},
        ])
        restarted = NativeDelivery(self.root, relay=self.relay, connectors={"codex": second})
        self.bind(restarted, replace=True)
        result = restarted.pump()
        self.assertEqual((result[0]["requestId"], result[0]["state"], result[0]["reply"]),
                         ("native-uncertain-1", "REPLIED", "fixture completion"))
        self.assertEqual(len(second.calls), 0)
        self.assertEqual(second.status_calls[0][1]["requestId"], "native-uncertain-1")
        self.assertEqual(self.relay.native_status("phone-a", "native-uncertain-1")["state"], "REPLIED")
        self.assertEqual(self.relay.native_status("phone-b", "native-uncertain-1"), None)
        self.assertEqual(self.relay.native_items("phone-b", self.target, states=("UNKNOWN", "REPLIED")), [])

    def test_replayed_sending_stays_temporary_and_is_not_upgraded(self):
        fake = FakeConnector([{"state": "SENDING", "replayed": True}])
        worker = NativeDelivery(self.root, relay=self.relay, connectors={"codex": fake})
        self.bind(worker)
        self.enqueue("native-sending-1")
        result = worker.pump()
        self.assertEqual(result[0]["state"], "SENDING")
        self.assertEqual(self.relay.native_status("phone-a", "native-sending-1")["state"], "SENDING")

        second = ReconcileConnector(statuses=[{"state": "SENDING", "phase": "running"}])
        restarted = NativeDelivery(self.root, relay=self.relay, connectors={"codex": second})
        self.bind(restarted, replace=True)
        result = restarted.pump()
        self.assertEqual(result[0]["state"], "SENDING")
        self.assertEqual(len(second.calls), 0)
        self.assertEqual(second.status_calls[0][1]["requestId"], "native-sending-1")

    def test_claimed_or_sending_is_marked_unknown_after_worker_restart(self):
        self.enqueue("native-restart-1")
        claimed = self.relay.native_claim("phone-a", self.target)
        self.assertFalse(claimed["replayed"])
        with self.relay._write() as db:
            db.execute("UPDATE native_deliveries SET updated=? WHERE owner=? AND request_id=?",
                       ("2000-01-01T00:00:00Z", "phone-a", "native-restart-1"))
        restarted = NativeDelivery(self.root, relay=self.relay, connectors={"codex": FakeConnector()})
        self.bind(restarted, replace=True)
        result = restarted.pump()
        self.assertEqual(result[0]["state"], "UNKNOWN")
        self.assertFalse(result[0]["retrySafe"])
        self.assertEqual(self.relay.native_status("phone-a", "native-restart-1")["error"],
                         "native_worker_restarted")

    def test_builtin_codex_connector_maps_concrete_busy_code(self):
        business = self.root / "business.db"
        sqlite3.connect(business).close()
        connector = CodexDesktopConnector(business)
        with patch.object(
            desktop, "desktop_send", side_effect=ValidationError("codex_thread_busy", detail={"state": "busy"})
        ):
            with self.assertRaises(NativeBusy) as error:
                connector.send(
                    {"kind": "codex", "threadId": THREAD_ID, "repoId": "toy"},
                    {"requestId": "native-busy", "text": "fixture"},
                )
        self.assertEqual(error.exception.code, "codex_thread_busy")

    def test_claude_without_authorized_connector_waits_and_does_not_claim(self):
        target = self.relay.register(
            "phone-a", {"kind": "claude", "threadId": "claude-session", "alias": "fixture Claude"}
        )["targetId"]
        self.relay.grant("phone-a", target)
        worker = NativeDelivery(self.root, relay=self.relay, connectors={})
        self.bind(worker, kind="claude", target=target, thread="claude-session")
        self.relay.send("phone-a", {"requestId": "native-claude", "targetId": target, "text": "fixture"})
        result = worker.pump()
        self.assertEqual(result[0]["state"], "WAITING_LINKED_PEER")
        self.assertEqual(self.relay.deliveries("phone-a")["items"][0]["state"], "pending")

    def test_builtin_codex_connector_keeps_secretary_identity_and_existing_desktop_path(self):
        business = self.root / "business.db"
        sqlite3.connect(business).close()
        connector = CodexDesktopConnector(business)
        captured = {}

        def fake_send(conn, **kwargs):
            captured.update(kwargs)
            return {"state": "SENT", "detail": {"rollout_path": "private"}}

        with patch.object(desktop, "desktop_send", side_effect=fake_send):
            result = connector.send(
                {"kind": "codex", "threadId": THREAD_ID, "repoId": "toy"},
                {"requestId": "native-codex", "text": "fixture"},
            )
        self.assertEqual(result["state"], "SENT")
        self.assertEqual(
            {key: captured[key] for key in ("actor", "origin", "transport", "repo_id", "target")},
            {"actor": "secretary", "origin": "mobile", "transport": "ipc", "repo_id": "toy", "target": THREAD_ID},
        )

    def test_builtin_codex_connector_preserves_replayed_uncertain_states(self):
        business = self.root / "business.db"
        sqlite3.connect(business).close()
        connector = CodexDesktopConnector(business)
        binding = {"kind": "codex", "threadId": THREAD_ID, "repoId": "toy"}
        item = {"requestId": "native-replay-state", "text": "fixture"}
        for state in ("UNKNOWN", "FAILED", "SENDING"):
            with self.subTest(state=state), patch.object(
                desktop, "desktop_send", return_value={
                    "state": state, "replayed": True, "error": "fixture_error",
                },
            ):
                result = connector.send(binding, item)
            self.assertEqual(result["state"], state)
            self.assertFalse(result["receipt"]["accepted"])
            self.assertEqual(result["receipt"]["state"], state)
            self.assertTrue(result["receipt"]["replayed"])
            self.assertEqual(result["error"], "fixture_error")

    def test_builtin_codex_status_is_read_only_and_redacted(self):
        business = self.root / "business.db"
        sqlite3.connect(business).close()
        connector = CodexDesktopConnector(business)
        observed = {"state": "SENT", "detail": {"rollout_path": "private"}}
        with patch.object(desktop, "desktop_status", return_value=observed) as status, \
                patch.object(desktop, "secretary_view", return_value={
                    "state": "SENT", "phase": "completed", "reply": "fixture completion"
                }) as view:
            result = connector.status(
                {"kind": "codex", "threadId": THREAD_ID, "repoId": "toy"},
                {"requestId": "native-status", "text": "fixture"},
            )
        status.assert_called_once_with(ANY, request_id="native-status", include_codex_app=False)
        view.assert_called_once_with(ANY, observed)
        self.assertEqual(result, {"state": "SENT", "phase": "completed", "reply": "fixture completion"})

    def test_cli_bind_and_list_are_host_local(self):
        args = build_parser().parse_args([
            "--root", str(self.root), "bind", "--device-id", "phone-a",
            "--target-id", self.target, "--repo-id", "toy", "--thread-id", THREAD_ID,
        ])
        result = dispatch(args)
        self.assertEqual(result["binding"]["targetId"], self.target)
        listed = dispatch(build_parser().parse_args(["--root", str(self.root), "list"]))
        self.assertEqual(listed["bindings"][0]["deviceId"], "phone-a")


if __name__ == "__main__":
    unittest.main()
