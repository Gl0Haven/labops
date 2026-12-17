import base64
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from labops.mobile_push import (
    PUSH_ENABLED_ENV,
    PUSH_SERVICE_ACCOUNT_ENV,
    HuaweiPushTransport,
    PushNotifications,
    build_huawei_jwt,
)
from labops.mobile_api import ApiError


TEST_PRIVATE_KEY = """-----BEGIN PRIVATE KEY-----
MIICeAIBADANBgkqhkiG9w0BAQEFAASCAmIwggJeAgEAAoGBANu2CmyhOZ4tjwFk
JRe3pLke1iKEMM8lbifpTN+b8Ow6oEUwa8pq2brUGdvZJ2opeQFzRkh9MtYskUl+
J7zSP8aSOpYVrjLFwOjxwC9CkegV2eYlFIR8RiYGR2Hw6cDjTzS8DMoOIIG2eZMr
4pkTkk7Zh/FHEfSor6ywPzFvWHINAgMBAAECgYEAsLIMXCSlU+LL2ZCSjCpy3TZB
fGzXXCB8ILjty/97mF/luP8iER4xkKE3UqmnmydTW6k7YtzdX4VkKri8eIyWIDx5
cUF7TF/iX+MusnoDw/6siwFWvmvlccHTaWX9BmBfqwkYOkznMeac0JBxyATzqP8E
66+vSWXcPUqEsjqdKHkCQQD3Q7sah6phupq8IGisVhWhRxB2llrIEKuI/Ga7FCFL
ZiQ8lBpBTC2G4y2wc/5bJUZ2FTrVkbCH0my7rKhCdMbbAkEA43kdgnK2dbD1A+dX
pYDaAswo/eEGsMzCqQVVcvHhZBqhJjrlsHnWKeay0i3CaMo40gufGNgMdcdFQ/Ah
D6v7NwJAFds90bWGQQc+oDx5JCqj1NK0SNc3hRG8J+qvpf+8ha6sq1IoE/eI2rCA
HGXUaPgdh1iPD8vF/+uAwwIbCWzLGwJBAM6DJGFLl46dirNykcW1hzdG9mgWpSZZ
ntgn+X2TTta8vlSg3+opkl8UDIB3/ql3/cHjvxqk+hrrQFz/YmSB9F0CQQDcFD/6
TGva8p192zb89Cg4+CGZlJF8EDoizQBHin9BXBEMzla7VCizfXWuHUFn65QZmQLG
dq4asFWb9rgWgrbD
-----END PRIVATE KEY-----"""


class FixtureProtector:
    def protect(self, data, *, entropy=b""):
        return b"protected:" + bytes(reversed(data)) + entropy[:4]

    def unprotect(self, data, *, entropy=b""):
        prefix = b"protected:"
        assert data.startswith(prefix)
        return bytes(reversed(data[len(prefix):-4]))


class FixtureTransport:
    def __init__(self, accepted=True):
        self.accepted = accepted
        self.calls = []

    def send(self, *, token, title, body):
        self.calls.append({"token": token, "title": title, "body": body})
        return {"accepted": self.accepted, "code": "80000000" if self.accepted else "80100003",
                "requestId": "cloud-1"}


class RaisingTransport(FixtureTransport):
    def send(self, *, token, title, body):
        self.calls.append({"token": token, "title": title, "body": body})
        raise TimeoutError("fixture timeout")


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, _limit):
        return json.dumps(self.payload).encode()


class MobilePushTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-push-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def service(self, *, transport=None, rate=10, enabled=True, clock=None):
        return PushNotifications(
            self.root,
            enabled=enabled,
            transport=transport or FixtureTransport(),
            protector=FixtureProtector(),
            clock=clock or (lambda: 1000.0),
            rate_limit_per_minute=rate,
        )

    def test_feature_is_disabled_without_explicit_enable_and_does_not_create_db(self):
        service = PushNotifications(self.root, env={})
        self.assertFalse(service.status("phone-a")["enabled"])
        self.assertFalse((self.root / "push.sqlite3").exists())
        self.assertEqual(service.dispatch([], active=["phone-a"])["accepted"], 0)
        self.assertFalse((self.root / "push.sqlite3").exists())

    def test_register_encrypts_token_and_dispatch_is_idempotent(self):
        transport = FixtureTransport()
        service = self.service(transport=transport)
        self.assertTrue(service.register("phone-a", {"pushToken": "token-secret-value"})["registered"])
        status = service.status("phone-a")
        self.assertTrue(status["registered"])
        self.assertTrue(status["tokenPresent"])
        self.assertEqual(status["registeredAt"], "1970-01-01T00:16:40Z")
        db = sqlite3.connect(service.path)
        try:
            raw = db.execute("SELECT token_blob FROM devices").fetchone()[0]
            self.assertNotIn(b"token-secret-value", raw)
            self.assertNotIn(b"phone-a", service.path.read_bytes())
        finally:
            db.close()
        notice = {"noticeId": "n-1", "title": "训练状态", "body": "训练状态已更新"}
        first = service.dispatch([notice], active=["phone-a"])
        self.assertEqual(first["accepted"], 1)
        self.assertEqual(first["results"][0]["state"], "cloud_accepted")
        self.assertFalse(first["results"][0]["deviceDelivered"])
        self.assertEqual(transport.calls[0]["token"], "token-secret-value")
        second = service.dispatch([notice], active=["phone-a"])
        self.assertEqual(second["results"][0]["state"], "duplicate")
        self.assertEqual(len(transport.calls), 1)
        service.record_delivery("phone-a", "n-1")
        self.assertEqual(service.status("phone-a")["deviceDelivered"], 1)

    def test_two_instances_atomically_claim_one_notice_before_shared_transport(self):
        class BlockingTransport(FixtureTransport):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def send(self, *, token, title, body):
                self.calls.append({"token": token, "title": title, "body": body})
                self.entered.set()
                if not self.release.wait(5):
                    raise AssertionError("fixture transport was not released")
                return {"accepted": True, "code": "80000000", "requestId": "cloud-race-1"}

        transport = BlockingTransport()
        first = self.service(transport=transport)
        second = self.service(transport=transport)
        first.register("phone-a", {"pushToken": "token-a"})
        notice = {"noticeId": "race-1", "title": "状态", "body": "更新"}
        results = {}

        def dispatch(name, service):
            results[name] = service.dispatch([notice], active=["phone-a"])

        first_thread = threading.Thread(target=dispatch, args=("first", first))
        second_thread = threading.Thread(target=dispatch, args=("second", second))
        first_thread.start()
        self.assertTrue(transport.entered.wait(5))
        second_thread.start()
        second_thread.join(5)
        self.assertFalse(second_thread.is_alive())
        transport.release.set()
        first_thread.join(5)
        self.assertFalse(first_thread.is_alive())

        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(results["first"]["results"][0]["state"], "cloud_accepted")
        self.assertEqual(results["second"]["results"][0]["state"], "unknown")

    def test_read_revoke_and_unbind_prevent_sending(self):
        transport = FixtureTransport()
        service = self.service(transport=transport)
        service.register("phone-a", {"pushToken": "token-a"})
        service.mark_read("phone-a", "read-1")
        service.revoke("phone-a", "revoked-1")
        result = service.dispatch([
            {"noticeId": "read-1", "title": "状态", "body": "已读通知"},
            {"noticeId": "revoked-1", "title": "状态", "body": "撤销通知"},
        ], active=["phone-a"])
        self.assertEqual({item["state"] for item in result["results"]}, {"read", "revoked_notice"})
        self.assertEqual(transport.calls, [])
        service.unregister("phone-a")
        result = service.dispatch([{ "noticeId": "new-1", "title": "状态", "body": "新的状态"}], active=["phone-a"])
        self.assertEqual(result["results"][0]["state"], "revoked")
        self.assertFalse(service.status("phone-a")["tokenPresent"])

    def test_unbind_works_when_service_account_is_temporarily_offline(self):
        transport = FixtureTransport()
        service = self.service(transport=transport)
        service.register("phone-a", {"pushToken": "token-a"})
        service.close()
        offline = PushNotifications(
            self.root,
            enabled=True,
            env={PUSH_ENABLED_ENV: "1", PUSH_SERVICE_ACCOUNT_ENV: str(self.root / "missing.json")},
            protector=FixtureProtector(),
        )
        result = offline.register("phone-a", {"action": "unbind"})
        self.assertTrue(result["unbound"])
        self.assertFalse(offline.status("phone-a")["tokenPresent"])

    def test_unbind_can_remove_a_stale_binding_when_feature_gate_is_off(self):
        service = self.service(transport=FixtureTransport())
        service.register("phone-a", {"pushToken": "token-a"})
        disabled = PushNotifications(self.root, env={})
        result = disabled.register("phone-a", {"action": "unbind"})
        self.assertTrue(result["unbound"])

    def test_sensitive_notice_and_rate_limit_are_blocked(self):
        service = self.service(transport=FixtureTransport(), rate=1)
        service.register("phone-a", {"pushToken": "token-a"})
        with self.assertRaises(ApiError) as error:
            service.dispatch([{ "noticeId": "bad-1", "title": "状态", "body": "runId=private"}], active=["phone-a"])
        self.assertEqual(error.exception.code, "sensitive_notice_blocked")
        notices = [
            {"noticeId": "ok-1", "title": "状态", "body": "第一条"},
            {"noticeId": "ok-2", "title": "状态", "body": "第二条"},
        ]
        result = service.dispatch(notices, active=["phone-a"])
        self.assertEqual([row["state"] for row in result["results"]], ["cloud_accepted", "rate_limited"])

    def test_huawei_v3_request_uses_ps256_and_never_contacts_network_in_constructor(self):
        calls = []

        def opener(request, timeout):
            calls.append((request, timeout))
            return _Response({"code": "80000000", "msg": "Success", "requestId": "huawei-1"})

        account = {
            "project_id": "project-1",
            "key_id": "key-1",
            "sub_account": "sub-1",
            "private_key": TEST_PRIVATE_KEY,
        }
        token = build_huawei_jwt(account, now=1000)
        header, payload, signature = token.split(".")
        self.assertEqual(json.loads(base64.urlsafe_b64decode(header + "=="))["alg"], "PS256")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
        self.assertEqual(claims, {"aud": "https://oauth-login.cloud.huawei.com/oauth2/v3/token",
                                  "exp": 4600, "iat": 1000, "iss": "sub-1"})
        self.assertGreater(len(signature), 100)
        transport = HuaweiPushTransport(account, opener=opener, clock=lambda: 1000.0)
        result = transport.send(token="device-token", title="状态", body="训练状态已更新")
        self.assertTrue(result["accepted"])
        request, timeout = calls[0]
        self.assertEqual(timeout, 15.0)
        self.assertEqual(request.full_url, "https://push-api.cloud.huawei.com/v3/project-1/messages:send")
        self.assertEqual(request.headers["Push-type"], "0")
        self.assertTrue(request.headers["Authorization"].startswith("Bearer ey"))
        payload = json.loads(request.data)
        self.assertEqual(payload["target"], {"token": ["device-token"]})
        self.assertEqual(payload["payload"]["notification"]["clickAction"],
                         {"actionType": 1, "action": "com.labops.companion.OPEN_INBOX"})
        self.assertNotIn("noticeId", json.dumps(payload))

    def test_huawei_deep_link_contains_only_random_handle_and_resolves_after_auth(self):
        calls = []

        def opener(request, timeout):
            calls.append((request, timeout))
            return _Response({"code": "80000000", "requestId": "huawei-deep-1"})

        account = {
            "project_id": "project-1",
            "key_id": "key-1",
            "sub_account": "sub-1",
            "private_key": TEST_PRIVATE_KEY,
        }
        transport = HuaweiPushTransport(account, opener=opener, clock=lambda: 1000.0)
        service = self.service(transport=transport)
        service.register("phone-a", {"pushToken": "token-a"})
        result = service.dispatch([{
            "noticeId": "run-opaque-1", "title": "内部标题", "body": "不应进入系统通知正文",
        }], active=["phone-a"])
        self.assertEqual(result["results"][0]["state"], "cloud_accepted")
        payload = json.loads(calls[0][0].data)
        click = payload["payload"]["notification"]["clickAction"]
        self.assertEqual(click["actionType"], 1)
        self.assertEqual(click["action"], "com.labops.companion.OPEN_INBOX")
        self.assertEqual(click["uri"], "labops://inbox/deep-link")
        link = click["data"]["labopsInboxOpaque"]
        self.assertRegex(link, r"^[a-f0-9]{64}$")
        self.assertNotIn(link.encode(), service.path.read_bytes())
        self.assertEqual(service.resolve_deep_link("phone-a", link), "run-opaque-1")
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("run-opaque-1", serialized)
        self.assertNotIn("不应进入系统通知正文", serialized)
        self.assertEqual(payload["payload"]["notification"]["title"], "Labops")
        self.assertEqual(payload["payload"]["notification"]["body"], "打开 LabOps 收件箱查看")

        self.assertIsNone(service.resolve_deep_link("phone-b", link))
        service.mark_read("phone-a", "run-opaque-1")
        self.assertEqual(service.resolve_deep_link("phone-a", link), "run-opaque-1")
        service.revoke("phone-a", "run-opaque-1")
        self.assertIsNone(service.resolve_deep_link("phone-a", link))

    def test_deep_link_is_per_device_and_expires_or_unbinds_safely(self):
        calls = []

        def opener(request, timeout):
            calls.append(request)
            return _Response({"code": "80000000"})

        account = {
            "project_id": "project-1", "key_id": "key-1", "sub_account": "sub-1",
            "private_key": TEST_PRIVATE_KEY,
        }
        now = [1000.0]
        transport = HuaweiPushTransport(account, opener=opener, clock=lambda: now[0])
        service = self.service(transport=transport, clock=lambda: now[0])
        service.register("phone-a", {"pushToken": "token-a"})
        service.register("phone-b", {"pushToken": "token-b"})
        service.dispatch([{"noticeId": "n-per-device", "title": "状态", "body": "更新"}],
                        active=["phone-a", "phone-b"])
        links = [json.loads(request.data)["payload"]["notification"]["clickAction"]["data"]["labopsInboxOpaque"]
                 for request in calls]
        self.assertEqual(len(links), 2)
        self.assertEqual(len(set(links)), 2)
        self.assertEqual(service.resolve_deep_link("phone-a", links[0]), "n-per-device")
        self.assertIsNone(service.resolve_deep_link("phone-a", links[1]))
        now[0] += 24 * 60 * 60 + 1
        self.assertIsNone(service.resolve_deep_link("phone-b", links[1]))
        service.unregister("phone-a")
        self.assertIsNone(service.resolve_deep_link("phone-a", links[0]))
        service.dispatch([{"noticeId": "later", "title": "状态", "body": "更新"}], active=["phone-b"])
        with closing(sqlite3.connect(service.path)) as db:
            self.assertEqual(db.execute("SELECT notice_id FROM deep_links").fetchall(), [("later",)])

    def test_transport_timeout_is_unknown_and_never_retried(self):
        transport = RaisingTransport()
        service = self.service(transport=transport)
        service.register("phone-a", {"pushToken": "token-a"})
        notice = {"noticeId": "timeout-1", "title": "状态", "body": "更新"}
        first = service.dispatch([notice], active=["phone-a"])
        second = service.dispatch([notice], active=["phone-a"])
        self.assertEqual(first["results"][0]["state"], "unknown")
        self.assertEqual(second["results"][0]["state"], "unknown")
        self.assertEqual(len(transport.calls), 1)
        service.close()
        restarted_transport = RaisingTransport()
        restarted = self.service(transport=restarted_transport)
        restarted_result = restarted.dispatch([notice], active=["phone-a"])
        self.assertEqual(restarted_result["results"][0]["state"], "unknown")
        self.assertEqual(restarted_transport.calls, [])
        db = sqlite3.connect(service.path)
        try:
            self.assertEqual(db.execute("SELECT state FROM deliveries").fetchone()[0], "unknown")
        finally:
            db.close()

    def test_explicit_env_configuration_is_read_only_and_missing_file_never_sends(self):
        service = PushNotifications(self.root, env={PUSH_ENABLED_ENV: "1", PUSH_SERVICE_ACCOUNT_ENV: str(self.root / "missing.json")})
        status = service.status("phone-a")
        self.assertTrue(status["enabled"])
        self.assertFalse(status["configured"])
        self.assertEqual(status["configurationError"], "push_not_configured")
        result = service.dispatch([{ "noticeId": "n-1", "title": "状态", "body": "更新"}], active=["phone-a"])
        self.assertEqual(result["accepted"], 0)
        self.assertFalse((self.root / "push.sqlite3").exists())

    def test_valid_explicit_service_account_is_loaded_without_network(self):
        key_path = self.root / "service-account.json"
        key_path.write_text(json.dumps({
            "project_id": "project-1", "key_id": "key-1", "sub_account": "sub-1",
            "private_key": TEST_PRIVATE_KEY,
        }), encoding="utf-8")
        service = PushNotifications(self.root, env={PUSH_ENABLED_ENV: "1", PUSH_SERVICE_ACCOUNT_ENV: str(key_path)})
        self.assertTrue(service.configured)
        self.assertFalse((self.root / "push.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
