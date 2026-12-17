import asyncio
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from labops import db, mobile
from labops.mobile_chat import ProviderChunk
from labops.mobile_chat_http import ChatHTTP
from labops.mobile_thread_shares import set_project_share


class FakeDS:
    """Offline streaming model that exercises the real ChatService loop."""

    def __init__(self):
        self.target_id = ""
        self.calls = []
        self.tool_calls = []
        self.validated_keys = []
        self.paused = threading.Event()
        self.resume = threading.Event()

    def validate_key(self, key):
        self.validated_keys.append(key)
        return True

    async def stream(self, messages, *, model, request_id, stop_event, tools=None):
        self.calls.append({"requestId": request_id, "messages": list(messages), "tools": tools})
        tool_messages = [item for item in messages if item.get("role") == "tool"]
        if tool_messages:
            content = tool_messages[-1].get("content", "")
            if request_id.startswith("workflow-threads-"):
                payload = json.loads(content)
                if "error" in payload:
                    text = payload["error"]
                elif request_id == "workflow-threads-directory" and len(tool_messages) == 1:
                    target = payload["items"][0]["targetId"]
                    yield ProviderChunk("tool_call", tool_call={
                        "id": "call-read", "name": "query_threads", "arguments": json.dumps({"targetId": target}),
                    })
                    yield ProviderChunk("done")
                    return
                else:
                    text = "历史记录匹配数 " + str(len(payload["items"]))
            elif "Codex reply visible" in content:
                text = "已收到 Codex 回复：Codex reply visible"
            elif '"items"' in content:
                text = "已读取已授权目标"
            elif "requestId" in content:
                text = "交接已提交，等待手机审批"
            else:
                text = "工具结果已返回"
            yield ProviderChunk("delta", text=text)
            yield ProviderChunk("done")
            return

        user = next((item.get("content", "") for item in reversed(messages) if item.get("role") == "user"), "")
        if request_id == "workflow-threads-directory":
            name, arguments = "list_threads", json.dumps({"kind": "codex", "query": "fixture", "limit": 1})
        elif request_id.startswith("workflow-threads-"):
            name, arguments = "query_threads", json.dumps({"query": user})
        elif "list" in user.lower() or "目标" in user:
            name, arguments = "list_targets", "{}"
        elif "send" in user.lower() or "交接" in user:
            name = "send_handoff"
            arguments = json.dumps({"targetId": self.target_id, "text": "fixture handoff"})
        elif "inbox" in user.lower() or "回复" in user:
            name, arguments = "handoff_inbox", "{}"
        else:
            yield ProviderChunk("delta", text="实时")
            if user == "wait here":
                self.paused.set()
                await asyncio.to_thread(self.resume.wait, 4)
            yield ProviderChunk("delta", text="文本")
            yield ProviderChunk("done")
            return
        call_id = {
            "list_threads": "call-directory",
            "query_threads": "call-read",
            "list_targets": "call-list",
            "send_handoff": "call-send",
            "handoff_inbox": "call-inbox",
        }[name]
        self.tool_calls.append((request_id, name, arguments))
        yield ProviderChunk("tool_call", tool_call={"id": call_id, "name": name, "arguments": arguments})
        yield ProviderChunk("done")


class MobileWorkflowTests(unittest.TestCase):
    """Full local HTTP path: phone -> fake DS -> relay approval -> target reply."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-workflow-")
        self.root = Path(self.temp.name)
        business = self.root / "business.sqlite3"
        sqlite3.connect(business).close()
        credentials = self.root / "credentials.sqlite3"
        self.server = mobile.create_server(business, credentials, port=0)
        self.gateway = self.server.gateway
        self.api = self.gateway.assistant_api()
        self.provider = FakeDS()
        self.chat_root = self.root / "chat-state"

        def factory(_device, _keys):
            return self.provider

        # Keep production AssistantAPI/mobile_api.py untouched.  This test
        # injects the fake ChatHTTP at the existing private seam so every wire
        # request still traverses the real loopback MobileHTTPServer.
        self.api._chat = ChatHTTP(
            self.chat_root,
            provider_factory=factory,
            tool_handler=self.api.agent_tool,
            timeout=10,
        )
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self._close)

        self.owner = self._pair_assistant()
        status, target = self.call(
            "POST", "v2/targets/register", self.owner,
            {"kind": "codex", "threadId": "codex-thread", "alias": "Codex"},
        )
        self.assertEqual(status, 200)
        self.target_id = target["targetId"]
        self.provider.target_id = self.target_id
        status, grant = self.call(
            "POST", "v2/targets/grant", self.owner,
            {"targetId": self.target_id, "allowAuto": False},
        )
        self.assertEqual(status, 200)
        self.peer = grant["peerToken"]
        status, key = self.call(
            "POST", "v2/chat/key", self.owner,
            {"provider": "deepseek", "key": "fixture-key"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(key["verified"])

    def _close(self):
        self.server.shutdown()
        self.worker.join(timeout=5)
        self.server.server_close()
        self.gateway.close()
        self.temp.cleanup()

    def call(self, method, path, token=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        wire_path = "/mobile/" + path
        try:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            connection.request(method, wire_path, encoded, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def _pair_assistant(self):
        code = self.gateway.credentials.issue_pairing_code(assistant=True).code
        status, result = self.call("POST", "v1/pair", body={"code": code})
        self.assertEqual(status, 200)
        return result["token"]

    def test_models_route_reaches_authenticated_chat_adapter_without_provider_network(self):
        status, result = self.call("GET", "v2/chat/status", self.owner)
        self.assertEqual((status, result["historyTools"]), (200, ["list_threads", "query_threads"]))
        self.assertEqual(self.provider.calls, [])
        status, result = self.call("GET", "v2/models", self.owner)
        self.assertEqual(status, 200)
        self.assertEqual(result["source"], "server")
        self.assertIsInstance(result["models"], list)

        status, result = self.call("POST", "v2/models", self.owner, {})
        self.assertEqual((status, result), (404, {"error": "not_found"}))

    def _chat_send(self, request_id, content, token=None):
        status, result = self.call(
            "POST", "v2/chat/send", token or self.owner,
            {"requestId": request_id, "content": content},
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["state"], "ACCEPTED")
        return result

    def test_selected_conversation_displays_partial_text_before_completion(self):
        first = self._chat_send("workflow-first", "finished")
        self._wait_chat("workflow-first")
        second = self._chat_send("workflow-slow", "wait here")
        self.addCleanup(self.provider.resume.set)
        self.assertTrue(self.provider.paused.wait(2))
        def activity(conversation):
            path = "v2/chat/status?" + urlencode({"conversationId": conversation["conversationId"]})
            status, result = self.call("GET", path, self.owner)
            self.assertEqual(status, 200)
            return result["state"], result["partialText"], result["requestId"]
        self.assertEqual(activity(second), ("STREAMING","实时","workflow-slow"))
        self.assertEqual(activity(first), ("COMPLETED","","workflow-first"))
        self.provider.resume.set()
        self._wait_chat("workflow-slow")
        self.assertEqual(activity(second), ("COMPLETED","","workflow-slow"))
        self.assertEqual(self._messages(second["conversationId"])[-1]["content"], "实时文本")

    def _wait_chat(self, request_id, token=None):
        query = "v2/chat/events?" + urlencode({"requestId": request_id})
        latest = None
        for _ in range(200):
            status, latest = self.call("GET", query, token or self.owner)
            self.assertEqual(status, 200)
            if any(item["event"] in {"completed", "error", "stopped", "interrupted"}
                   for item in latest["events"]):
                return latest
            time.sleep(0.01)
        self.fail(f"chat did not reach a terminal event: {latest}")

    def _messages(self, conversation_id, token=None):
        query = "v2/chat/messages?" + urlencode({"conversationId": conversation_id})
        status, result = self.call("GET", query, token or self.owner)
        self.assertEqual(status, 200)
        return result["messages"]

    def test_streaming_text_and_allowlisted_list_targets_tool_are_user_visible(self):
        direct = self._chat_send("workflow-text", "请给我一段实时文本")
        events = self._wait_chat("workflow-text")
        delta = [item["data"].get("text", "") for item in events["events"] if item["event"] == "delta"]
        self.assertEqual("".join(delta), "实时文本")
        messages = self._messages(direct["conversationId"])
        self.assertEqual(messages[-1]["content"], "实时文本")

        listed = self._chat_send("workflow-list", "list targets")
        self._wait_chat("workflow-list")
        messages = self._messages(listed["conversationId"])
        self.assertIn("已读取已授权目标", messages[-1]["content"])
        self.assertIn(("workflow-list", "list_targets", "{}"), self.provider.tool_calls)
        self.assertTrue(self.provider.calls[-1]["tools"])

    def test_phone_chat_queries_authorized_codex_history_with_an_explicit_read_binding(self):
        repo = self.root / "fixture-repo"
        repo.mkdir()
        conn = db.initialize(self.gateway.business_path)
        try:
            conn.execute("INSERT INTO repos(repo_id,path,main_ref,trusted_for_exec,confidential,created_at) "
                         "VALUES('toy',?,'main',1,0,'2026-01-01')", (str(repo),))
            conn.commit()
        finally:
            conn.close()
        device = self.gateway.credentials.assistant_device(self.owner)
        thread = "77777777-1111-4444-aaaa-111111111111"
        registered = self.api.relay.register(device, {"threadId": thread, "kind": "codex", "alias": "fixture"})
        target = registered["targetId"]
        self.api.relay.grant(device, target)
        self.api.native.bind(device, target, "toy", thread)
        codex = self.root / "fixture-codex"
        directory = codex / "sessions/2026/01/01"
        directory.mkdir(parents=True)
        marker = "fixture-unique-transcript-line"
        rows = [
            {"type": "session_meta", "payload": {"id": thread, "cwd": str(repo)}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": marker}},
        ]
        rollout = directory / f"rollout-2026-01-01T00-00-00-{thread}.jsonl"
        rollout.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        with patch.dict(os.environ, {"LABOPS_CODEX_HOME": str(codex), "LABOPS_CLAUDE_HOME": str(self.root / "claude")}):
            denied = self._chat_send("workflow-threads-denied", "unique")
            self._wait_chat("workflow-threads-denied")
            self.assertEqual(self._messages(denied["conversationId"])[-1]["content"], "thread_access_denied")

            self.api.native.bind(device, target, "toy", thread, allow_thread_read=True, replace=True)
            allowed = self._chat_send("workflow-threads-read", "unique")
            events = self._wait_chat("workflow-threads-read")
            self.assertEqual(self._messages(allowed["conversationId"])[-1]["content"], "历史记录匹配数 1")

            reader = self._pair_assistant()
            reader_device = self.gateway.credentials.assistant_device(reader)
            self.assertEqual(self.api.relay.targets(reader_device)["items"], [])
            self.assertEqual(self.call("POST", "v2/chat/key", reader, {"provider": "deepseek", "key": "fixture-key"})[0], 200)
            set_project_share(self.api, reader_device, "toy")
            index = sqlite3.connect(codex / "state_5.sqlite")
            try:
                index.execute("CREATE TABLE threads(id TEXT,cwd TEXT,rollout_path TEXT,updated_at INTEGER,title TEXT)")
                index.execute("INSERT INTO threads VALUES(?,?,?,?,?)", (thread, str(repo), str(rollout), 100, "fixture"))
                index.commit()
            finally:
                index.close()
            browse = self._chat_send("workflow-threads-directory", "查找最近的会话并阅读", reader)
            self._wait_chat("workflow-threads-directory", reader)
            self.assertEqual(self._messages(browse["conversationId"], reader)[-1]["content"], "历史记录匹配数 1")
            directory_calls = [c for c in self.provider.calls if c["requestId"] == "workflow-threads-directory"]
            self.assertEqual(len(directory_calls), 3)
            read_id = json.loads(directory_calls[1]["messages"][-1]["content"])["items"][0]["targetId"]
            self.assertRegex(read_id, r"^history_[0-9a-f]{32}$")
            self.assertIn(marker, directory_calls[-1]["messages"][-1]["content"])
            status, error = self.call("POST", "v2/deliveries/send", reader,
                                      {"requestId": "history-send-denied", "targetId": read_id, "text": "fixture"})
            self.assertEqual((status, error["error"]), (403, "target_not_granted"))
            self.assertEqual(self.api.relay.deliveries(reader_device)["items"], [])
        requests = [call for call in self.provider.calls if call["requestId"] == "workflow-threads-read"]
        self.assertEqual(len(requests), 2)
        self.assertNotIn(marker, str(requests[0]))
        tool_message = requests[1]["messages"][-1]
        self.assertEqual(tool_message["role"], "tool")
        self.assertIn(marker, json.loads(tool_message["content"])["items"][0]["text"])
        self.assertNotIn(marker, json.dumps(events))
        self.assertEqual(self.api.relay.deliveries(device)["items"], [])

    def test_send_handoff_requires_phone_approval_then_registered_target_reply_is_visible(self):
        sent = self._chat_send("workflow-send", "send handoff")
        self._wait_chat("workflow-send")
        messages = self._messages(sent["conversationId"])
        self.assertIn("等待手机审批", messages[-1]["content"])

        status, deliveries = self.call("GET", "v2/deliveries", self.owner)
        self.assertEqual(status, 200)
        item = next(row for row in deliveries["items"] if row["requestId"].startswith("ds_"))
        self.assertEqual(item["state"], "review")

        status, approved = self.call(
            "POST", "v2/deliveries/approve", self.owner,
            {"requestId": item["requestId"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(approved["state"], "pending")

        status, claim = self.call(
            "POST", "v2/peer/claim", self.peer,
            {"threadId": "codex-thread"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(claim["item"]["requestId"], item["requestId"])
        status, reply = self.call(
            "POST", "v2/peer/reply", self.peer,
            {"threadId": "codex-thread", "requestId": item["requestId"], "text": "Codex reply visible"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(reply["state"], "replied")

        status, deliveries = self.call("GET", "v2/deliveries", self.owner)
        self.assertEqual(status, 200)
        completed = next(row for row in deliveries["items"] if row["requestId"] == item["requestId"])
        self.assertEqual(completed["reply"], "Codex reply visible")

        inbox = self._chat_send("workflow-inbox", "show inbox")
        self._wait_chat("workflow-inbox")
        messages = self._messages(inbox["conversationId"])
        self.assertIn("Codex reply visible", messages[-1]["content"])
        self.assertIn(("workflow-send", "send_handoff",
                       json.dumps({"targetId": self.target_id, "text": "fixture handoff"})),
                      self.provider.tool_calls)
        self.assertIn(("workflow-inbox", "handoff_inbox", "{}"), self.provider.tool_calls)


if __name__ == "__main__":
    unittest.main()
