import tempfile
import unittest
from pathlib import Path

from labops.mobile_api import ApiError
from labops.mobile_inbox import TrainingInbox


class MobileInboxReminderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-inbox-")
        self.root = Path(self.temp.name)
        self.inbox = TrainingInbox(self.root)

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def snapshot(generated_at, sampled_at, *, free_mib=500.0, total_mib=10000.0,
                 host_status="ok", stale=False):
        return {
            "generatedAt": generated_at,
            "cache": {"stale": stale},
            "host": {
                "status": host_status,
                "collectedAt": sampled_at,
                "disk": {"freeMiB": free_mib, "totalMiB": total_mib},
            },
            "runs": [
                {"runId": "run-phone", "status": "running",
                 "eta": {"experiment": {"etaSeconds": 36000}}},
                {"runId": "run-tablet", "status": "running",
                 "eta": {"experiment": {"etaSeconds": 36000}}},
            ],
            "evidence": [],
        }

    def test_pause_until_is_absolute_and_device_scoped(self):
        self.inbox.subscribe("phone", {"runId": "run-phone"})
        self.inbox.subscribe("tablet", {"runId": "run-tablet"})
        paused = self.inbox.pause_until("phone", "2099-01-01T00:00:00Z")
        self.assertEqual(paused, {"paused": True, "pausedUntil": "2099-01-01T00:00:00Z"})

        self.inbox.evaluate(
            self.snapshot("2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z"),
            lambda device: True,
        )
        self.assertTrue(self.inbox.items("phone")["paused"])
        # Pause suppresses system delivery, not durable inbox recording.
        self.assertEqual({item["kind"] for item in self.inbox.items("phone")["items"]}, {"disk_low"})
        self.assertEqual({item["kind"] for item in self.inbox.items("tablet")["items"]}, {"disk_low"})

        expired = self.inbox.pause_status("phone", at="2100-01-01T00:00:00Z")
        self.assertEqual(expired, {"paused": False, "pausedUntil": None})
        self.inbox.evaluate(
            self.snapshot("2100-01-01T00:01:00Z", "2100-01-01T00:01:00Z"),
            lambda device: True,
        )
        self.assertEqual({item["kind"] for item in self.inbox.items("phone")["items"]}, {"disk_low"})

    def test_disk_notice_requires_real_sample_and_deduplicates_per_device(self):
        self.inbox.subscribe("phone", {"runId": "run-phone"})
        self.inbox.subscribe("phone", {"runId": "run-phone-2"})

        low = self.snapshot("2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z")
        self.inbox.evaluate(low, lambda device: True)
        low["generatedAt"] = "2026-12-01T10:00:10Z"
        self.inbox.evaluate(low, lambda device: True)
        items = self.inbox.items("phone")["items"]
        self.assertEqual([item["kind"] for item in items], ["disk_low"])
        self.assertEqual(items[0]["runId"], "__device__")

        unavailable = self.snapshot(
            "2026-12-01T10:01:00Z", "2026-12-01T10:01:00Z", host_status="unavailable"
        )
        self.inbox.evaluate(unavailable, lambda device: True)
        self.assertEqual(len(self.inbox.items("phone")["items"]), 1)

        recovered = self.snapshot(
            "2026-12-01T10:02:00Z", "2026-12-01T10:02:00Z", free_mib=9000.0
        )
        self.inbox.evaluate(recovered, lambda device: True)
        self.assertEqual(self.inbox.items("phone")["items"], [])

        low_again = self.snapshot("2026-12-01T10:03:00Z", "2026-12-01T10:03:00Z")
        self.inbox.evaluate(low_again, lambda device: True)
        again = self.inbox.items("phone")["items"]
        self.assertEqual([item["kind"] for item in again], ["disk_low"])
        self.assertEqual(again[0]["createdAt"], "2026-12-01T10:03:00Z")

        self.assertEqual(self.inbox.items("unsubscribed")["items"], [])

    def test_pause_validation_and_clear_do_not_send(self):
        with self.assertRaisesRegex(ApiError, "invalid_pause_until"):
            self.inbox.pause_until("phone", "2030-01-01T00:00:00")
        self.inbox.pause_until("phone", "2099-01-01T00:00:00+00:00")
        self.assertTrue(self.inbox.pause_status("phone")["paused"])
        cleared = self.inbox.pause_until("phone", None)
        self.assertEqual(cleared["paused"], False)
        self.assertEqual(self.inbox.items("phone")["pausedUntil"], None)

    def test_authenticated_notification_key_resolves_only_current_unread_event(self):
        self.inbox.sync_deliveries("phone", [{
            "requestId": "handoff-1", "state": "replied", "updatedAt": "2026-12-01T10:00:00Z",
        }])
        item = self.inbox.items("phone")["items"][0]
        import hashlib
        notification_id = hashlib.sha256(
            f"{item['runId']}|{item['kind']}|{item['createdAt']}".encode()
        ).hexdigest()
        self.assertEqual(self.inbox.resolve_notification("phone", notification_id), item)
        self.assertIsNone(self.inbox.resolve_notification("tablet", notification_id))
        self.inbox.mark_read("phone", {"runId": item["runId"], "kind": item["kind"]})
        resolved_read = self.inbox.resolve_notification("phone", notification_id)
        self.assertEqual(resolved_read["runId"], "handoff-1")
        self.assertIsNotNone(resolved_read["readAt"])

    def test_quiet_codex_reply_survives_refresh_without_muting_other_notices(self):
        self.inbox.sync_deliveries("phone", [{
            "requestId": "codex-app-reply", "state": "REPLIED", "updatedAt": "2026-12-01T10:00:00Z",
        }], quiet_replies=["codex-app-reply"])
        # A later generic Relay refresh must not recreate the suppressed item.
        self.inbox.sync_deliveries("phone", [{
            "requestId": "codex-app-reply", "state": "replied", "updatedAt": "2026-12-01T10:00:01Z",
        }])
        self.assertEqual(self.inbox.items("phone")["items"], [])
        self.assertEqual(self.inbox.quiet_replies("phone"), {"codex-app-reply"})

        # The same request shape on another device is still a normal inbox
        # notice, and unrelated training reminders on this device are intact.
        self.inbox.sync_deliveries("tablet", [{
            "requestId": "codex-app-reply", "state": "replied", "updatedAt": "2026-12-01T10:00:00Z",
        }])
        self.inbox.subscribe("phone", {"runId": "run-phone"})
        self.inbox.evaluate(self.snapshot("2026-12-01T10:01:00Z", "2026-12-01T10:01:00Z"), lambda _: True)
        self.assertEqual({item["kind"] for item in self.inbox.items("phone")["items"]}, {"disk_low"})
        self.assertEqual(self.inbox.items("tablet")["items"][0]["kind"], "agent_reply")

    def test_codex_app_route_metadata_quiets_only_completed_reply(self):
        self.inbox.sync_deliveries("phone", [{
            "requestId": "codex-app-review", "state": "review", "transport": "codex_app",
            "updatedAt": "2026-12-01T10:00:00Z",
        }])
        self.assertEqual(self.inbox.items("phone")["items"][0]["kind"], "handoff_review")
        self.assertEqual(self.inbox.quiet_replies("phone"), {"codex-app-review"})
        self.inbox.sync_deliveries("phone", [{
            "requestId": "codex-app-review", "state": "replied", "transport": "codex_app",
            "updatedAt": "2026-12-01T10:00:01Z",
        }])
        self.assertEqual(self.inbox.items("phone")["items"], [])


if __name__ == "__main__":
    unittest.main()
