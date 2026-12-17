"""Synchronous mobile-v2 adapter for :mod:`labops.mobile_chat`.

The existing ``mobile.py`` gateway owns pairing, bearer authentication and the
v1 overview.  This module is only the chat route boundary used by that gateway
or by a small HTTP handler around it.  It deliberately has no socket server:
``ChatHTTP.handle`` receives an already authenticated ``device_id`` and
returns JSON-compatible dictionaries.

Each device gets a hashed directory below ``root``.  The hash keeps a phone
identifier out of filesystem paths while making histories and DPAPI key files
independent.  A single asyncio loop/thread owns all ``ChatService`` instances;
the public adapter remains synchronous for the current Python HTTP server.

The optional tool callback is the authorization seam:
``tool_handler(device_id, name, arguments, request_id)``.  The adapter passes
only the three allowlisted functions; the callback must enforce the existing
``targets/grant`` boundary before ``send_handoff`` performs any external
delivery.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .mobile_chat import (
    ChatError,
    ChatService,
    ChatStore,
    DPAPIKeyStore,
    HISTORY_TOOL_NAMES,
    ModelRegistry,
    NotFoundError,
    ProviderError,
    REPLIED_STATES,
    SecretError,
    ValidationError,
    default_deepseek_model,
)


ToolHandler = Callable[[str, str, Mapping[str, Any], str], Any]

__all__ = ["ChatHTTP", "ChatHTTPError", "ToolHandler", "chat_store_path", "materialize_handoff_reply"]


class ChatHTTPError(Exception):
    """Safe route error with an HTTP status and machine-readable code."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = int(status)
        self.code = code

    def as_dict(self) -> dict[str, str]:
        return {"error": self.code}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _default_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "LabOps" / "mobile-chat"


def _device_key(device_id: Any) -> str:
    if device_id is None or device_id == "":
        device_id = "default"
    if not isinstance(device_id, str) or not 1 <= len(device_id) <= 128 or "\x00" in device_id:
        raise ChatHTTPError(400, "invalid_device_id")
    if any(ord(char) < 32 for char in device_id):
        raise ChatHTTPError(400, "invalid_device_id")
    return hashlib.sha256(device_id.encode("utf-8")).hexdigest()


def chat_store_path(root: Path | str, device_id: str) -> Path:
    """Return the durable per-device chat DB path without creating it."""

    return Path(root).expanduser() / "devices" / _device_key(device_id) / "mobile-chat.db"


def _scope_value(scope: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in scope:
            return scope[name]
    return None


def _relay_scope_matches(
    scope: Mapping[str, Any] | None,
    *,
    device_id: str,
    delivery_request_id: str,
    target_id: str,
    state: str,
) -> bool:
    """Check the trusted host's actual Relay row before legacy recovery."""

    if not isinstance(scope, Mapping):
        return False
    if _scope_value(scope, "requestId", "request_id") != delivery_request_id:
        return False
    if _scope_value(scope, "targetId", "target_id") != target_id:
        return False
    scoped_device = _scope_value(scope, "deviceId", "device_id")
    if scoped_device is not None and scoped_device != device_id:
        return False
    scoped_state = _scope_value(scope, "state")
    if scoped_state is not None and (
        not isinstance(scoped_state, str) or scoped_state.lower() not in REPLIED_STATES
    ):
        return False
    return isinstance(state, str) and state.lower() in REPLIED_STATES


def _legacy_handoff_audit(
    root: Path | str,
    device_id: str,
    delivery_request_id: str,
) -> Mapping[str, Any] | None:
    """Read one legacy send-handoff audit without importing it at module load."""

    from .mobile_app_queue import find_send_handoff_provenance

    try:
        result = find_send_handoff_provenance(root, device_id, delivery_request_id)
    except (OSError, TypeError, ValueError):
        return None
    return result if isinstance(result, Mapping) else None


def materialize_handoff_reply(
    root: Path | str,
    *,
    device_id: str,
    delivery_request_id: str,
    target_id: str,
    reply: str,
    state: str = "REPLIED",
    tool_call_id: str | None = None,
    relay_scope: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Materialize one host-confirmed Codex reply into normal chat history.

    The host queue/native poll calls this after it has observed ``REPLIED``.
    Opening the existing SQLite file directly keeps the operation usable even
    when the HTTP adapter instance was created before this code was loaded; it
    also means a missing device history is a harmless no-op.  No provider,
    relay send, or training operation is performed here.  ``relay_scope`` is
    the already-verified Relay row from the trusted host; it is required only
    for legacy provenance recovery and must carry the exact request/target
    tuple.  Without it, a missing provenance row remains a safe no-op.
    """

    if relay_scope is not None and not _relay_scope_matches(
        relay_scope,
        device_id=device_id,
        delivery_request_id=delivery_request_id,
        target_id=target_id,
        state=state,
    ):
        return {
            "materialized": False,
            "replayed": False,
            "reason": "handoff_scope_mismatch",
            "deviceId": device_id,
            "deliveryRequestId": delivery_request_id,
            "targetId": target_id,
        }
    path = chat_store_path(root, device_id)
    if not path.is_file():
        return {
            "materialized": False,
            "replayed": False,
            "reason": "chat_history_not_found",
            "deviceId": device_id,
            "deliveryRequestId": delivery_request_id,
            "targetId": target_id,
        }
    store = ChatStore(path)
    try:
        try:
            store.get_handoff(device_id=device_id, delivery_request_id=delivery_request_id)
        except NotFoundError:
            # Harmony 2.0.x may have created the Relay request before the new
            # callback persisted provenance.  Recovery is allowed only when a
            # trusted host supplies the exact Relay tuple; the audit itself is
            # then resolved against the same device and request id.
            if relay_scope is not None:
                audit = _legacy_handoff_audit(
                    root, device_id, delivery_request_id,
                )
                parent_request_id = (
                    audit.get("chatRequestId", audit.get("parentRequestId"))
                    if audit else None
                )
                recovered_tool_call_id = (
                    audit.get("toolCallId", audit.get("tool_call_id"))
                    if audit else None
                )
                conversation_id = (
                    audit.get("conversationId", audit.get("conversation_id"))
                    if audit else None
                )
                if conversation_id is None and isinstance(parent_request_id, str):
                    try:
                        conversation_id = store.get_request(parent_request_id).conversation_id
                    except NotFoundError:
                        conversation_id = None
                if tool_call_id is not None and tool_call_id != recovered_tool_call_id:
                    return {
                        "materialized": False,
                        "replayed": False,
                        "reason": "handoff_provenance_conflict",
                        "deviceId": device_id,
                        "deliveryRequestId": delivery_request_id,
                        "targetId": target_id,
                    }
                if not all(isinstance(value, str) and value for value in (
                    parent_request_id, recovered_tool_call_id, conversation_id,
                )):
                    return {
                        "materialized": False,
                        "replayed": False,
                        "reason": "handoff_provenance_not_found",
                        "deviceId": device_id,
                        "deliveryRequestId": delivery_request_id,
                        "targetId": target_id,
                    }
                try:
                    store.record_handoff(
                        device_id=device_id,
                        conversation_id=conversation_id,
                        parent_request_id=parent_request_id,
                        tool_call_id=recovered_tool_call_id,
                        delivery_request_id=delivery_request_id,
                        target_id=target_id,
                        state=state,
                    )
                except NotFoundError:
                    return {
                        "materialized": False,
                        "replayed": False,
                        "reason": "handoff_audit_stale",
                        "deviceId": device_id,
                        "deliveryRequestId": delivery_request_id,
                        "targetId": target_id,
                    }
        result = store.materialize_handoff_reply(
            device_id=device_id,
            delivery_request_id=delivery_request_id,
            target_id=target_id,
            reply=reply,
            state=state,
            tool_call_id=tool_call_id,
        )
        if result is None:
            return {
                "materialized": False,
                "replayed": False,
                "reason": "handoff_provenance_not_found",
                "deviceId": device_id,
                "deliveryRequestId": delivery_request_id,
                "targetId": target_id,
            }
        return {
            "materialized": True,
            "replayed": result.replayed,
            "messageId": result.message.message_id,
            "conversationId": result.message.conversation_id,
            "parentRequestId": result.provenance.parent_request_id,
            "toolCallId": result.provenance.tool_call_id,
            "deliveryRequestId": result.provenance.delivery_request_id,
            "targetId": result.provenance.target_id,
            "source": result.provenance.source,
            "untrusted": result.provenance.untrusted,
        }
    finally:
        store.close()


def _implicit_conversation_id(device_id: str, request_id: str) -> str:
    """Stable first-turn conversation when the client omits conversationId."""

    digest = hashlib.sha256(f"{device_id}\x00{request_id}".encode("utf-8")).hexdigest()
    return f"auto-{digest[:48]}"


def _body_text(body: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = body.get(name)
        if value is not None:
            if not isinstance(value, str):
                raise ChatHTTPError(400, "invalid_request")
            return value
    return None


class ChatHTTP:
    """Synchronous route adapter with durable per-device chat services.

    ``provider_factory`` is an optional trusted injection seam for offline
    fixtures and a broker deployment.  Its callback receives
    ``(device_id, key_store)`` and returns a provider accepted by
    :class:`~labops.mobile_chat.ChatService`.
    """

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        provider_factory: Callable[[str, DPAPIKeyStore], Any] | None = None,
        registry: ModelRegistry | None = None,
        service_factory: Callable[[ChatStore, DPAPIKeyStore, str], ChatService] | None = None,
        tool_handler: ToolHandler | None = None,
        handoff_statuses: Callable[[str, list], list[dict[str, str]]] | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > 300:
            raise ValueError("invalid timeout")
        self.root = Path(root).expanduser() if root is not None else _default_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.provider_factory = provider_factory
        self.registry = registry
        self.service_factory = service_factory
        self.tool_handler = tool_handler
        self.handoff_statuses = handoff_statuses
        self.timeout = float(timeout)
        self._services: dict[str, ChatService] = {}
        self._device_ids: dict[str, str] = {}
        self._closed = False
        self._state_lock = threading.RLock()
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run_loop, name="labops-mobile-chat", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=self.timeout):
            raise ChatHTTPError(503, "chat_loop_unavailable")

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def _submit(self, coroutine: Any) -> Any:
        with self._state_lock:
            if self._closed or self._loop is None:
                close = getattr(coroutine, "close", None)
                if callable(close):
                    close()
                raise ChatHTTPError(503, "chat_loop_unavailable")
            future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result(timeout=self.timeout)
        except ChatHTTPError:
            raise
        except TimeoutError as exc:
            future.cancel()
            raise ChatHTTPError(504, "chat_timeout") from exc
        except Exception as exc:
            raise self._map_error(exc) from exc

    def _device_service(self, device_id: str) -> ChatService:
        key = _device_key(device_id)
        service = self._services.get(key)
        if service is not None:
            return service
        device_dir = self.root / "devices" / key
        device_dir.mkdir(parents=True, exist_ok=True)
        key_store = DPAPIKeyStore(device_dir / "mobile-chat-key.bin")
        store = ChatStore(device_dir / "mobile-chat.db")
        if self.service_factory is not None:
            service = self.service_factory(store, key_store, device_id)
            if self.tool_handler is not None:
                service.tool_handler = self.tool_handler
            service.device_id = device_id
        else:
            providers: dict[str, Any] | None = None
            if self.provider_factory is not None:
                providers = {"deepseek": self.provider_factory(device_id, key_store)}
            service = ChatService(
                store,
                key_store=key_store,
                providers=providers,
                registry=self.registry,
                tool_handler=self.tool_handler,
                device_id=device_id,
            )
        self._services[key] = service
        self._device_ids[key] = device_id
        return service

    def materialize_handoff_reply(
        self,
        *,
        device_id: str,
        delivery_request_id: str,
        target_id: str,
        reply: str,
        state: str = "REPLIED",
        tool_call_id: str | None = None,
        relay_scope: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Expose the host receipt projection on an already mounted adapter."""

        return materialize_handoff_reply(
            self.root,
            device_id=device_id,
            delivery_request_id=delivery_request_id,
            target_id=target_id,
            reply=reply,
            state=state,
            tool_call_id=tool_call_id,
            relay_scope=relay_scope,
        )

    @staticmethod
    def _map_error(error: Exception) -> ChatHTTPError:
        if isinstance(error, ChatHTTPError):
            return error
        if isinstance(error, ValidationError):
            return ChatHTTPError(400, error.code)
        if isinstance(error, SecretError):
            if error.code in {"key_not_configured", "key_store_not_configured"}:
                return ChatHTTPError(409, error.code)
            if error.code in {"invalid_api_key", "provider_redirect_blocked"}:
                return ChatHTTPError(400, error.code)
            if error.code == "key_validation_unavailable":
                return ChatHTTPError(503, error.code)
            return ChatHTTPError(503, error.code)
        if isinstance(error, ProviderError):
            if error.code == "provider_not_configured":
                return ChatHTTPError(503, error.code)
            return ChatHTTPError(502, error.code)
        if isinstance(error, ChatError):
            if error.code.endswith("_not_found"):
                return ChatHTTPError(404, error.code)
            if error.code in {"idempotency_conflict", "conversation_exists", "request_terminal"}:
                return ChatHTTPError(409, error.code)
            if error.code == "confidential_blocked":
                return ChatHTTPError(403, error.code)
            if error.code in {"chat_store_unavailable", "async_context_required"}:
                return ChatHTTPError(503, error.code)
            return ChatHTTPError(400, error.code)
        return ChatHTTPError(500, "chat_unavailable")

    def handle(
        self,
        device_id: str | None,
        method: str,
        path: str,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Handle one already-authenticated request synchronously."""

        try:
            return self._submit(self._handle_async(device_id, method, path, params or {}, body))
        except ChatHTTPError:
            raise
        except Exception as exc:
            raise self._map_error(exc) from exc

    @staticmethod
    def _status_payload(service: ChatService, conversation_id: str | None = None) -> dict[str, Any]:
        latest, cursor = service.store.latest_activity(conversation_id)
        status = service.status()
        if latest is None:
            return {
                "state": "IDLE",
                "status": "idle",
                "requestId": "",
                "conversationId": conversation_id or "",
                "partialText": "",
                "cursor": "",
                "model": "",
                "detail": "",
                "updatedAt": _now(),
                "key": status["key"],
                "models": status["models"],
                "source": "server",
            }
        return {
            "state": latest.status.upper(),
            "status": latest.status,
            "requestId": latest.request_id,
            "conversationId": latest.conversation_id,
            "cursor": cursor,
            "partialText": latest.partial_text if latest.status == "streaming" else "",
            "model": latest.model,
            "detail": latest.error_code or "",
            "updatedAt": latest.updated_at,
            "key": status["key"],
            "models": status["models"],
            "source": "server",
        }

    @staticmethod
    def _conversations_payload(service: ChatService) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for conversation in service.list_conversations():
            requests = service.store.list_requests(conversation["conversationId"])
            latest = requests[-1] if requests else None
            state = latest.status.upper() if latest is not None else "READY"
            items.append(
                {
                    "id": conversation["conversationId"],
                    "conversationId": conversation["conversationId"],
                    "title": conversation["title"],
                    "model": conversation["model"],
                    "target": "",
                    "sessionId": "",
                    "state": state,
                    "status": state.lower(),
                    "updatedAt": conversation["updatedAt"],
                    "unreadCount": 0,
                }
            )
        return {"items": items, "conversations": items, "updatedAt": _now(), "source": "server"}

    @staticmethod
    def _messages_payload(service: ChatService, params: Mapping[str, str]) -> dict[str, Any]:
        conversation_id = params.get("conversationId")
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ChatHTTPError(400, "invalid_conversation_id")
        page_size = 50
        before = params.get("cursor") or None
        after = params.get("afterMessageId") or None
        messages = service.store.history(
            conversation_id,
            limit=page_size + 1,
            before=before,
            after=after,
        )
        has_more = len(messages) > page_size
        messages = messages[:page_size] if after is not None else messages[-page_size:]
        items: list[dict[str, Any]] = []
        for item in messages:
            state = "COMPLETE" if item.role == "assistant" else "SENT"
            entry: dict[str, Any] = {
                "id": item.message_id,
                "messageId": item.message_id,
                "conversationId": item.conversation_id,
                "role": item.role,
                "content": item.content,
                "text": item.content,
                "state": state,
                "status": state.lower(),
                "createdAt": item.created_at,
                "source": item.source or "server",
                "cursor": item.message_id,
            }
            if item.request_id is not None:
                entry["requestId"] = item.request_id
            if item.untrusted:
                entry["external"] = True
                entry["untrusted"] = True
            if item.target_id is not None:
                entry["targetId"] = item.target_id
            if item.tool_call_id is not None:
                entry["toolCallId"] = item.tool_call_id
            if item.parent_request_id is not None:
                entry["parentRequestId"] = item.parent_request_id
            items.append(entry)
        next_cursor = (
            items[-1]["cursor"] if after is not None and items and has_more
            else items[0]["cursor"] if after is None and items and has_more
            else ""
        )
        return {
            "conversationId": conversation_id,
            "items": items,
            "messages": items,
            "nextCursor": next_cursor,
            "cursor": next_cursor,
            "afterMessageId": after or "",
            "hasMore": has_more,
            "updatedAt": _now(),
            "source": "server",
        }

    @staticmethod
    def _events_payload(service: ChatService, params: Mapping[str, str]) -> dict[str, Any]:
        request_id = params.get("requestId")
        if not isinstance(request_id, str) or not request_id:
            raise ChatHTTPError(400, "invalid_request_id")
        after = params.get("after") or params.get("cursor")
        events = service.events(request_id, after=after)
        items = [event.as_dict() for event in events]
        next_cursor = items[-1]["id"] if items else (after or "")
        return {
            "requestId": request_id,
            "items": items,
            "events": items,
            "nextCursor": next_cursor,
            "cursor": next_cursor,
            "hasMore": False,
            "updatedAt": _now(),
            "source": "server",
        }

    @staticmethod
    async def _key_payload(service: ChatService, body: Mapping[str, Any]) -> dict[str, Any]:
        provider = body.get("provider", "deepseek")
        if provider != "deepseek":
            raise ChatHTTPError(400, "unsupported_provider")
        key = body.get("key")
        if not isinstance(key, str):
            raise ChatHTTPError(400, "invalid_api_key")
        model = body.get("model")
        if model is not None and not isinstance(model, str):
            raise ChatHTTPError(400, "invalid_model")
        status = await service.configure_api_key(key, provider="deepseek", model=model)
        return {
            "accepted": True,
            "state": "VERIFIED",
            "verified": status.verified,
            "updatedAt": status.updated_at,
            "source": "server",
        }

    async def _handle_async(
        self,
        device_id: str | None,
        method: str,
        path: str,
        params: Mapping[str, str],
        body: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        service = self._device_service(device_id or "default")
        method = method.upper() if isinstance(method, str) else ""
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
            raise ChatHTTPError(400, "invalid_path")
        if not isinstance(params, Mapping):
            raise ChatHTTPError(400, "invalid_query")
        payload: Mapping[str, Any] = body or {}
        if not isinstance(payload, Mapping):
            raise ChatHTTPError(400, "invalid_request")
        if path in {"/models", "/chat/models"} and method == "GET":
            # App open/refresh is a local directory read.  Capability discovery
            # happens only during the explicit key verification flow.
            models = service.models("deepseek")
            advertised = service.model_catalog("deepseek")
            available = [item["model"] for item in models if item["model"] in (advertised or ())]
            return {"items": models, "models": models, "advertised": available,
                    "updatedAt": _now(), "source": "server"}
        if path == "/chat/status" and method == "GET":
            return self._status_payload(service, params.get("conversationId")) | {
                "historyTools": sorted(HISTORY_TOOL_NAMES) if service.tool_handler is not None else [],
            }
        if path == "/chat/conversations" and method == "GET":
            return self._conversations_payload(service)
        if path == "/chat/messages" and method == "GET":
            if self.handoff_statuses is None:
                return self._messages_payload(service, params)
            origins = service.store.conversation_handoffs(service.device_id, params.get("conversationId"))
            statuses = self.handoff_statuses(service.device_id, origins) if origins else []
            return self._messages_payload(service, params) | {"handoffs": statuses}
        if path == "/chat/events" and method == "GET":
            return self._events_payload(service, params)
        if path == "/chat/key" and method == "POST":
            return await self._key_payload(service, payload)
        if path == "/chat/send" and method == "POST":
            request_id = payload.get("requestId")
            if not isinstance(request_id, str) or not request_id:
                raise ChatHTTPError(400, "invalid_request_id")
            content = _body_text(payload, "content", "text")
            if content is None or not content.strip():
                raise ChatHTTPError(400, "invalid_message")
            conversation_id = payload.get("conversationId")
            if conversation_id is None or conversation_id == "":
                conversation_id = _implicit_conversation_id(device_id or "default", request_id)
            if not isinstance(conversation_id, str):
                raise ChatHTTPError(400, "invalid_conversation_id")
            model = payload.get("model")
            if model is not None and not isinstance(model, str):
                raise ChatHTTPError(400, "invalid_model")
            try:
                service.get_conversation(conversation_id)
            except ChatError as exc:
                if exc.code != "conversation_not_found":
                    raise
                service.create_conversation(conversation_id, model=(model or default_deepseek_model()))
            request = await service.start_chat(
                conversation_id,
                content.strip(),
                request_id=request_id,
                model=model or None,
            )
            events = service.events(request.request_id)
            cursor = events[-1].event_id if events else ""
            return {
                "requestId": request.request_id,
                "conversationId": request.conversation_id,
                "messageId": request.user_message_id,
                "state": "ACCEPTED" if request.status == "streaming" else request.status.upper(),
                "cursor": cursor,
                "source": "server",
            }
        if path == "/chat/stop" and method == "POST":
            request_id = payload.get("requestId")
            if not isinstance(request_id, str) or not request_id:
                raise ChatHTTPError(400, "invalid_request_id")
            request = await service.stop(request_id)
            return {"accepted": True, "state": request.status.upper(), "updatedAt": request.updated_at, "source": "server"}
        if path.startswith("/chat/"):
            raise ChatHTTPError(405, "method_not_allowed")
        raise ChatHTTPError(404, "not_found")

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
        if loop is not None and loop.is_running():
            async def shutdown() -> None:
                services = list(self._services.values())
                for service in services:
                    await service.shutdown()
                self._services.clear()

            future = asyncio.run_coroutine_threadsafe(shutdown(), loop)
            try:
                future.result(timeout=self.timeout)
            except Exception:
                future.cancel()
            loop.call_soon_threadsafe(loop.stop)
        self._thread.join(timeout=self.timeout)

    def __enter__(self) -> "ChatHTTP":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

