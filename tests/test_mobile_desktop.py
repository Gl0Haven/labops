import tempfile
import unittest
from pathlib import Path

from labops import codex_delivery
from labops.mobile_desktop import (
    MobileDesktop,
    MobileDesktopError,
    claim_codex_app,
    enqueue_codex_app,
    finish_codex_app,
)
from labops.mobile_relay import Relay
from tests.test_desktop import THREAD_ID, desktop_fixture


class FixtureDesktopConnector:
    """Host-bound connector fixture; no actor or desktop credential is mobile supplied."""

    def __init__(self, target_id):
        self.target_id = target_id
        self.authorizations = []
        self.sends = []
        self.statuses = []

    def authorize(self, device_id, target):
        self.authorizations.append((device_id, dict(target)))
        if device_id != "phone-a" or target["targetId"] != self.target_id:
            return None
        return {
            "deviceId": device_id,
            "targetId": self.target_id,
            "threadId": THREAD_ID,
            "repoId": "fixture-repo",
        }

    def send(self, device_id, target, text, request_id, *, transport):
        self.sends.append((device_id, dict(target), text, request_id, transport))
        return {"requestId": request_id, "state": "SENT", "transport": transport}

    def status(self, device_id, target, request_id):
        self.statuses.append((device_id, dict(target), request_id))
        return {"requestId": request_id, "state": "SENT", "phase": "completed"}


class MobileDesktopTests(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enterContext(desktop_fixture())
        self.relay_root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="labops-mobile-desktop-relay-")))
        self.relay = Relay(self.relay_root)
        registered = self.relay.register(
            "phone-a", {"kind": "codex", "threadId": THREAD_ID, "alias": "fixture Codex"}
        )
        self.target_id = registered["targetId"]
        self.relay.grant("phone-a", self.target_id)

    def bridge(self, *, connector=True):
        return MobileDesktop(
            relay=self.relay,
            desktop_connector=FixtureDesktopConnector(self.target_id) if connector else None,
        )

    def test_targets_are_device_scoped_and_raw_thread_is_not_a_target(self):
        bridge = self.bridge()
        self.addCleanup(bridge.close)
        result = bridge.targets("phone-a")
        self.assertEqual(result["items"][0]["targetId"], self.target_id)
        self.assertEqual(bridge.targets("phone-b")["items"], [])
        with self.assertRaises(MobileDesktopError) as error:
            bridge.send_handoff("phone-a", THREAD_ID, "fixture", "mobile-desk-01", transport="relay")
        self.assertEqual((error.exception.status, error.exception.code), (404, "target_not_found"))

    def test_native_ipc_requires_explicit_host_connector_and_redacts_private_detail(self):
        bridge = self.bridge()
        self.addCleanup(bridge.close)
        result = bridge.send_handoff(
            "phone-a", self.target_id, "fixture native delivery", "mobile-desk-02", transport="ipc"
        )
        self.assertEqual((result["state"], result["transport"], result["source"]), ("SENT", "ipc", "desktop"))
        self.assertNotIn("detail", result)
        status = bridge.status("phone-a", "mobile-desk-02")
        self.assertEqual(status["state"], "SENT")
        self.assertNotIn("phase", status)
        self.assertNotIn("reply", status)
        self.assertNotIn("rollout_path", status)

    def test_native_request_id_is_device_owned_and_idempotent(self):
        bridge = self.bridge()
        self.addCleanup(bridge.close)
        bridge.send_handoff("phone-a", self.target_id, "fixture once", "mobile-desk-10", transport="ipc")
        replay = bridge.send_handoff("phone-a", self.target_id, "fixture once", "mobile-desk-10", transport="ipc")
        self.assertTrue(replay["replayed"])
        with self.assertRaises(MobileDesktopError) as conflict:
            bridge.send_handoff("phone-a", self.target_id, "fixture changed", "mobile-desk-10", transport="ipc")
        self.assertEqual((conflict.exception.status, conflict.exception.code), (409, "idempotency_conflict"))
        with self.assertRaises(MobileDesktopError) as owner:
            bridge.status("phone-b", "mobile-desk-10", target_id=self.target_id)
        self.assertEqual((owner.exception.status, owner.exception.code), (404, "target_not_found"))

    def test_codex_app_route_uses_existing_handoff_state_machine(self):
        bridge = self.bridge(connector=False)
        self.addCleanup(bridge.close)
        result = bridge.send_handoff(
            "phone-a", self.target_id, "fixture app handoff", "mobile-desk-03", transport="codex_app"
        )
        self.assertEqual((result["state"], result["transport"]), ("AWAITING_CONNECTOR", "codex_app"))
        self.assertNotIn("prompt", result)
        self.assertIsNone(codex_delivery.lookup(self.fixture.conn, request_id="mobile-desk-03"))

    def test_trusted_codex_consumer_uses_existing_enqueue_claim_finish_contract(self):
        queued = enqueue_codex_app(
            self.fixture.conn,
            target=THREAD_ID,
            prompt="fixture trusted handoff",
            request_id="mobile-desk-09",
        )
        self.assertEqual(queued["state"], "PENDING")
        claimed = claim_codex_app(self.fixture.conn, request_id="mobile-desk-09", target=THREAD_ID)
        self.assertTrue(claimed["prompt"].endswith("\nfixture trusted handoff"))
        finished = finish_codex_app(
            self.fixture.conn,
            request_id="mobile-desk-09",
            claim_token=claimed["claim_token"],
            outcome="accepted",
        )
        self.assertEqual(finished["state"], "ACCEPTED")

    def test_auto_preserves_existing_missing_pipe_fallback(self):
        bridge = self.bridge(connector=False)
        self.addCleanup(bridge.close)
        result = bridge.send_handoff(
            "phone-a", self.target_id, "fixture auto route", "mobile-desk-08", transport="auto"
        )
        self.assertEqual((result["state"], result["transport"]), ("pending", "relay"))

    def test_ungranted_target_is_rejected_before_native_connector(self):
        ungranted = self.relay.register(
            "phone-a", {"kind": "codex", "threadId": THREAD_ID + "-ungranted", "alias": "ungranted"}
        )["targetId"]
        connector = FixtureDesktopConnector(self.target_id)
        bridge = MobileDesktop(relay=self.relay, desktop_connector=connector)
        self.addCleanup(bridge.close)
        with self.assertRaises(MobileDesktopError) as error:
            bridge.send_handoff("phone-a", ungranted, "fixture blocked", "mobile-desk-04", transport="ipc")
        self.assertEqual((error.exception.status, error.exception.code), (403, "target_not_granted"))
        self.assertEqual(connector.sends, [])

    def test_relay_route_is_idempotent_and_device_isolated(self):
        bridge = MobileDesktop(relay=self.relay)
        self.addCleanup(bridge.close)
        first = bridge.send_handoff(
            "phone-a", self.target_id, "fixture queued delivery", "mobile-desk-05", transport="relay"
        )
        second = bridge.send_handoff(
            "phone-a", self.target_id, "fixture queued delivery", "mobile-desk-05", transport="relay"
        )
        self.assertEqual(first["state"], second["state"])
        self.assertEqual(second["requestId"], "mobile-desk-05")
        with self.assertRaises(MobileDesktopError) as error:
            bridge.send_handoff("phone-b", self.target_id, "fixture", "mobile-desk-06", transport="relay")
        self.assertEqual((error.exception.status, error.exception.code), (404, "target_not_found"))

    def test_sensitive_assignment_is_blocked_before_relay(self):
        bridge = MobileDesktop(relay=self.relay)
        self.addCleanup(bridge.close)
        with self.assertRaises(MobileDesktopError) as error:
            bridge.send_handoff(
                "phone-a", self.target_id, "api_key=fixture-secret", "mobile-desk-07", transport="relay"
            )
        self.assertEqual((error.exception.status, error.exception.code), (403, "sensitive_content_blocked"))
        self.assertEqual(self.relay.deliveries("phone-a")["items"], [])


if __name__ == "__main__":
    unittest.main()

