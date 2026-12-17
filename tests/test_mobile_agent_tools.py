import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from labops import mobile
from labops.mobile_api import ApiError
from labops.mobile_chat import ProviderError, _parse_tool_call


class MobileAgentToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-agent-tools-")
        self.root = Path(self.temp.name)
        self.business = self.root / "business.sqlite3"
        sqlite3.connect(self.business).close()
        self.credentials = self.root / "credentials.sqlite3"
        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code(assistant=True)
            self.token = store.consume_pairing_code(pair.code)
            self.device = store.assistant_device(self.token)
        self.gateway = mobile.MobileGateway(self.business, self.credentials)
        self.api = self.gateway.assistant_api()

    def tearDown(self):
        self.gateway.close()
        self.temp.cleanup()

    def test_handoff_inbox_supports_exact_reply_and_stable_state(self):
        target = self.api.relay.register(
            self.device, {"kind": "codex", "threadId": "thread-a", "alias": "Codex"}
        )
        grant = self.api.relay.grant(self.device, target["targetId"])
        request_id = "ds-reply-1"
        self.api.relay.send(
            self.device,
            {"requestId": request_id, "targetId": target["targetId"], "text": "handoff"},
            automatic=True,
        )

        review = self.api.agent_tool(self.device, "handoff_inbox", {}, "tool-inbox")
        self.assertEqual(review["items"][0]["state"], "review")
        self.assertEqual(review["items"][0]["status"], "awaiting_approval")

        self.api.relay.decide(self.device, request_id)
        claimed = self.api.relay.peer(
            grant["peerToken"], "claim", {"threadId": "thread-a"},
            self.gateway.credentials.device_active,
        )
        self.assertEqual(claimed["item"]["requestId"], request_id)
        self.api.relay.peer(
            grant["peerToken"], "reply",
            {"threadId": "thread-a", "requestId": request_id, "text": "R" * 900},
            self.gateway.credentials.device_active,
        )

        exact = self.api.agent_tool(
            self.device, "handoff_inbox", {"requestId": request_id}, "tool-inbox-exact"
        )
        self.assertEqual(len(exact["items"]), 1)
        self.assertEqual(exact["items"][0]["state"], "replied")
        self.assertEqual(exact["items"][0]["status"], "replied")
        self.assertEqual(len(exact["items"][0]["reply"]), 800)

    def test_watch_run_requires_one_public_run_and_writes_only_subscription(self):
        with patch.object(
            self.api, "monitor_snapshot", return_value={"runs": [{"runId": "public-run"}]}
        ), patch.object(self.api, "start_reminders") as start:
            result = self.api.agent_tool(
                self.device,
                "watch_run",
                {"runId": "public-run", "minutesBefore": 15},
                "tool-watch",
            )
        self.assertEqual(result, {"runId": "public-run", "subscribed": True})
        start.assert_called_once_with()
        subscriptions = self.api.inbox.items(self.device)["subscriptions"]
        self.assertEqual(subscriptions[0]["runId"], "public-run")
        self.assertEqual(subscriptions[0]["minutesBefore"], 15)

        with patch.object(self.api, "monitor_snapshot", return_value={"runs": []}):
            with self.assertRaisesRegex(ApiError, "run_not_found"):
                self.api.agent_tool(self.device, "watch_run", {"runId": "private-run"}, "tool-private")
        with patch.object(self.api, "monitor_snapshot", return_value={"runs": [{"runId": "public-run"}]}):
            with self.assertRaisesRegex(ApiError, "run_not_found"):
                self.api.agent_tool(self.device, "watch_run", {"runId": "public"}, "tool-prefix")

    def test_tool_arguments_allow_exact_inbox_filter_and_watch_run_but_not_extra_fields(self):
        call_id, name, arguments = _parse_tool_call({
            "id": "call-inbox", "name": "handoff_inbox",
            "arguments": json.dumps({"requestId": "ds-reply-1"}),
        })
        self.assertEqual((call_id, name, arguments), ("call-inbox", "handoff_inbox", {"requestId": "ds-reply-1"}))
        self.assertEqual(
            _parse_tool_call({
                "id": "call-watch", "name": "watch_run",
                "arguments": json.dumps({"runId": "public-run", "minutesBefore": 0}),
            })[1:],
            ("watch_run", {"runId": "public-run", "minutesBefore": 0}),
        )
        with self.assertRaisesRegex(ProviderError, "tool_arguments_invalid"):
            _parse_tool_call({
                "id": "call-inbox-bad", "name": "handoff_inbox",
                "arguments": json.dumps({"requestId": "ds-reply-1", "reply": True}),
            })

    def test_thread_query_inputs_are_bounded_and_use_opaque_target_ids(self):
        def parse(arguments):
            return _parse_tool_call({"id": "read-1", "name": "query_threads", "arguments": json.dumps(arguments)})[2]

        for args in ({"query": "实验结果"}, {"targetId": "t-1", "limit": 12, "offset": 0}):
            self.assertEqual(parse(args), args)
        for args in ({}, {"query": " "}, {"query": "a" * 161}, {"threadId": "raw"}, {"targetId": None},
                     {"targetId": "../other"}, {"targetId": "t", "limit": True}, {"query": "x", "limit": 13},
                     {"query": "x", "offset": -1}, {"query": "x", "offset": 10001}, {"path": "/private"}):
            with self.subTest(args=args), self.assertRaisesRegex(ProviderError, "tool_arguments_invalid"):
                parse(args)

    def test_revoked_device_cannot_query_threads(self):
        self.gateway.credentials.revoke_token(self.token)
        with self.assertRaisesRegex(ApiError, "device_revoked"):
            self.api.agent_tool(self.device, "query_threads", {"query": "fixture"}, "tool-revoked")


if __name__ == "__main__":
    unittest.main()
