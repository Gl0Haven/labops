import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from labops.mobile_chat import (
    ChatService,
    ChatStore,
    ModelRegistry,
    ProviderChunk,
    ProviderSpec,
    READ_ONLY_TOOL_NAMES,
)


class ObservationProvider:
    def __init__(self, *, forged_follow_up: bool, monitor_only: bool = False):
        self.forged_follow_up = forged_follow_up
        self.monitor_only = monitor_only
        self.calls = 0
        self.tool_schemas = []

    async def stream(self, messages, *, model, request_id, stop_event, tools=None):
        del model, request_id, stop_event
        self.calls += 1
        self.tool_schemas.append({tool["function"]["name"] for tool in (tools or ())})
        tool_messages = [item for item in messages if item.get("role") == "tool"]
        if not tool_messages:
            if self.monitor_only or self.forged_follow_up:
                yield ProviderChunk(
                    "tool_call",
                    tool_call={
                        "id": "observe",
                        "name": "monitor_snapshot",
                        "arguments": "{}",
                    },
                )
            else:
                # Put the side effect before the observation to exercise the
                # execution-time preflight rather than provider ordering.
                yield ProviderChunk(
                    "tool_call",
                    tool_call={
                        "id": "write-first",
                        "name": "send_handoff",
                        "arguments": json.dumps({"targetId": "codex", "text": "stop"}),
                    },
                )
                yield ProviderChunk(
                    "tool_call",
                    tool_call={
                        "id": "observe",
                        "name": "monitor_snapshot",
                        "arguments": "{}",
                    },
                )
            yield ProviderChunk("done")
            return
        if (
            self.forged_follow_up
            and any("privateRuns" in item.get("content", "") for item in tool_messages)
            and not any("training_observation_read_only" in item.get("content", "") for item in tool_messages)
        ):
            # Ignore the advertised read-only schema: the server must still
            # prevent this fabricated write call from reaching the handler.
            yield ProviderChunk(
                "tool_call",
                tool_call={
                    "id": "forged-write",
                    "name": "send_handoff",
                    "arguments": json.dumps({"targetId": "codex", "text": "stop"}),
                },
            )
            yield ProviderChunk("done")
            return
        yield ProviderChunk("delta", text="观察结果已返回")
        yield ProviderChunk("done")


class MobileChatObservationTests(unittest.TestCase):
    def _service(self, temp, provider, handler):
        registry = ModelRegistry(
            [ProviderSpec("fixture", ("fixture-model",), "https://fixture.invalid", ("fixture.invalid",))]
        )
        service = ChatService(
            ChatStore(Path(temp) / "chat.db"),
            providers={"fixture": provider},
            registry=registry,
            tool_handler=handler,
        )
        service.create_conversation("c1", provider="fixture", model="fixture-model")
        return service

    @staticmethod
    def _handler(calls):
        def handle(device, name, arguments, request_id):
            del device, arguments, request_id
            calls.append(name)
            if name == "monitor_snapshot":
                return {"privateRuns": [{"runId": "private-run"}], "runs": []}
            return {"ok": True}

        return handle

    def test_mixed_batch_reads_private_snapshot_before_blocking_write(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                calls = []
                provider = ObservationProvider(forged_follow_up=False)
                service = self._service(temp, provider, self._handler(calls))
                try:
                    result = await service.chat("c1", "inspect training", request_id="observe-batch-1")
                    self.assertEqual(result.status, "completed")
                    self.assertEqual(calls, ["monitor_snapshot"])
                    self.assertIn("训练观察模式", result.text)
                    self.assertEqual(provider.tool_schemas[1], set(READ_ONLY_TOOL_NAMES))
                finally:
                    service.close()

        asyncio.run(scenario())

    def test_private_observation_without_write_does_not_add_notice(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                calls = []
                provider = ObservationProvider(forged_follow_up=False, monitor_only=True)
                service = self._service(temp, provider, self._handler(calls))
                try:
                    result = await service.chat("c1", "inspect training", request_id="observe-read-1")
                    self.assertEqual(result.status, "completed")
                    self.assertEqual(calls, ["monitor_snapshot"])
                    self.assertNotIn("训练观察模式", result.text)
                    self.assertNotIn("另发一条明确请求", result.text)
                finally:
                    service.close()

        asyncio.run(scenario())

    def test_private_observation_blocks_forged_write_in_follow_up_round(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                calls = []
                provider = ObservationProvider(forged_follow_up=True)
                service = self._service(temp, provider, self._handler(calls))
                try:
                    result = await service.chat("c1", "inspect training", request_id="observe-follow-up-1")
                    self.assertEqual(result.status, "completed")
                    self.assertEqual(calls, ["monitor_snapshot"])
                    self.assertIn("训练观察模式", result.text)
                    self.assertIn("另发一条明确请求", result.text)
                    self.assertGreaterEqual(len(provider.tool_schemas), 2)
                    self.assertEqual(provider.tool_schemas[1], set(READ_ONLY_TOOL_NAMES))
                    self.assertNotIn("send_handoff", provider.tool_schemas[1])
                finally:
                    service.close()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
