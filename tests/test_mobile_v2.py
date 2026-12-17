import hashlib
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from labops import mobile
from labops.mobile_push import PushNotifications


class _DeepLinkProtector:
    def protect(self, data, *, entropy=b""):
        return b"protected:" + bytes(reversed(data)) + entropy[:4]

    def unprotect(self, data, *, entropy=b""):
        return bytes(reversed(data[len(b"protected:"):-4]))


class _DeepLinkTransport:
    def __init__(self):
        self.calls = []

    def send(self, *, token, title, body):
        self.calls.append({"token": token, "title": title, "body": body})
        return {"accepted": True, "code": "80000000"}

    def send_deep_link(self, *, token, title, body, deep_link):
        self.calls.append({"token": token, "title": title, "body": body, "link": deep_link})
        return {"accepted": True, "code": "80000000", "requestId": "offline-push-1"}

    def close(self):
        return None


class MobileAssistantHTTPTests(unittest.TestCase):
    def setUp(self):
        # Push configuration is read from the environment on first use; keep the
        # developer's real Huawei push settings out of these hermetic tests.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in [name for name in os.environ if name.startswith("LABOPS_HUAWEI_PUSH")]:
            del os.environ[key]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        business = root / "business.sqlite3"
        sqlite3.connect(business).close()
        self.server = mobile.create_server(business, root / "devices.sqlite3", port=0)
        self.store = self.server.gateway.credentials
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()
        self.server.gateway.close()

    def call(self, method, path, token=None, body=None, *, extra_headers=None):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if extra_headers:
            headers.update(extra_headers)
        try:
            client.request(method, "/mobile/" + path, json.dumps(body) if body is not None else None, headers)
            result = client.getresponse()
            return result.status, json.loads(result.read())
        finally:
            client.close()

    def pair(self, assistant):
        code = self.store.issue_pairing_code(assistant=assistant).code
        status, result = self.call("POST", "v1/pair", body={"code": code})
        self.assertEqual(status, 200)
        return result["token"]

    def test_read_only_device_never_inherits_v2_write_privilege(self):
        observer = self.pair(False)
        self.assertEqual(self.call("GET", "v2/capabilities", observer), (200, {"assistant": False}))
        self.assertEqual(self.call("POST", "v2/chat/key", observer, {"key": "fixture"})[0], 403)
        self.assertEqual(self.call("GET", "v2/monitor")[0], 401)
        owner = self.pair(True)
        self.assertEqual(self.call("GET", "v2/capabilities", owner), (200, {"assistant": True}))
        self.store.revoke_token(owner)
        self.assertEqual(self.call("GET", "v2/capabilities", owner)[0], 401)

    def test_scoped_handoff_round_trip_and_revocation(self):
        owner, other = self.pair(True), self.pair(True)
        _, identity = self.call("POST", "v2/targets/register", owner,
                                {"kind": "gemini", "threadId": "abc", "alias": "Reviewer"})
        tid = identity["targetId"]
        self.assertEqual(self.call("POST", "v2/targets/grant", other, identity)[0], 404)
        _, grant = self.call("POST", "v2/targets/grant", owner, identity)
        listed = self.call("GET","v2/targets",owner)[1]["items"][0]
        self.assertIs(listed["granted"],True)
        self.assertIs(listed["allowAuto"],False)
        peer = grant["peerToken"]
        msg = {"targetId": tid, "requestId": "message-0001", "text": "Review the test plan"}
        self.assertEqual(self.call("POST", "v2/deliveries/send", owner, msg)[1]["state"], "pending")
        self.assertEqual(self.call("POST", "v2/deliveries/send", owner, {**msg, "text": "changed"})[0], 409)
        self.assertEqual(self.call("POST", "v2/peer/claim", peer, {"threadId": "wrong"})[0], 403)
        for replayed in (False, True):
            _, claim = self.call("POST", "v2/peer/claim", peer, {"threadId": "abc"})
            self.assertEqual(claim["item"]["replayed"], replayed)
            self.assertEqual(claim["item"]["text"], msg["text"])
        reply = {"requestId": msg["requestId"], "threadId": "abc", "text": "Reviewed"}
        for _ in range(2):
            self.assertEqual(self.call("POST", "v2/peer/reply", peer, reply)[1]["state"], "replied")
        self.assertEqual(self.call("GET", "v2/deliveries", other)[1]["items"], [])
        self.assertEqual(self.call("GET", "v2/deliveries", owner)[1]["items"][0]["reply"], "Reviewed")
        exact = "v2/deliveries?requestId=" + msg["requestId"]
        self.assertEqual(self.call("GET", exact, other), (200, {"items": []}))
        self.assertEqual(self.call("GET", exact, owner)[1]["items"][0]["reply"], "Reviewed")
        self.assertEqual(self.call("GET", "v2/deliveries?requestId=unknown-id", owner), (200, {"items": []}))
        self.assertEqual(self.call("GET", "v2/deliveries?requestId=", owner)[0], 400)
        self.store.revoke_token(owner)
        self.assertEqual(self.call("POST", "v2/peer/claim", peer, {"threadId": "abc"})[0], 401)

    def test_host_config_and_reminders_are_available_over_the_phone_entrypoint(self):
        owner = self.pair(True)
        self.assertEqual(self.call("GET","v2/experiments/templates",owner),
                         (200,{"configured":False,"templates":[]}))
        self.assertEqual(self.call("POST","v2/jobs/request",owner,{"requestId":"test-0001","queueId":"toy"})[0],503)
        self.assertEqual(self.call("GET","v2/inbox",owner)[1]["subscriptions"],[])
        self.assertEqual(self.call("POST","v2/inbox/watch",owner,{"runId":"r1","enabled":"false"})[0],400)
        self.assertEqual(self.call("POST","v2/inbox/watch",owner,{"runId":"r1","minutesBefore":20})[0],200)
        self.assertEqual(self.call("GET","v2/inbox",owner)[1]["subscriptions"][0]["minutesBefore"],20)
        self.assertEqual(self.call("GET","v2/inbox",self.pair(True))[1]["subscriptions"],[])

    def _assert_push_payload(self, payload, *, configured, registered, cloud_count=0, delivered_count=0):
        self.assertIs(type(payload["enabled"]), bool)
        self.assertIs(type(payload["configured"]), bool)
        self.assertIs(type(payload["registered"]), bool)
        self.assertIs(type(payload["cloudAccepted"]), bool)
        self.assertIs(type(payload["deviceDelivered"]), bool)
        self.assertIs(type(payload["cloudAcceptedCount"]), int)
        self.assertIs(type(payload["deviceDeliveredCount"]), int)
        self.assertIs(payload["configured"], configured)
        self.assertIs(payload["registered"], registered)
        self.assertIs(payload["cloudAccepted"], cloud_count > 0)
        self.assertIs(payload["deviceDelivered"], delivered_count > 0)
        self.assertEqual(payload["cloudAcceptedCount"], cloud_count)
        self.assertEqual(payload["deviceDeliveredCount"], delivered_count)
        self.assertEqual(payload["source"], "server")

    def _configured_push(self):
        api = self.server.gateway.assistant_api()
        api._push = PushNotifications(
            api.root,
            enabled=True,
            transport=_DeepLinkTransport(),
            protector=_DeepLinkProtector(),
            clock=lambda: 1000.0,
        )
        return api

    def test_push_http_contract_normalizes_status_register_and_unregister(self):
        owner = self.pair(True)
        api = self._configured_push()
        device = self.store.assistant_device(owner)

        status, payload = self.call("GET", "v2/push/status", owner)
        self.assertEqual(status, 200)
        self._assert_push_payload(payload, configured=True, registered=False)

        status, payload = self.call("POST", "v2/push/register", owner, {"token": "token-a"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["stored"])
        self._assert_push_payload(payload, configured=True, registered=True)

        api.push.dispatch([{"noticeId": "push-contract-1", "title": "状态", "body": "更新"}], active=[device])
        api.push.record_delivery(device, "push-contract-1")
        status, payload = self.call("GET", "v2/push/status", owner)
        self.assertEqual(status, 200)
        self._assert_push_payload(payload, configured=True, registered=True, cloud_count=1, delivered_count=1)

        status, payload = self.call("POST", "v2/push/unregister", owner)
        self.assertEqual(status, 200)
        self.assertTrue(payload["unbound"])
        self._assert_push_payload(payload, configured=True, registered=False, cloud_count=1, delivered_count=1)

    def test_push_disabled_reports_status_and_rejects_registration(self):
        owner = self.pair(True)
        status, payload = self.call("GET", "v2/push/status", owner)
        self.assertEqual(status, 200)
        self._assert_push_payload(payload, configured=False, registered=False)
        self.assertIs(payload["enabled"], False)

        self.assertEqual(self.call("POST", "v2/push/register", owner, {"token": "token-disabled"}),
                         (503, {"error": "push_not_configured"}))

        status, payload = self.call("POST", "v2/push/unregister", owner)
        self.assertEqual(status, 200)
        self.assertFalse(payload["unbound"])
        self._assert_push_payload(payload, configured=False, registered=False)

    def test_empty_body_compatibility_is_endpoint_scoped_and_framing_safe(self):
        owner = self.pair(True)
        self._configured_push()

        status, payload = self.call("POST", "v2/push/unregister", owner)
        self.assertEqual(status, 200)
        self.assertFalse(payload["registered"])

        self.assertEqual(self.call("POST", "v2/inbox/pause", owner)[0], 400)
        self.assertEqual(
            self.call("POST", "v2/push/unregister", owner,
                      extra_headers={"Transfer-Encoding": "chunked"})[0],
            400,
        )
        self.assertEqual(
            self.call("POST", "v2/push/unregister", owner,
                      extra_headers={"Content-Length": "0", "Transfer-Encoding": "chunked"})[0],
            400,
        )

    def test_push_endpoints_keep_assistant_authorization_boundary(self):
        observer = self.pair(False)
        for method, path, body in (
            ("GET", "v2/push/status", None),
            ("POST", "v2/push/register", {"token": "token-observer"}),
            ("POST", "v2/push/unregister", {}),
        ):
            status, payload = self.call(method, path, observer, body)
            self.assertEqual(status, 403)
            self.assertEqual(payload, {"error": "assistant_pairing_required"})
        self.assertEqual(self.call("GET", "v2/push/status"), (401, {"error": "unauthorized"}))

    def test_inbox_pause_is_device_scoped_and_persisted_over_loopback(self):
        owner = self.pair(True)
        before = self.call("GET", "v2/inbox", owner)
        self.assertEqual(before[0], 200)
        self.assertIs(before[1]["paused"], False)
        self.assertIsNone(before[1]["pausedUntil"])

        paused = self.call("POST", "v2/inbox/pause", owner,
                           {"until": "2099-01-01T00:00:00Z"})
        self.assertEqual(paused, (200, {
            "paused": True,
            "pausedUntil": "2099-01-01T00:00:00Z",
        }))
        current = self.call("GET", "v2/inbox", owner)
        self.assertEqual(current[1]["pausedUntil"], "2099-01-01T00:00:00Z")
        self.assertIs(current[1]["paused"], True)

        other = self.pair(True)
        other_state = self.call("GET", "v2/inbox", other)
        self.assertIs(other_state[1]["paused"], False)
        self.assertIsNone(other_state[1]["pausedUntil"])

        cleared = self.call("POST", "v2/inbox/pause", owner, {"until": None})
        self.assertEqual(cleared[0], 200)
        self.assertIs(cleared[1]["paused"], False)
        self.assertIsNone(cleared[1]["pausedUntil"])

    def test_paused_loopback_device_keeps_inbox_and_suppresses_fake_push(self):
        class FakePush:
            configured = True

            def __init__(self):
                self.calls = []

            def status(self, device):
                return {"registered": True, "registeredAt": "2020-01-01T00:00:00+00:00"}

            def dispatch(self, notices, *, active):
                self.calls.append((list(notices), list(active)))
                return {"accepted": len(notices), "results": []}

            def close(self):
                return None

        owner = self.pair(True)
        device = self.store.assistant_device(owner)
        api = self.server.gateway.assistant_api()
        fake = FakePush()
        api._push = fake
        self.assertEqual(self.call("POST", "v2/inbox/watch", owner, {"runId": "terminal-1"})[0], 200)
        api.inbox.sync_deliveries(device, [{
            "requestId": "reply-1", "state": "replied", "updatedAt": "2026-12-01T10:00:00Z"
        }])
        api.inbox.evaluate({
            "generatedAt": "2026-12-01T10:00:01Z", "cache": {"stale": False},
            "host": {"status": "ok", "collectedAt": "2026-12-01T10:00:01Z",
                     "disk": {"freeMiB": 9000, "totalMiB": 10000}},
            "runs": [{"runId": "terminal-1", "status": "completed"}], "evidence": [],
        }, lambda value: True)
        self.call("POST", "v2/inbox/pause", owner, {"until": "2099-01-01T00:00:00Z"})
        api._push_updates()
        self.assertEqual(fake.calls, [])
        kinds = {item["kind"] for item in api.inbox.items(device)["items"]}
        self.assertEqual(kinds, {"completed", "agent_reply"})

        self.call("POST", "v2/inbox/pause", owner, {"until": None})
        api._push_updates()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(len(fake.calls[0][0]), 2)

    def test_codex_app_reply_suppresses_only_its_system_push(self):
        class FakePush:
            configured = True

            def __init__(self):
                self.calls = []

            def status(self, device):
                return {"registered": True, "registeredAt": "2020-01-01T00:00:00+00:00"}

            def dispatch(self, notices, *, active):
                self.calls.append((list(notices), list(active)))
                return {"accepted": len(notices), "results": []}

            def close(self):
                return None

        owner = self.pair(True)
        device = self.store.assistant_device(owner)
        api = self.server.gateway.assistant_api()
        fake = FakePush()
        api._push = fake
        api.inbox.sync_deliveries(device, [
            {"requestId": "codex-app-review", "state": "review", "updatedAt": "2026-12-01T09:59:00Z"},
            {"requestId": "codex-app-reply", "state": "replied", "updatedAt": "2026-12-01T10:00:00Z"},
            {"requestId": "peer-reply", "state": "replied", "updatedAt": "2026-12-01T10:00:01Z"},
        ])
        # Simulate a pre-change notice that was already written before the
        # durable route marker became available.  It remains historical, but
        # must not be sent again as a system notification.
        api.inbox.suppress_system_notification(device, "codex-app-review")
        api.inbox.suppress_system_notification(device, "codex-app-reply")
        api._push_updates()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual([item["noticeId"] for item in fake.calls[0][0]], [
            hashlib.sha256(b"peer-reply|agent_reply|2026-12-01T10:00:01Z").hexdigest(),
        ])
        self.assertEqual(
            {item["runId"] for item in api.inbox.items(device)["items"]},
            {"codex-app-review", "codex-app-reply", "peer-reply"},
        )

    def test_authenticated_push_handle_opens_current_item_and_revocation_falls_back(self):
        owner = self.pair(True)
        device = self.store.assistant_device(owner)
        api = self.server.gateway.assistant_api()
        transport = _DeepLinkTransport()
        api._push = PushNotifications(
            api.root,
            enabled=True,
            transport=transport,
            protector=_DeepLinkProtector(),
            clock=lambda: 1000.0,
        )
        self.assertEqual(self.call("POST", "v2/push/register", owner, {"token": "token-a"})[0], 200)
        api.inbox.sync_deliveries(device, [{
            "requestId": "reply-deep-1", "state": "replied", "updatedAt": "2026-12-01T10:00:00Z",
        }])
        api._push_updates()
        self.assertEqual(len(transport.calls), 1)
        link = transport.calls[0]["link"]
        self.assertNotIn("reply-deep-1", link)

        status, resolved = self.call("GET", "v2/inbox/deep-link?opaque=" + link, owner)
        self.assertEqual(status, 200)
        self.assertEqual(resolved["state"], "resolved")
        self.assertEqual(resolved["target"], "inbox")
        self.assertEqual(resolved["item"]["runId"], "reply-deep-1")
        self.assertEqual(resolved["item"]["kind"], "agent_reply")

        self.assertEqual(self.call("POST", "v2/inbox/read", owner,
                                   {"runId": "reply-deep-1", "kind": "agent_reply"})[0], 200)
        status, still_current = self.call("GET", "v2/inbox/deep-link?opaque=" + link, owner)
        self.assertEqual(status, 200)
        self.assertEqual(still_current["state"], "resolved")
        self.assertIsNotNone(still_current["item"]["readAt"])
        notification_id = hashlib.sha256(
            b"reply-deep-1|agent_reply|2026-12-01T10:00:00Z"
        ).hexdigest()
        api.push.revoke(device, notification_id)
        status, fallback = self.call("GET", "v2/inbox/deep-link?opaque=" + link, owner)
        self.assertEqual(status, 200)
        self.assertEqual(fallback, {"state": "fallback", "fallback": "inbox", "reason": "unavailable"})
