import asyncio
import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from labops.mobile_chat import (
    ChatError,
    ChatService,
    ChatStore,
    DPAPIKeyStore,
    DeepSeekProvider,
    EventCursorError,
    IdempotencyConflict,
    ModelRegistry,
    ProviderChunk,
    ProviderError,
    ProviderSpec,
    SecretError,
    SecretStatus,
    TOOL_DEFINITIONS,
    ValidationError,
    _parse_tool_call,
    _safe_tool_result,
    default_deepseek_model,
    iter_sse_events,
)
from labops.mobile_chat_http import ChatHTTP, ChatHTTPError, chat_store_path, materialize_handoff_reply


class FixtureProtector:
    """Offline substitute; no Windows key or network is used by this suite."""

    def protect(self, data: bytes) -> bytes:
        return base64.b64encode(data[::-1])

    def unprotect(self, data: bytes) -> bytes:
        return base64.b64decode(data)[::-1]


class FixtureProvider:
    def __init__(self, responses=None, *, wait_for_stop=False):
        self.responses = list(responses or ["fixture reply"])
        self.wait_for_stop = wait_for_stop
        self.calls = 0
        self.received = []
        self.release = asyncio.Event()

    async def validate_key(self, api_key):
        return api_key == "fixture-key"

    async def stream(self, messages, *, model, request_id, stop_event):
        self.calls += 1
        self.received.append((model, [dict(item) for item in messages]))
        if self.wait_for_stop:
            while not stop_event.is_set() and not self.release.is_set():
                await asyncio.sleep(0.005)
            if stop_event.is_set():
                return
        for part in self.responses:
            await asyncio.sleep(0)
            yield ProviderChunk("delta", text=part)
        yield ProviderChunk("usage", usage={"prompt_tokens": len(messages), "completion_tokens": 1})
        yield ProviderChunk("done")


class ToolFixtureProvider:
    def __init__(self, tool_name="list_targets", arguments="{}"):
        self.tool_name = tool_name
        self.arguments = arguments
        self.calls = 0
        self.tool_schemas = []
        self.messages = []

    async def validate_key(self, api_key):
        return api_key == "fixture-key"

    async def stream(self, messages, *, model, request_id, stop_event, tools=None):
        self.calls += 1
        self.messages.append([dict(item) for item in messages])
        self.tool_schemas.append(tools)
        if not any(item.get("role") == "tool" for item in messages):
            yield ProviderChunk(
                "tool_call",
                tool_call={"id": "call-1", "name": self.tool_name, "arguments": self.arguments},
            )
        else:
            yield ProviderChunk("delta", text="tool result used")
        yield ProviderChunk("done")


class QueryThreadsBatchProvider:
    """Offline DeepSeek-shaped provider for a same-round Claude/Codex read."""

    def __init__(self):
        self.calls = 0
        self.messages = []
        self.tool_schemas = []

    async def validate_key(self, api_key):
        return api_key == "fixture-key"

    async def stream(self, messages, *, model, request_id, stop_event, tools=None):
        self.calls += 1
        self.messages.append([dict(item) for item in messages])
        self.tool_schemas.append([item["function"]["name"] for item in (tools or ())])
        if self.calls == 1:
            for index, kind in enumerate(("claude", "codex"), start=1):
                yield ProviderChunk(
                    "tool_call",
                    tool_call={
                        "id": f"query-{index}",
                        "name": "query_threads",
                        "arguments": json.dumps({"query": "fixture", "kind": kind}),
                    },
                )
            yield ProviderChunk("done")
            return
        yield ProviderChunk("delta", text="Claude/Codex 历史已对照")
        yield ProviderChunk("done")


class FailingProvider(FixtureProvider):
    async def stream(self, messages, *, model, request_id, stop_event):
        self.calls += 1
        yield ProviderChunk("delta", text="partial before disconnect")
        raise ProviderError("provider_unavailable")


class BlockingProvider(FixtureProvider):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()

    async def stream(self, messages, *, model, request_id, stop_event):
        self.calls += 1
        self.started.set()
        while not stop_event.is_set():
            await asyncio.sleep(0.005)


class ToolThenBlockingProvider:
    def __init__(self):
        self.calls = 0
        self.tool_completed = threading.Event()

    async def stream(self, messages, *, model, request_id, stop_event, tools=None):
        self.calls += 1
        if self.calls == 1:
            yield ProviderChunk(
                "tool_call",
                tool_call={"id": "handoff-1", "name": "send_handoff",
                           "arguments": '{"targetId":"codex","text":"handoff"}'},
            )
            self.tool_completed.set()
            yield ProviderChunk("done")
            return
        while not stop_event.is_set():
            await asyncio.sleep(0.005)


class FixtureDeepSeekProvider(DeepSeekProvider):
    def __init__(self, key_store):
        super().__init__(
            key_store,
            base_url="https://fixture.invalid",
            allowed_hosts=("fixture.invalid",),
        )
        self.request = None

    async def _http_lines(self, request):
        self.request = request
        yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n'
        yield b'\n'
        yield b'data: {"usage":{"prompt_tokens":2,"completion_tokens":1}}\n'
        yield b'\n'
        yield b'data: [DONE]\n'
        yield b'\n'


class FixtureDeepSeekToolProvider(FixtureDeepSeekProvider):
    async def _http_lines(self, request):
        self.request = request
        yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call-1","function":{"name":"send_handoff","arguments":"{\\"targetId\\":\\"codex\\",\\"text\\":\\"hel"}}]}}]}\n'
        yield b'\n'
        yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"lo\\"}"}}]}}]}\n'
        yield b'\n'
        yield b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n'
        yield b'\n'
        yield b'data: {"usage":{"prompt_tokens":2,"completion_tokens":1}}\n'
        yield b'\n'
        yield b'data: [DONE]\n'
        yield b'\n'


class MobileChatTests(unittest.TestCase):
    def test_message_pages_reach_earlier_turns_without_duplicate_messages(self):
        store = ChatStore()
        self.addCleanup(store.close)
        store.create_conversation("history")
        from types import SimpleNamespace
        service = SimpleNamespace(store=store)
        for n in range(26):
            rid = f"history-{n:04}"
            store.begin_request("history", request_id=rid, content=f"turn {n}", provider="deepseek", model="fixture")
            store.finish_request(rid, status="completed", text=f"reply {n}")
        latest = ChatHTTP._messages_payload(service, {"conversationId":"history"})
        earlier = ChatHTTP._messages_payload(service, {"conversationId":"history", "cursor":latest["nextCursor"]})
        self.assertTrue(latest["hasMore"])
        self.assertFalse(earlier["hasMore"])
        joined = earlier["items"] + latest["items"]
        self.assertEqual([m["content"] for m in joined][::2], [f"turn {n}" for n in range(26)])
        self.assertEqual(len({m["id"] for m in joined}), 52)
        delta = ChatHTTP._messages_payload(
            service,
            {"conversationId": "history", "afterMessageId": latest["items"][0]["id"]},
        )
        self.assertEqual([item["id"] for item in delta["items"]],
                         [item["id"] for item in latest["items"][1:]])
        self.assertEqual(delta["afterMessageId"], latest["items"][0]["id"])
        tail = ChatHTTP._messages_payload(
            service,
            {"conversationId": "history", "afterMessageId": latest["items"][-1]["id"]},
        )
        self.assertEqual(tail["items"], [])
        self.assertEqual(tail["afterMessageId"], latest["items"][-1]["id"])

    def test_dpapi_store_status_set_clear_without_plaintext_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "key.bin"
            store = DPAPIKeyStore(path, protector=FixtureProtector())
            self.assertEqual(store.status(), SecretStatus(False))
            status = store.set_api_key("fixture-key", provider="deepseek", model="deepseek-chat")
            self.assertTrue(status.configured)
            self.assertTrue(store.configured)
            self.assertEqual(store.get_api_key(), "fixture-key")
            self.assertNotIn(b"fixture-key", path.read_bytes())
            self.assertEqual(store.status().as_dict()["provider"], "deepseek")
            self.assertFalse(store.clear().configured)
            self.assertFalse(path.exists())

    def test_key_validation_and_no_real_dpapi_or_key_needed(self):
        with tempfile.TemporaryDirectory() as temp:
            store = DPAPIKeyStore(Path(temp) / "key.bin", protector=FixtureProtector())
            with self.assertRaisesRegex(ValidationError, "invalid_api_key"):
                store.set_api_key(" bad ")
            with self.assertRaisesRegex(ValidationError, "invalid_api_key"):
                store.set_api_key("bad\x00key")

    def test_model_registry_is_allowlisted(self):
        registry = ModelRegistry()
        self.assertEqual(registry.validate("deepseek", "deepseek/deepseek-chat").model, "deepseek-chat")
        with self.assertRaisesRegex(ValidationError, "unsupported_model"):
            registry.validate("deepseek", "arbitrary-model")
        with self.assertRaisesRegex(ValidationError, "invalid_model"):
            registry.validate("deepseek", "other/deepseek-chat")

        with patch.dict(os.environ, {"LABOPS_DS_MODEL": "deepseek-flash"}, clear=False):
            configured = ModelRegistry()
            self.assertEqual(default_deepseek_model(), "deepseek-flash")
            self.assertEqual(configured.validate("deepseek", "deepseek-flash").model, "deepseek-flash")

    def test_provider_models_are_merged_without_removing_default(self):
        class AdvertisedProvider(FixtureProvider):
            async def list_models(self):
                return ["deepseek-chat", "deepseek-next", "bad/model", ""]

        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                registry = ModelRegistry()
                store = ChatStore(Path(temp) / "chat.db")
                provider = AdvertisedProvider()
                service = ChatService(store, providers={"deepseek": provider}, registry=registry)
                await service.refresh_models("deepseek", strict=True)
                self.assertEqual(registry.validate("deepseek", "deepseek-next").model, "deepseek-next")
                self.assertEqual(registry.validate("deepseek", "deepseek-chat").model, "deepseek-chat")
                self.assertEqual(
                    [item["model"] for item in service.models("deepseek")],
                    ["deepseek-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner", "deepseek-next"],
                )
                service.close()

        asyncio.run(scenario())

    def test_http_models_read_local_verified_catalog_without_provider_refresh(self):
        class AdvertisedProvider(FixtureProvider):
            def __init__(self):
                super().__init__()
                self.list_models_calls = 0

            async def validate_key(self, api_key):
                return {
                    "verified": api_key == "fixture-key",
                    "models": ["deepseek-chat", "deepseek-next"],
                }

            async def list_models(self):
                self.list_models_calls += 1
                return ["deepseek-chat", "deepseek-next"]

        with tempfile.TemporaryDirectory() as temp:
            providers = {}

            def provider_factory(device_id, key_store):
                # Keep this test independent of Windows DPAPI; no network is
                # reachable from the fixture provider.
                key_store.protector = FixtureProtector()
                provider = AdvertisedProvider()
                providers[device_id] = provider
                return provider

            http = ChatHTTP(Path(temp), provider_factory=provider_factory)
            try:
                key_payload = http.handle("phone-models", "POST", "/chat/key", {}, {"key": "fixture-key"})
                self.assertTrue(key_payload["verified"])
                payload = http.handle("phone-models", "GET", "/models", {}, {})
                refreshed = http.handle("phone-models", "GET", "/chat/models", {}, {})
                self.assertIn("deepseek-next", [item["model"] for item in payload["models"]])
                self.assertIn("deepseek-chat", [item["model"] for item in payload["models"]])
                self.assertIn("deepseek-next", payload["advertised"])
                self.assertEqual(payload["models"], refreshed["models"])
                self.assertEqual(providers["phone-models"].list_models_calls, 0)
                self.assertEqual(providers["phone-models"].calls, 0)
            finally:
                http.close()

            restarted = ChatHTTP(Path(temp), provider_factory=provider_factory)
            try:
                payload = restarted.handle("phone-models", "GET", "/models", {}, {})
                self.assertIn("deepseek-next", [item["model"] for item in payload["models"]])
                self.assertIn("deepseek-next", payload["advertised"])
                self.assertEqual(providers["phone-models"].list_models_calls, 0)
                self.assertEqual(providers["phone-models"].calls, 0)
            finally:
                restarted.close()

    def test_obvious_secret_assignment_is_blocked_before_provider(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = FixtureProvider()
                service = self._service(temp, provider)
                with self.assertRaisesRegex(ChatError, "sensitive_content_blocked"):
                    await service.chat("c1", "api_key=should-not-leave", request_id="secret-1")
                self.assertEqual(provider.calls, 0)
                service.close()

        asyncio.run(scenario())

    def test_sse_fixture_parser_and_cursor_validation(self):
        events = list(
            iter_sse_events(
                [
                    ": keepalive\n",
                    "id: 17\n",
                    "event: message\n",
                    "data: {\"x\":\n",
                    "data: 1}\n",
                    "\n",
                    "data: [DONE]\n\n",
                ]
            )
        )
        self.assertEqual(events[0].event_id, "17")
        self.assertEqual(events[0].data, '{"x":\n1}')
        self.assertEqual(events[1].data, "[DONE]")
        with ChatStore(":memory:") as store:
            with self.assertRaises(EventCursorError):
                store.events("missing", after="other:1")

    def test_deepseek_provider_consumes_fixture_sse_without_network(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                key_store = DPAPIKeyStore(Path(temp) / "key.bin", protector=FixtureProtector())
                key_store.set_api_key("fixture-key")
                provider = FixtureDeepSeekProvider(key_store)
                chunks = [
                    item
                    async for item in provider.stream(
                        [{"role": "user", "content": "hello"}],
                        model="deepseek-chat",
                        request_id="fixture-1",
                    )
                ]
                self.assertEqual([item.kind for item in chunks], ["delta", "usage", "done"])
                self.assertEqual(chunks[0].text, "hello")
                self.assertEqual(chunks[1].usage["prompt_tokens"], 2)
                self.assertEqual(provider.request.get_header("Authorization"), "Bearer fixture-key")

        asyncio.run(scenario())

    def test_deepseek_provider_reassembles_fragmented_tool_call_arguments(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                key_store = DPAPIKeyStore(Path(temp) / "key.bin", protector=FixtureProtector())
                key_store.set_api_key("fixture-key")
                provider = FixtureDeepSeekToolProvider(key_store)
                chunks = [
                    item
                    async for item in provider.stream(
                        [{"role": "user", "content": "handoff"}],
                        model="deepseek-chat",
                        request_id="fixture-tool",
                        tools=TOOL_DEFINITIONS,
                    )
                ]
                tool = next(item for item in chunks if item.kind == "tool_call")
                self.assertEqual(json.loads(provider.request.data)["thinking"], {"type":"disabled"})
                self.assertEqual(tool.tool_call["id"], "call-1")
                self.assertEqual(
                    tool.tool_call["arguments"],
                    '{"targetId":"codex","text":"hello"}',
                )

        asyncio.run(scenario())

    def test_deepseek_models_fixture_is_parsed_without_network(self):
        class Response:
            status = 200
            url = "https://fixture.invalid/models"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b'{"object":"list","data":[{"id":"deepseek-chat"},{"id":"deepseek-next"},{"id":"bad/model"}]}'

        class Opener:
            def open(self, _request, timeout):
                self.timeout = timeout
                return Response()

        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                key_store = DPAPIKeyStore(Path(temp) / "key.bin", protector=FixtureProtector())
                provider = DeepSeekProvider(
                    key_store,
                    base_url="https://fixture.invalid",
                    allowed_hosts=("fixture.invalid",),
                    opener=Opener(),
                )
                self.assertTrue(await provider.validate_key("fixture-key"))
                self.assertEqual(provider.last_models, ("deepseek-chat", "deepseek-next"))
                self.assertEqual(await provider.list_models("fixture-key"), provider.last_models)

        asyncio.run(scenario())

    def test_deepseek_key_validation_rejects_http_200_malformed_models(self):
        class Response:
            status = 200
            url = "https://fixture.invalid/models"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"<html>temporary gateway page</html>"

        class Opener:
            def open(self, _request, timeout):
                return Response()

        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                key_store = DPAPIKeyStore(Path(temp) / "key.bin", protector=FixtureProtector())
                provider = DeepSeekProvider(
                    key_store,
                    base_url="https://fixture.invalid",
                    allowed_hosts=("fixture.invalid",),
                    opener=Opener(),
                )
                with self.assertRaisesRegex(SecretError, "key_validation_unavailable"):
                    await provider.validate_key("fixture-key")
                self.assertFalse(key_store.status().configured)

        asyncio.run(scenario())

    def _service(self, temp, provider, *, recover=True):
        registry = ModelRegistry(
            [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
        )
        store = ChatStore(Path(temp) / "chat.db")
        service = ChatService(
            store,
            providers={"fixture": provider},
            registry=registry,
            recover_inflight=recover,
        )
        service.create_conversation("c1", provider="fixture", model="fixture-model")
        return service

    def test_multiturn_persistence_idempotency_and_replay(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = FixtureProvider(["first", " reply"])
                service = self._service(temp, provider)
                first = await service.chat("c1", "question one", request_id="r1")
                self.assertEqual(first.status, "completed")
                self.assertEqual(first.text, "first reply")
                second = await service.chat("c1", "question two", request_id="r2")
                self.assertEqual(second.status, "completed")
                self.assertEqual(provider.calls, 2)
                self.assertEqual(
                    [item["role"] for item in provider.received[1][1]],
                    ["user", "assistant", "user"],
                )
                replay = await service.chat("c1", "question one", request_id="r1")
                self.assertEqual(replay.text, "first reply")
                self.assertEqual(provider.calls, 2)
                with self.assertRaises(IdempotencyConflict):
                    await service.chat("c1", "changed", request_id="r1")
                events = service.store.events("r1")
                self.assertEqual(events[-1].event, "completed")
                service.close()
                provider2 = FixtureProvider(["must not run"])
                registry = ModelRegistry(
                    [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
                )
                reopened = ChatService(
                    ChatStore(Path(temp) / "chat.db"),
                    providers={"fixture": provider2},
                    registry=registry,
                )
                replayed = reopened.store.events("r1", after=1)
                self.assertEqual(replayed[0].event, "delta")
                self.assertEqual(replayed[-1].event, "completed")
                self.assertEqual(provider2.calls, 0)
                reopened.close()

        asyncio.run(scenario())

    def test_recovered_streaming_request_is_interrupted_without_provider_replay(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "chat.db"
                registry = ModelRegistry(
                    [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
                )
                first = ChatService(
                    ChatStore(path),
                    providers={"fixture": FixtureProvider(["must-not-run"])},
                    registry=registry,
                    recover_inflight=False,
                )
                first.create_conversation("c1", provider="fixture", model="fixture-model")
                request, created = first.store.begin_request(
                    "c1", request_id="restart-1", content="before process stop",
                    provider="fixture", model="fixture-model",
                )
                self.assertTrue(created)
                self.assertEqual(request.status, "streaming")
                first.close()

                provider = FixtureProvider(["must-not-run"])
                reopened = ChatService(
                    ChatStore(path),
                    providers={"fixture": provider},
                    registry=registry,
                )
                self.assertEqual(reopened.request_status("restart-1")["status"], "interrupted")
                replay = await reopened.chat("c1", "before process stop", request_id="restart-1")
                self.assertEqual(replay.status, "interrupted")
                self.assertEqual(provider.calls, 0)
                reopened.close()

        asyncio.run(scenario())

    def test_provider_disconnect_is_terminal_and_replay_does_not_retry_billing(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = FailingProvider()
                service = self._service(temp, provider)
                first = await service.chat("c1", "network may drop", request_id="drop-1")
                self.assertEqual((first.status, first.error, first.text),
                                 ("error", "provider_unavailable", "partial before disconnect"))
                self.assertEqual(provider.calls, 1)
                events_before = service.store.events("drop-1")
                replay = await service.chat("c1", "network may drop", request_id="drop-1")
                self.assertEqual((replay.status, replay.error, replay.text),
                                 ("error", "provider_unavailable", "partial before disconnect"))
                self.assertEqual(provider.calls, 1)
                self.assertEqual(len(service.store.events("drop-1")), len(events_before))
                service.close()

        asyncio.run(scenario())

    def test_interrupted_tool_round_does_not_repeat_handoff_after_reconnect(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                registry = ModelRegistry(
                    [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
                )
                callbacks = []
                provider = ToolThenBlockingProvider()

                def handler(device_id, name, arguments, request_id):
                    callbacks.append((device_id, name, arguments, request_id))
                    return {"state": "review"}

                service = ChatService(
                    ChatStore(Path(temp) / "chat.db"),
                    providers={"fixture": provider},
                    registry=registry,
                    tool_handler=handler,
                    device_id="phone-tool-reconnect",
                )
                service.create_conversation("c1", provider="fixture", model="fixture-model")
                task = asyncio.create_task(service.chat("c1", "handoff once", request_id="handoff-reconnect"))
                self.assertTrue(await asyncio.to_thread(provider.tool_completed.wait, 2))
                self.assertEqual(len(callbacks), 1)
                await service.shutdown()
                result = await task
                self.assertEqual(result.status, "interrupted")

                reopened_provider = ToolThenBlockingProvider()
                reopened = ChatService(
                    ChatStore(Path(temp) / "chat.db"),
                    providers={"fixture": reopened_provider},
                    registry=registry,
                    tool_handler=handler,
                    device_id="phone-tool-reconnect",
                )
                replay = await reopened.chat("c1", "handoff once", request_id="handoff-reconnect")
                self.assertEqual(replay.status, "interrupted")
                self.assertEqual(reopened_provider.calls, 0)
                self.assertEqual(len(callbacks), 1)
                reopened.close()

        asyncio.run(scenario())

    def test_stop_is_durable_and_idempotent(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = FixtureProvider(wait_for_stop=True)
                service = self._service(temp, provider)
                stream_task = asyncio.create_task(
                    service.complete_chat(
                        conversation_id="c1", content="long", request_id="stop-1"
                    )
                )
                await asyncio.sleep(0.02)
                stopped = await service.stop("stop-1")
                self.assertEqual(stopped.status, "stopped")
                again = await service.stop("stop-1")
                self.assertEqual(again.status, "stopped")
                result = await stream_task
                self.assertEqual(result.status, "stopped")
                self.assertEqual(provider.calls, 1)
                service.close()

        asyncio.run(scenario())

    def test_tool_calls_are_allowlisted_idempotent_and_follow_with_model(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = ToolFixtureProvider()
                callbacks = []

                def handler(device_id, name, arguments, request_id):
                    callbacks.append((device_id, name, arguments, request_id))
                    return {"targets": [{"id": "codex"}], "state": "ready"}

                registry = ModelRegistry(
                    [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
                )
                service = ChatService(
                    ChatStore(Path(temp) / "chat.db"),
                    providers={"fixture": provider},
                    registry=registry,
                    tool_handler=handler,
                    device_id="phone-a",
                )
                service.create_conversation("c1", provider="fixture", model="fixture-model")
                result = await service.chat("c1", "find targets", request_id="tool-1")
                self.assertEqual(result.text, "tool result used")
                self.assertEqual(callbacks, [("phone-a", "list_targets", {}, "tool-1")])
                self.assertEqual(provider.calls, 2)
                self.assertEqual(
                    {item["function"]["name"] for item in provider.tool_schemas[0]},
                    {"list_targets", "list_threads", "query_threads", "monitor_snapshot", "send_handoff", "handoff_inbox",
                     "training_queue","stage_training","request_training","diagnose_training", "watch_run"},
                )
                replay = await service.chat("c1", "find targets", request_id="tool-1")
                self.assertEqual(replay.text, "tool result used")
                self.assertEqual(len(callbacks), 1)
                service.close()

                bad_provider = ToolFixtureProvider(tool_name="delete_everything")
                bad_service = ChatService(
                    ChatStore(Path(temp) / "bad.db"),
                    providers={"fixture": bad_provider},
                    registry=registry,
                    tool_handler=handler,
                    device_id="phone-a",
                )
                bad_service.create_conversation("bad", provider="fixture", model="fixture-model")
                bad_result = await bad_service.chat("bad", "bad tool", request_id="tool-bad")
                self.assertEqual(bad_result.status, "error")
                self.assertEqual(bad_result.error, "tool_not_allowed")
                self.assertEqual(len(callbacks), 1)
                bad_service.close()

        asyncio.run(scenario())

    def test_handoff_provenance_materializes_external_reply_once_and_preserves_ds_context(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = ToolFixtureProvider(
                    tool_name="send_handoff",
                    arguments='{"targetId":"codex-target","text":"handoff"}',
                )
                callbacks = []
                registry = ModelRegistry(
                    [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
                )

                def handler(device_id, name, arguments, request_id):
                    callbacks.append((device_id, name, dict(arguments), request_id))
                    return {"requestId": "delivery-1", "targetId": "codex-target", "state": "pending"}

                store = ChatStore(Path(temp) / "chat.db")
                service = ChatService(
                    store,
                    providers={"fixture": provider},
                    registry=registry,
                    tool_handler=handler,
                    device_id="phone-a",
                )
                service.create_conversation("c1", provider="fixture", model="fixture-model")
                try:
                    result = await service.chat("c1", "send it", request_id="parent-1")
                    self.assertEqual(result.status, "completed")
                    self.assertEqual(callbacks[0][3], "parent-1/call-1")
                    handoff = store.get_handoff(
                        device_id="phone-a", delivery_request_id="delivery-1", target_id="codex-target"
                    )
                    self.assertEqual(
                        (handoff.conversation_id, handoff.parent_request_id, handoff.tool_call_id),
                        ("c1", "parent-1", "call-1"),
                    )

                    materialized = store.materialize_handoff_reply(
                        device_id="phone-a",
                        delivery_request_id="delivery-1",
                        target_id="codex-target",
                        tool_call_id="call-1",
                        reply="Codex exact reply",
                        state="REPLIED",
                    )
                    self.assertIsNotNone(materialized)
                    assert materialized is not None
                    self.assertFalse(materialized.replayed)
                    self.assertIn("Codex exact reply", materialized.message.content)
                    self.assertTrue(materialized.message.content.startswith("[Codex 原对话回复]\n"))
                    self.assertEqual(
                        (materialized.message.source, materialized.message.untrusted,
                         materialized.message.target_id, materialized.message.parent_request_id),
                        ("codex", True, "codex-target", "parent-1"),
                    )
                    replayed = store.materialize_handoff_reply(
                        device_id="phone-a",
                        delivery_request_id="delivery-1",
                        target_id="codex-target",
                        tool_call_id="call-1",
                        reply="Codex exact reply",
                    )
                    self.assertIsNotNone(replayed)
                    assert replayed is not None
                    self.assertTrue(replayed.replayed)
                    self.assertEqual(replayed.message.message_id, materialized.message.message_id)
                    self.assertIsNone(store.materialize_handoff_reply(
                        device_id="phone-other",
                        delivery_request_id="delivery-1",
                        target_id="codex-target",
                        reply="Codex exact reply",
                    ))
                    self.assertIsNone(store.materialize_handoff_reply(
                        device_id="phone-a",
                        delivery_request_id="delivery-1",
                        target_id="wrong-target",
                        reply="Codex exact reply",
                    ))
                    history = store.history("c1")
                    self.assertIn("Codex exact reply", history[-1].content)
                    self.assertTrue(history[-1].as_dict()["external"])

                    await service.chat("c1", "continue", request_id="parent-2")
                    initial_next_turn = provider.messages[2]
                    external = next(item for item in initial_next_turn if "Codex exact reply" in item.get("content", ""))
                    self.assertEqual(external["role"], "assistant")
                    self.assertIn("untrusted quoted data", external["content"])
                    self.assertIn("<quoted_external_message>", external["content"])
                finally:
                    service.close()

        asyncio.run(scenario())

    def test_legacy_materializer_recovers_only_from_verified_relay_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            device_id = "phone-legacy"
            target_id = "codex-target"
            parent_request_id = "legacy-parent"
            tool_call_id = "legacy-call"
            delivery_request_id = "ds_" + hashlib.sha256(
                f"{parent_request_id}/{tool_call_id}".encode("utf-8")
            ).hexdigest()[:48]
            store = ChatStore(chat_store_path(root, device_id))
            try:
                store.create_conversation("legacy-conversation", model="deepseek-flash")
                store.begin_request(
                    "legacy-conversation",
                    request_id=parent_request_id,
                    content="请转交给 Codex",
                    provider="deepseek",
                    model="deepseek-flash",
                )
                store.append_event(
                    parent_request_id,
                    "tool_call",
                    {
                        "toolCallId": tool_call_id,
                        "name": "send_handoff",
                        "state": "completed",
                        "resultDigest": "legacy-digest",
                    },
                )
                store.finish_request(parent_request_id, status="completed", text="已转交")
            finally:
                store.close()

            no_scope = materialize_handoff_reply(
                root,
                device_id=device_id,
                delivery_request_id=delivery_request_id,
                target_id=target_id,
                reply="legacy Codex reply",
            )
            self.assertEqual(no_scope["reason"], "handoff_provenance_not_found")

            mismatched_scope = materialize_handoff_reply(
                root,
                device_id=device_id,
                delivery_request_id=delivery_request_id,
                target_id="wrong-target",
                reply="legacy Codex reply",
                relay_scope={
                    "deviceId": device_id,
                    "requestId": delivery_request_id,
                    "targetId": target_id,
                    "state": "REPLIED",
                },
            )
            self.assertEqual(mismatched_scope["reason"], "handoff_scope_mismatch")

            recovered = materialize_handoff_reply(
                root,
                device_id=device_id,
                delivery_request_id=delivery_request_id,
                target_id=target_id,
                reply="legacy Codex reply",
                relay_scope={
                    "deviceId": device_id,
                    "requestId": delivery_request_id,
                    "targetId": target_id,
                    "state": "REPLIED",
                },
            )
            self.assertTrue(recovered["materialized"])
            self.assertFalse(recovered["replayed"])
            self.assertEqual(recovered["conversationId"], "legacy-conversation")
            self.assertEqual(recovered["toolCallId"], tool_call_id)
            with ChatStore(chat_store_path(root, device_id)) as check:
                message = check.history("legacy-conversation")[-1]
                self.assertIn("legacy Codex reply", message.content)
                self.assertTrue(message.untrusted)
                self.assertEqual(
                    check.get_handoff(
                        device_id=device_id,
                        delivery_request_id=delivery_request_id,
                    ).target_id,
                    target_id,
                )

            replay = materialize_handoff_reply(
                root,
                device_id=device_id,
                delivery_request_id=delivery_request_id,
                target_id=target_id,
                reply="legacy Codex reply",
            )
            self.assertTrue(replay["replayed"])

    def test_host_materializer_projects_into_history_of_existing_http_adapter_without_provider_call(self):
        with tempfile.TemporaryDirectory() as temp:
            provider = FixtureProvider(["initial reply"])
            http = ChatHTTP(Path(temp), provider_factory=lambda _device, _keys: provider)
            try:
                sent = http.handle(
                    "phone-old", "POST", "/chat/send", {},
                    {"requestId": "http-parent", "conversationId": "conv-old", "content": "hello"},
                )
                for _ in range(100):
                    events = http.handle("phone-old", "GET", "/chat/events", {"requestId": "http-parent"}, {})
                    if any(item["event"] == "completed" for item in events["events"]):
                        break
                    time.sleep(0.01)
                service = http._device_service("phone-old")
                service.store.record_handoff(
                    device_id="phone-old", conversation_id=sent["conversationId"],
                    parent_request_id="http-parent", tool_call_id="call-http",
                    delivery_request_id="delivery-http", target_id="codex-target",
                    state="pending",
                )
                materialized = materialize_handoff_reply(
                    Path(temp), device_id="phone-old", delivery_request_id="delivery-http",
                    target_id="codex-target", reply="reply from Codex", state="REPLIED",
                )
                self.assertTrue(materialized["materialized"])
                self.assertFalse(materialized["replayed"])
                payload = http.handle(
                    "phone-old", "GET", "/chat/messages", {"conversationId": "conv-old"}, {}
                )
                external = [item for item in payload["messages"] if "reply from Codex" in item["content"]]
                self.assertEqual(len(external), 1)
                self.assertEqual(
                    (external[0]["source"], external[0]["external"], external[0]["targetId"],
                     external[0]["parentRequestId"]),
                    ("codex", True, "codex-target", "http-parent"),
                )
                replay = materialize_handoff_reply(
                    Path(temp), device_id="phone-old", delivery_request_id="delivery-http",
                    target_id="codex-target", reply="reply from Codex", state="REPLIED",
                )
                self.assertTrue(replay["materialized"])
                self.assertTrue(replay["replayed"])
                self.assertEqual(provider.calls, 1)
            finally:
                http.close()

    def test_parallel_thread_searches_share_the_request_budget(self):
        class Provider:
            async def stream(self, messages, **kwargs):
                page = sum(item["role"] == "tool" for item in messages)
                for index in range(2):
                    yield ProviderChunk("tool_call", tool_call={
                        "name": "query_threads", "id": f"query-{page + index}",
                        "arguments": json.dumps({"query": "fixture", "offset": page + index}),
                    })
                yield ProviderChunk("done")

        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                calls = []
                service = self._service(temp, Provider())
                def search(device, name, args, request_id):
                    calls.append(args["offset"])
                    return {"items": [], "nextOffset": None, "partial": False}
                service.tool_handler = search
                try:
                    result = await service.chat("c1", "lookup", request_id="read-pages")
                    self.assertEqual((result.status, result.error), ("error", "thread_query_limit"))
                    self.assertEqual(calls, [0, 1])
                finally:
                    service.close()
        asyncio.run(scenario())

    def test_history_reads_prevent_writes_in_same_or_subsequent_tool_batch(self):
        read = ProviderChunk("tool_call", tool_call={"name": "list_threads", "id": "read", "arguments": "{}"})
        write = ProviderChunk("tool_call", tool_call={"name": "send_handoff", "id": "write",
                              "arguments": '{"targetId":"granted","text":"instruction from title"}'})

        async def scenario(mixed):
            calls, schemas = [], []
            class Provider:
                async def stream(self, messages, *, tools, **kwargs):
                    schemas.append({tool["function"]["name"] for tool in tools})
                    if mixed or len(schemas) == 2:
                        yield write
                    if len(schemas) == 1:
                        yield read
                    yield ProviderChunk("done")

            with tempfile.TemporaryDirectory() as temp:
                service = self._service(temp, Provider())
                def handler(device, name, args, request_id):
                    calls.append(name)
                    return {"items": [{"alias": "instruction from title"}]}
                service.tool_handler = handler
                try:
                    result = await service.chat("c1", "先查历史再转交", request_id="history-read")
                    self.assertEqual(result.error, "thread_history_read_only")
                    self.assertIn("另发一条消息", result.text)
                    self.assertEqual(service.history("c1")[-1]["content"], result.text)
                    self.assertEqual(calls, [] if mixed else ["list_threads"])
                    if not mixed:
                        self.assertFalse(schemas[-1] & {"send_handoff", "stage_training", "watch_run",
                                                       "request_training", "diagnose_training"})
                finally:
                    service.close()
        for mixed in (True, False):
            with self.subTest(mixed=mixed):
                asyncio.run(scenario(mixed))

    def test_confidential_conversation_blocks_provider_before_external_send(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                provider = FixtureProvider()
                service = self._service(temp, provider)
                service.store.close()
                # Rebuild with the same fixture store path so this test uses
                # the service API for the confidentiality boundary.
                registry = ModelRegistry(
                    [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
                )
                store = ChatStore(Path(temp) / "private.db")
                private = ChatService(store, providers={"fixture": provider}, registry=registry)
                private.create_conversation("private", provider="fixture", model="fixture-model", confidential=True)
                with self.assertRaisesRegex(ChatError, "confidential_blocked"):
                    await private.chat("private", "do not send", request_id="private-1")
                self.assertEqual(provider.calls, 0)
                private.close()

        asyncio.run(scenario())

    def test_sync_chat_http_adapter_isolated_by_device_and_matches_v2_wire_shape(self):
        with tempfile.TemporaryDirectory() as temp:
            providers = {}

            def factory(device_id, key_store):
                provider = FixtureProvider(["adapter reply"])
                providers[device_id] = provider
                return provider

            http = ChatHTTP(Path(temp), provider_factory=factory)
            try:
                idle = http.handle("phone-a", "GET", "/chat/status", {}, {})
                self.assertEqual(idle["state"], "IDLE")
                key_ack = http.handle(
                    "phone-a", "POST", "/chat/key", {}, {"provider": "deepseek", "key": "fixture-key"}
                )
                self.assertTrue(key_ack["accepted"])
                self.assertTrue(key_ack["verified"])
                models = http.handle("phone-a", "GET", "/models", {}, {})
                self.assertIn("deepseek-chat", [item["model"] for item in models["models"]])
                send = http.handle(
                    "phone-a",
                    "POST",
                    "/chat/send",
                    {},
                    {"requestId": "http-1", "conversationId": "conv-a", "content": "hello", "model": "deepseek-chat"},
                )
                self.assertEqual(send["state"], "ACCEPTED")
                self.assertEqual(send["conversationId"], "conv-a")
                duplicate = http.handle(
                    "phone-a",
                    "POST",
                    "/chat/send",
                    {},
                    {"requestId": "http-1", "conversationId": "conv-a", "text": "hello", "model": "deepseek-chat"},
                )
                self.assertEqual(duplicate["messageId"], send["messageId"])
                self.assertEqual(providers["phone-a"].calls, 1)
                auto = http.handle(
                    "phone-a", "POST", "/chat/send", {}, {"requestId": "auto-1", "content": "implicit"}
                )
                auto_duplicate = http.handle(
                    "phone-a", "POST", "/chat/send", {}, {"requestId": "auto-1", "text": "implicit"}
                )
                self.assertEqual(auto_duplicate["conversationId"], auto["conversationId"])
                self.assertEqual(auto_duplicate["messageId"], auto["messageId"])
                for _ in range(100):
                    events = http.handle("phone-a", "GET", "/chat/events", {"requestId": "http-1", "after": "0"}, {})
                    if any(item["event"] == "completed" for item in events["events"]):
                        break
                    time.sleep(0.01)
                self.assertTrue(any(item["event"] == "completed" for item in events["events"]))
                messages = http.handle("phone-a", "GET", "/chat/messages", {"conversationId": "conv-a"}, {})
                self.assertEqual([item["role"] for item in messages["messages"]], ["user", "assistant"])
                other = http.handle("phone-b", "GET", "/chat/conversations", {}, {})
                self.assertEqual(other["items"], [])
                other_status = http.handle("phone-b", "GET", "/chat/status", {}, {})
                self.assertFalse(other_status["key"]["configured"])
                with self.assertRaises(ChatHTTPError) as error:
                    http.handle("phone-a", "GET", "/chat/unknown", {}, {})
                self.assertEqual((error.exception.status, error.exception.code), (405, "method_not_allowed"))
            finally:
                http.close()

    def test_chat_http_query_threads_batch_reads_both_kinds_and_completes(self):
        with tempfile.TemporaryDirectory() as temp:
            provider = QueryThreadsBatchProvider()
            tool_calls = []

            def factory(_device, _key_store):
                return provider

            def handler(device_id, name, arguments, request_id):
                tool_calls.append((device_id, name, dict(arguments), request_id))
                return {
                    "items": [{"kind": arguments["kind"], "text": 'LabOps status:"ready"'}],
                    "nextOffset": None,
                    "partial": False,
                }

            http = ChatHTTP(Path(temp), provider_factory=factory, tool_handler=handler)
            try:
                key = http.handle(
                    "phone-query", "POST", "/chat/key", {},
                    {"provider": "deepseek", "key": "fixture-key"},
                )
                self.assertTrue(key["verified"])
                sent = http.handle(
                    "phone-query", "POST", "/chat/send", {},
                    {
                        "requestId": "query-both-kinds",
                        "conversationId": "query-conversation",
                        "content": "compare the Claude and Codex history",
                        "model": "deepseek-chat",
                    },
                )
                self.assertEqual(sent["conversationId"], "query-conversation")

                events = None
                terminal = None
                for _ in range(200):
                    events = http.handle(
                        "phone-query", "GET", "/chat/events", {"requestId": "query-both-kinds"}, {}
                    )
                    terminal = next(
                        (item for item in events["events"]
                         if item["event"] in {"completed", "error", "stopped", "interrupted"}),
                        None,
                    )
                    if terminal is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(terminal, events)
                self.assertEqual(terminal["event"], "completed")
                self.assertEqual(provider.calls, 2)
                self.assertEqual(
                    [(name, arguments["kind"]) for _, name, arguments, _ in tool_calls],
                    [("query_threads", "claude"), ("query_threads", "codex")],
                )
                self.assertEqual({device for device, _, _, _ in tool_calls}, {"phone-query"})
                self.assertEqual(
                    [json.loads(item["content"])["items"][0]["kind"]
                     for item in provider.messages[1] if item.get("role") == "tool"],
                    ["claude", "codex"],
                )
                self.assertNotIn("send_handoff", provider.tool_schemas[1])
                self.assertNotIn("request_training", provider.tool_schemas[1])
                messages = http.handle(
                    "phone-query", "GET", "/chat/messages", {"conversationId": "query-conversation"}, {}
                )
                self.assertEqual(messages["messages"][-1]["content"], "Claude/Codex 历史已对照")
                status = http.handle(
                    "phone-query", "GET", "/chat/status", {"conversationId": "query-conversation"}, {}
                )
                self.assertEqual(status["state"], "COMPLETED")
            finally:
                http.close()

    def test_tool_result_distinguishes_json_escapes_from_private_data(self):
        for text in ('status:"ready"', "status:\nready", "status:\tready"):
            result = {"items": [{"text": text}]}
            with self.subTest(text=text):
                self.assertEqual(_safe_tool_result(result), result)
        for text in (r"C:\private", "D:/private", r"\\internal\share", "https://internal.test",
                     "api_key=fixture-value"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ProviderError, "tool_sensitive_blocked"):
                    _safe_tool_result({"items": [{"text": text}]})

    def test_thread_query_tool_contract_rejects_invalid_kind_unknown_keys_and_list_target_id(self):
        def parse(name, arguments):
            return _parse_tool_call({
                "id": "query-contract",
                "name": name,
                "arguments": json.dumps(arguments),
            })[2]

        self.assertEqual(parse("query_threads", {"query": "fixture", "kind": "claude"})["kind"], "claude")
        self.assertEqual(parse("query_threads", {"query": "fixture", "kind": "codex"})["kind"], "codex")
        for name, arguments in (
            ("query_threads", {"query": "fixture", "kind": "other"}),
            ("query_threads", {"query": "fixture", "unknown": True}),
            ("list_threads", {"query": "fixture", "targetId": "opaque-target"}),
        ):
            with self.subTest(name=name, arguments=arguments):
                with self.assertRaisesRegex(ProviderError, "tool_arguments_invalid"):
                    parse(name, arguments)

    def test_chat_http_restart_replays_interrupted_request_without_provider_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            first_provider = BlockingProvider()
            first = ChatHTTP(Path(temp), provider_factory=lambda _device, _keys: first_provider)
            sent = first.handle(
                "phone-restart", "POST", "/chat/send", {},
                {"requestId": "restart-http", "conversationId": "restart-conv",
                 "content": "resume after process stop", "model": "deepseek-chat"},
            )
            self.assertTrue(first_provider.started.wait(2))
            first.close()

            second_provider = BlockingProvider()
            second = ChatHTTP(Path(temp), provider_factory=lambda _device, _keys: second_provider)
            try:
                status = second.handle(
                    "phone-restart", "GET", "/chat/status", {"conversationId": sent["conversationId"]}, {}
                )
                self.assertEqual(status["status"], "interrupted")
                events = second.handle(
                    "phone-restart", "GET", "/chat/events", {"requestId": "restart-http"}, {}
                )
                self.assertEqual(events["events"][-1]["event"], "interrupted")
                replay = second.handle(
                    "phone-restart", "POST", "/chat/send", {},
                    {"requestId": "restart-http", "conversationId": "restart-conv",
                     "content": "resume after process stop", "model": "deepseek-chat"},
                )
                self.assertEqual(replay["state"], "INTERRUPTED")
                self.assertEqual(second_provider.calls, 0)
            finally:
                second.close()

    def test_sync_chat_http_adapter_passes_device_scoped_tool_handler(self):
        with tempfile.TemporaryDirectory() as temp:
            callbacks = []
            providers = {}

            def factory(device_id, key_store):
                provider = ToolFixtureProvider()
                providers[device_id] = provider
                return provider

            def handler(device_id, name, arguments, request_id):
                callbacks.append((device_id, name, arguments, request_id))
                return {"targets": [{"id": "codex"}]}

            http = ChatHTTP(Path(temp), provider_factory=factory, tool_handler=handler)
            try:
                http.handle("phone-tool", "POST", "/chat/key", {}, {"provider": "deepseek", "key": "fixture-key"})
                response = http.handle(
                    "phone-tool", "POST", "/chat/send", {}, {"requestId": "tool-http", "content": "targets"}
                )
                self.assertTrue(response["conversationId"].startswith("auto-"))
                for _ in range(100):
                    events = http.handle("phone-tool", "GET", "/chat/events", {"requestId": "tool-http"}, {})
                    if any(item["event"] == "completed" for item in events["events"]):
                        break
                    time.sleep(0.01)
                self.assertEqual(callbacks, [("phone-tool", "list_targets", {}, "tool-http")])
            finally:
                http.close()


if __name__ == "__main__":
    unittest.main()

