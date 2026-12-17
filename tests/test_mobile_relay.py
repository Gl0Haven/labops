import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from labops.mobile import CredentialStore
from labops.mobile_api import ApiError
from labops.mobile_app_delivery import _grant_stamp
from labops.mobile_relay import Relay


THREAD_A = "thread-a"
THREAD_B = "thread-b"


class ViewOnlyRelayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-view-only-relay-")
        self.addCleanup(self.temp.cleanup)
        self.relay = Relay(Path(self.temp.name) / "mobile-credentials.db.assistant")
        self.target_a = self.relay.register(
            "device-a", {"kind": "codex", "threadId": THREAD_A, "alias": "A"}
        )["targetId"]
        self.relay.grant("device-a", self.target_a)
        self.target_b = self.relay.register(
            "device-b", {"kind": "codex", "threadId": THREAD_B, "alias": "B"}
        )["targetId"]
        self.relay.grant("device-b", self.target_b)

    def test_view_only_is_scoped_and_idempotency_replay_precedes_policy(self):
        listed = self.relay.targets("device-a")["items"][0]
        self.assertEqual(
            {key: listed[key] for key in ("granted", "allowAuto", "viewOnly")},
            {"granted": True, "allowAuto": False, "viewOnly": False},
        )
        queued = self.relay.send(
            "device-a", {"requestId": "view-replay-1", "targetId": self.target_a, "text": "before"}
        )
        self.assertEqual(self.relay.set_view_only("device-a", self.target_a, True),
                         {"targetId": self.target_a, "viewOnly": True})
        self.assertTrue(self.relay.is_view_only("device-a", self.target_a))
        self.assertEqual(
            self.relay.send(
                "device-a", {"requestId": "view-replay-1", "targetId": self.target_a, "text": "before"}
            ),
            queued,
        )
        with self.assertRaisesRegex(ApiError, "idempotency_conflict"):
            self.relay.send(
                "device-a", {"requestId": "view-replay-1", "targetId": self.target_a, "text": "changed"}
            )
        with self.assertRaisesRegex(ApiError, "target_view_only"):
            self.relay.send(
                "device-a", {"requestId": "view-new-0001", "targetId": self.target_a, "text": "after"}
            )
        self.assertTrue(self.relay.targets("device-a")["items"][0]["viewOnly"])
        self.relay.set_view_only("device-a", self.target_a, False)
        self.assertEqual(self.relay.is_view_only("device-a", self.target_a), False)
        self.assertEqual(
            self.relay.send(
                "device-a", {"requestId": "view-new-0001", "targetId": self.target_a, "text": "after"}
            )["state"],
            "pending",
        )

    def test_view_only_requires_granted_codex_and_does_not_bleed_to_other_device(self):
        ungranted = self.relay.register(
            "device-a", {"kind": "codex", "threadId": "thread-ungranted", "alias": "U"}
        )["targetId"]
        with self.assertRaisesRegex(ApiError, "target_not_granted"):
            self.relay.set_view_only("device-a", ungranted, True)
        claude = self.relay.register(
            "device-a", {"kind": "claude", "threadId": "claude-thread", "alias": "Claude"}
        )["targetId"]
        self.relay.grant("device-a", claude)
        with self.assertRaisesRegex(ApiError, "target_not_granted"):
            self.relay.set_view_only("device-a", claude, True)

        self.relay.set_view_only("device-a", self.target_a, True)
        self.assertEqual(
            self.relay.send(
                "device-b", {"requestId": "other-device-1", "targetId": self.target_b, "text": "allowed"}
            )["state"],
            "pending",
        )

    def test_native_and_peer_claims_skip_pending_view_only_history(self):
        request_id = "view-pending-1"
        self.relay.send(
            "device-a", {"requestId": request_id, "targetId": self.target_a, "text": "pending"}
        )
        token = self.relay.grant("device-a", self.target_a)["peerToken"]
        self.relay.set_view_only("device-a", self.target_a, True)
        self.assertEqual(self.relay.native_claim("device-a", self.target_a), {"item": None})
        self.assertEqual(
            self.relay.peer(token, "claim", {"threadId": THREAD_A}, lambda _owner: True),
            {"item": None},
        )

        review_id = "view-review-1"
        self.relay.set_view_only("device-a", self.target_a, False)
        self.assertEqual(
            self.relay.send(
                "device-a", {"requestId": review_id, "targetId": self.target_a, "text": "review"},
                automatic=True,
            )["state"],
            "review",
        )
        self.relay.set_view_only("device-a", self.target_a, True)
        with self.assertRaisesRegex(ApiError, "target_view_only"):
            self.relay.decide("device-a", review_id)
        self.assertEqual(self.relay.native_claim("device-a", self.target_a), {"item": None})
        self.assertEqual(self.relay.decide("device-a", review_id, cancel=True)["state"], "cancelled")

    def test_existing_accepted_receipt_remains_readable(self):
        request_id = "view-accepted-1"
        self.relay.send(
            "device-a", {"requestId": request_id, "targetId": self.target_a, "text": "accepted"}
        )
        claim = self.relay.native_claim("device-a", self.target_a, request_id=request_id)
        self.relay.native_transition(
            "device-a", request_id, claim["claimToken"], "sent",
            receipt={"transport": "codex_app", "state": "ACCEPTED"},
        )
        self.relay.set_view_only("device-a", self.target_a, True)
        self.assertEqual(self.relay.native_claim("device-a", self.target_a), {"item": None})
        observed = self.relay.native_items(
            "device-a", self.target_a, states=("SENT",), request_id=request_id
        )
        self.assertEqual(observed[0]["requestId"], request_id)
        self.assertEqual(self.relay.native_status("device-a", request_id)["state"], "SENT")

    def test_old_read_only_relay_without_view_table_remains_compatible(self):
        workspace = Path(self.temp.name)
        credentials = CredentialStore(workspace / "mobile-credentials.db")
        self.addCleanup(credentials.close)
        pairing = credentials.issue_pairing_code(assistant=True)
        device = credentials.assistant_device(credentials.consume_pairing_code(pairing.code))
        self.assertIsNotNone(device)

        old_root = workspace / "old.mobile-credentials.db.assistant"
        old_root.mkdir()
        target = "old-target"
        secret = "old-secret"
        secret_hash = hashlib.sha256(secret.encode()).hexdigest()
        with closing(sqlite3.connect(old_root / "relay.sqlite3")) as db:
            db.executescript(
                "CREATE TABLE targets(id TEXT PRIMARY KEY, owner TEXT, kind TEXT, thread TEXT, alias TEXT, "
                "secret_hash TEXT, last_seen TEXT);"
                "CREATE TABLE native_deliveries(owner TEXT, request_id TEXT, target TEXT, claim_token TEXT, "
                "state TEXT, receipt TEXT, error TEXT, created TEXT, updated TEXT, PRIMARY KEY(owner,request_id));"
            )
            db.execute("INSERT INTO targets VALUES(?,?,?,?,?,?,NULL)",
                       (target, device, "codex", "old-thread", "Old", secret_hash))
            db.execute("INSERT INTO native_deliveries VALUES(?,?,?,?,?,?,?,?,?)",
                       (device, "old-request", target, "claim", "SENDING", None, None, "t", "t"))
            db.commit()
        stamp = _grant_stamp(
            old_root,
            {"deviceId": device, "targetId": target, "threadId": "old-thread"},
            "old-request",
        )
        self.assertEqual(stamp, hashlib.sha256(secret_hash.encode("ascii")).hexdigest())


if __name__ == "__main__":
    unittest.main()
