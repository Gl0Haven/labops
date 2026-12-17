"""Authorized mobile-to-desktop delivery boundaries.

This module is the small composition layer between the mobile assistant and
the existing desktop transports.  It does not implement a new desktop
protocol and it never creates a CLI session:

* :class:`~labops.mobile_relay.Relay` owns the ``device -> target`` grant and
  the relay queue.  A mobile request must resolve a target through
  ``Relay.targets(device_id)`` and the target must be granted before any
  transport is attempted.
* :func:`labops.desktop.desktop_send` owns native Claude/Codex delivery,
  current-user desktop authentication, target ownership discovery, idempotent
  request records, and the ``auto`` -> ``codex_app`` fallback.
* :mod:`labops.codex_delivery` owns the supported Codex app handoff
  ``enqueue/claim/finish`` protocol.  A pending handoff is not reported as a
  delivered message.

The public mobile-facing method is ``MobileDesktop.send_handoff``.  It takes
an opaque ``targetId`` (not a raw thread id), validates the device grant, and
returns a redacted status.  A native connector is an explicit host seam; the
relay database is separate and is never used as a substitute for native
ownership authorization.

The minimum Relay contract used here is:

``targets(owner) -> {"items": [{"targetId", "kind", "threadId", "granted"}]}``

and, for the optional relay transport,
``send(owner, {"targetId", "text", "requestId"}, automatic=False)``.
The real :class:`labops.mobile_relay.Relay` satisfies this contract.  This
keeps the adapter composable with ``AssistantAPI.relay`` without coupling it
to private SQLite queries.

Native access is a separate, explicit contract:
``DesktopConnector.authorize(device_id, target)`` must return a record with
matching ``deviceId``, ``targetId``, ``threadId`` and a non-empty ``repoId``;
only then is ``DesktopConnector.send(device_id, authorized_target, text,
request_id, transport=...)`` called.  A connector may delegate to the
existing desktop/Codex app implementation, but the mobile adapter never
supplies an ``actor`` or ``origin`` on its behalf.

The adapter deliberately does not read Codex/Claude transcript bodies.  Its
desktop status comes from the scoped relay or the explicit connector; the
durable ``desktop_status`` scanner remains an explicit host-side tool for
trusted operators, not a mobile response surface.  The trusted Codex helper
functions below expose the existing handoff rows without making them mobile
routes.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from . import codex_delivery, desktop
from .errors import IdempotencyConflict, ValidationError
from .mobile_api import ApiError
from .mobile_relay import Relay


__all__ = [
    "MobileDesktop",
    "DesktopBridge",
    "MobileDesktopError",
    "DesktopDeliveryError",
    "RelayProtocol",
    "DesktopConnectorProtocol",
    "DesktopConnector",
    "AuthorizedDesktopConnector",
    "enqueue_codex_app",
    "claim_codex_app",
    "finish_codex_app",
]


_DEVICE_RE = re.compile(r"^[^\x00\x01-\x1f\x7f]{1,128}$")
_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_DIRECT_KIND_VALUES = frozenset({"claude", "codex"})
_RELAY_KIND_VALUES = frozenset({"claude", "codex", "gemini", "muse"})
_TRANSPORT_VALUES = frozenset({"auto", "ipc", "codex_app", "relay"})
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?ix)(?:api[ _-]*key|access[ _-]*token|authorization|bearer|password|passwd|"
    r"private[ _-]*key|secret)\s*[:=]\s*[^\s,;]+"
)


class RelayProtocol(Protocol):
    """The intentionally small Relay interface used by this adapter."""

    def targets(self, owner: str) -> Mapping[str, Any]: ...

    def send(self, owner: str, body: Mapping[str, Any], *, automatic: bool = False) -> Mapping[str, Any]: ...

    def deliveries(self, owner: str) -> Mapping[str, Any]: ...


class DesktopConnectorProtocol(Protocol):
    """Explicit host-owned native connector contract.

    ``authorize`` is deliberately part of the connector rather than inferred
    from a mobile target row.  The host implementation must prove the
    ``device + target + thread + repo`` binding before ``send`` is called.
    It may wrap the existing ``desktop.desktop_send``/Codex IPC connector or
    an official Codex app bridge; this module does not invent actor identity.
    """

    def authorize(self, device_id: str, target: Mapping[str, Any]) -> Mapping[str, Any] | None: ...

    def send(
        self,
        device_id: str,
        authorized_target: Mapping[str, Any],
        text: str,
        request_id: str,
        *,
        transport: str,
    ) -> Mapping[str, Any]: ...

    def status(
        self,
        device_id: str,
        authorized_target: Mapping[str, Any],
        request_id: str,
    ) -> Mapping[str, Any]: ...


class DesktopConnector:
    """Callback-backed host connector implementation.

    The callbacks are supplied by the host after it has selected an official
    connector and its own authorization store.  Keeping them in a named
    object makes the AssistantAPI integration explicit and prevents a mobile
    payload from becoming an implicit ``desktop.desktop_send`` call.
    """

    def __init__(
        self,
        authorize: Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None],
        send: Callable[[str, Mapping[str, Any], str, str], Mapping[str, Any]],
        status: Callable[[str, Mapping[str, Any], str], Mapping[str, Any]] | None = None,
    ) -> None:
        if not callable(authorize) or not callable(send) or (status is not None and not callable(status)):
            raise TypeError("invalid desktop connector")
        self._authorize = authorize
        self._send = send
        self._status = status

    def authorize(self, device_id: str, target: Mapping[str, Any]) -> Mapping[str, Any] | None:
        return self._authorize(device_id, target)

    def send(
        self,
        device_id: str,
        authorized_target: Mapping[str, Any],
        text: str,
        request_id: str,
        *,
        transport: str,
    ) -> Mapping[str, Any]:
        # ``transport`` is intentionally passed as a keyword to let the host
        # distinguish native IPC and Codex app paths without actor spoofing.
        return self._send(device_id, authorized_target, text, request_id, transport=transport)

    def status(
        self,
        device_id: str,
        authorized_target: Mapping[str, Any],
        request_id: str,
    ) -> Mapping[str, Any]:
        if self._status is None:
            return {"requestId": request_id, "state": "UNKNOWN"}
        return self._status(device_id, authorized_target, request_id)


AuthorizedDesktopConnector = DesktopConnector


class MobileDesktopError(ApiError):
    """Safe error returned by the adapter boundary."""

    def __init__(self, status: int, code: str, *, detail: Mapping[str, Any] | None = None):
        super().__init__(int(status), str(code))
        self.detail = dict(detail or {})


# A shorter name is useful to host HTTP adapters and keeps compatibility with
# code that calls all mobile v2 adapter errors ``DesktopDeliveryError``.
DesktopDeliveryError = MobileDesktopError


def _safe_id(value: Any, *, code: str, pattern: re.Pattern[str], maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or pattern.fullmatch(value) is None:
        raise MobileDesktopError(400, code)
    return value


def _device_id(value: Any) -> str:
    if not isinstance(value, str) or _DEVICE_RE.fullmatch(value) is None:
        raise MobileDesktopError(400, "invalid_device_id")
    return value


def _request_id(value: Any) -> str:
    # Use the desktop id contract so the same id can be replayed by
    # desktop.desktop_send/codex_delivery without a second normalization.
    if not isinstance(value, str) or desktop.REQUEST_ID_RE.fullmatch(value) is None:
        raise MobileDesktopError(400, "invalid_request_id")
    return value


def _target_id(value: Any) -> str:
    return _safe_id(value, code="invalid_target", pattern=_TARGET_ID_RE, maximum=80)


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MobileDesktopError(400, "invalid_message")
    # Relay's mobile contract is 16k; keep direct desktop delivery within the
    # same bound rather than allowing a route-dependent prompt size.
    if len(value) > 16_000:
        raise MobileDesktopError(400, "message_too_long")
    if _SENSITIVE_ASSIGNMENT_RE.search(value):
        raise MobileDesktopError(403, "sensitive_content_blocked")
    return value.strip()


def _map_error(error: Exception) -> MobileDesktopError:
    if isinstance(error, MobileDesktopError):
        return error
    if isinstance(error, ApiError):
        detail = getattr(error, "detail", {})
        return MobileDesktopError(error.status, error.code, detail=detail)
    if isinstance(error, IdempotencyConflict):
        return MobileDesktopError(409, error.code, detail=getattr(error, "detail", {}))
    if isinstance(error, ValidationError):
        code = error.code
        if code in {"codex_thread_unknown", "request_not_found", "codex_delivery_not_found"}:
            status = 404
        elif code in {"target_not_granted", "target_not_allowed", "desktop_transport_not_allowed"}:
            status = 403
        elif code in {"idempotency_conflict", "conversation_exists"}:
            status = 409
        elif code in {
            "codex_ipc_unavailable",
            "codex_initialize_failed",
            "codex_thread_not_open",
            "codex_start_turn_failed",
            "desktop_db_unavailable",
        }:
            status = 503
        else:
            status = 400
        return MobileDesktopError(status, code, detail=getattr(error, "detail", {}))
    if isinstance(error, (OSError, sqlite3.Error)):
        return MobileDesktopError(503, "desktop_unavailable")
    return MobileDesktopError(500, "desktop_unavailable")


def _safe_delivery_view(result: Mapping[str, Any], *, target_id: str, source: str, transport: str) -> dict[str, Any]:
    """Keep desktop details/paths and claim tokens out of mobile responses."""

    out: dict[str, Any] = {
        "requestId": result.get("requestId", result.get("request_id")),
        "targetId": target_id,
        "state": result.get("state", "UNKNOWN"),
        "source": source,
        "transport": result.get("transport", transport),
    }
    for name in ("replayed", "next_action", "hint", "error"):
        if name in result and result[name] is not None:
            out[name] = result[name]
    if "created_at" in result:
        out["createdAt"] = result["created_at"]
    if "updated_at" in result:
        out["updatedAt"] = result["updated_at"]
    if "createdAt" in result:
        out["createdAt"] = result["createdAt"]
    if "updatedAt" in result:
        out["updatedAt"] = result["updatedAt"]
    # Preserve a stable snake_case view for trusted Python callers while the
    # JSON-facing keys above match MobileV2Client.ets.
    out["request_id"] = out["requestId"]
    return out


class MobileDesktop:
    """Compose mobile grants with existing desktop delivery transports.

    ``relay`` is normally ``AssistantAPI.relay``.  Native delivery requires
    ``desktop_connector``.  The connector is host-owned and must implement
    the authorization proof described by :class:`DesktopConnectorProtocol`;
    the adapter never opens a Codex/Claude process and never accepts a
    mobile-provided actor, origin, or connector identity.
    """

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        relay: RelayProtocol | None = None,
        desktop_connector: DesktopConnectorProtocol | None = None,
    ) -> None:
        self.root = Path(root).expanduser() if root is not None else None
        self.relay: RelayProtocol = relay or (Relay(self.root) if self.root is not None else None)  # type: ignore[assignment]
        if self.relay is None:
            raise ValueError("relay or root is required")
        self.desktop_connector = desktop_connector
        self._request_targets: dict[tuple[str, str], str] = {}
        self._request_inputs: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._request_results: dict[tuple[str, str], dict[str, Any]] = {}
        self._request_routes: dict[tuple[str, str], str] = {}
        self._closed = False

    def close(self) -> None:
        """Release only adapter-owned resources.

        Connections supplied by the host remain host-owned.  The class has no
        worker loop and therefore ``close`` is intentionally idempotent.
        """

        self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise MobileDesktopError(503, "desktop_unavailable")

    def _targets(self, device_id: str) -> list[dict[str, Any]]:
        try:
            response = self.relay.targets(device_id)
        except Exception as exc:
            raise _map_error(exc) from exc
        items = response.get("items", []) if isinstance(response, Mapping) else []
        if not isinstance(items, list):
            raise MobileDesktopError(503, "relay_unavailable")
        normalized: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            view = dict(item)
            if "granted" in view:
                view["granted"] = bool(view["granted"])
            if "allowAuto" in view:
                view["allowAuto"] = bool(view["allowAuto"])
            normalized.append(view)
        return normalized

    def targets(self, device_id: str) -> dict[str, Any]:
        """Return device-scoped target summaries without session contents."""

        self._ensure_open()
        device = _device_id(device_id)
        items = self._targets(device)
        return {"items": items, "targets": items, "source": "relay"}

    list_targets = targets

    def _resolve_target(self, device_id: str, target_id: str) -> dict[str, Any]:
        target = _target_id(target_id)
        for item in self._targets(device_id):
            if item.get("targetId") != target:
                continue
            kind = item.get("kind")
            thread = item.get("threadId")
            if kind not in _RELAY_KIND_VALUES or not isinstance(thread, str) or not thread:
                raise MobileDesktopError(400, "invalid_target")
            if not bool(item.get("granted")):
                raise MobileDesktopError(403, "target_not_granted")
            return {"targetId": target, "kind": kind, "threadId": thread, "allowAuto": item.get("allowAuto") is True}
        raise MobileDesktopError(404, "target_not_found")

    def _authorize_native(self, device_id: str, target: Mapping[str, Any]) -> dict[str, Any] | None:
        connector = self.desktop_connector
        if connector is None:
            return None
        authorize = getattr(connector, "authorize", None)
        if not callable(authorize):
            raise MobileDesktopError(503, "desktop_connector_invalid")
        try:
            result = authorize(device_id, target)
        except Exception as exc:
            raise _map_error(exc) from exc
        if not isinstance(result, Mapping):
            return None
        authorized = dict(result)
        # A connector may use either JSON or Python spellings, but it must
        # return all four binding dimensions.  In particular, a target row or
        # a bare thread ID alone is never sufficient for native access.
        device = authorized.get("deviceId", authorized.get("device_id"))
        target_id = authorized.get("targetId", authorized.get("target_id"))
        thread = authorized.get("threadId", authorized.get("thread_id"))
        repo = authorized.get("repoId", authorized.get("repo_id"))
        if device != device_id or target_id != target.get("targetId") or thread != target.get("threadId"):
            return None
        if not isinstance(repo, str) or not repo.strip():
            return None
        authorized.update({"deviceId": device_id, "targetId": target["targetId"], "threadId": thread,
                           "repoId": repo.strip(), "kind": target.get("kind")})
        return authorized

    @staticmethod
    def _awaiting_connector(device_id: str, target_id: str, request_id: str, transport: str) -> dict[str, Any]:
        return {
            "requestId": request_id,
            "request_id": request_id,
            "targetId": target_id,
            "state": "AWAITING_CONNECTOR",
            "source": "desktop",
            "transport": transport,
            "next_action": "bind_authorized_desktop_connector",
            "hint": "等待宿主绑定已授权的原生桌面 connector；未创建或声称已送达原会话",
            "deviceId": device_id,
        }

    def send_handoff(
        self,
        device_id: str,
        target_id: str,
        text: str,
        request_id: str,
        *,
        transport: str = "auto",
        repo_id: str | None = None,
        automatic: bool = False,
    ) -> dict[str, Any]:
        """Send through an authorized relay, native IPC, or Codex app queue.

        ``transport="relay"`` is the durable target peer queue.  Native
        ``ipc``/``codex_app`` delivery requires the host to inject a connector
        whose ``authorize`` result binds this device, target, thread and repo.
        With no connector, ``auto`` stays on the scoped relay; explicit native
        transports return ``AWAITING_CONNECTOR``.  ``codex_app`` is never
        claimed by this mobile route; a trusted Codex actor consumes it through
        the existing claim/finish protocol.
        """

        self._ensure_open()
        device = _device_id(device_id)
        target = self._resolve_target(device, target_id)
        message = _text(text)
        request = _request_id(request_id)
        if transport not in _TRANSPORT_VALUES:
            raise MobileDesktopError(400, "invalid_desktop_transport")
        if transport != "relay" and target["kind"] not in _DIRECT_KIND_VALUES:
            raise MobileDesktopError(400, "unsupported_target_kind")
        if repo_id is not None and (not isinstance(repo_id, str) or not repo_id.strip()):
            raise MobileDesktopError(400, "invalid_repo_id")
        request_key = (device, request)
        previous = self._request_inputs.get(request_key)
        request_shape = (target["targetId"], message, transport)
        if previous is not None and previous != request_shape:
            raise MobileDesktopError(409, "idempotency_conflict")
        self._request_inputs.setdefault(request_key, request_shape)
        cached = self._request_results.get(request_key)
        if cached is not None and transport != "relay":
            return cached | {"replayed": True}

        # An unbound phone may only enqueue through the device-scoped relay.
        # This is also the safe auto fallback: it never turns a target row into
        # a native permission.
        use_relay = transport == "relay" or (
            transport == "auto" and (self.desktop_connector is None or self._request_routes.get(request_key) == "relay")
        )
        if use_relay:
            body = {"targetId": target["targetId"], "text": message, "requestId": request}
            try:
                result = self.relay.send(device, body, automatic=automatic)
            except Exception as exc:
                raise _map_error(exc) from exc
            self._request_routes[request_key] = "relay"
            return _safe_delivery_view(result, target_id=target["targetId"], source="relay", transport="relay")

        # A native send is only a host connector operation.  No fallback to
        # desktop.desktop_send is allowed here: that function's actor/origin
        # fields identify a trusted local agent and must not be borrowed by a
        # phone request.
        if self.desktop_connector is None:
            self._request_targets[(device, request)] = target["targetId"]
            self._request_routes[request_key] = "awaiting"
            result = self._awaiting_connector(device, target["targetId"], request, transport)
            self._request_results[request_key] = result
            return result
        authorized = self._authorize_native(device, target)
        if authorized is None:
            if transport == "auto":
                body = {"targetId": target["targetId"], "text": message, "requestId": request}
                try:
                    result = self.relay.send(device, body, automatic=automatic)
                except Exception as exc:
                    raise _map_error(exc) from exc
                self._request_routes[request_key] = "relay"
                return _safe_delivery_view(result, target_id=target["targetId"], source="relay", transport="relay")
            raise MobileDesktopError(403, "desktop_target_not_authorized")
        if repo_id is not None and authorized.get("repoId") != repo_id.strip():
            raise MobileDesktopError(403, "desktop_target_not_authorized")
        send = getattr(self.desktop_connector, "send", None)
        if not callable(send):
            raise MobileDesktopError(503, "desktop_connector_invalid")
        try:
            result = send(device, authorized, message, request, transport=transport)
        except Exception as exc:
            raise _map_error(exc) from exc
        if not isinstance(result, Mapping):
            raise MobileDesktopError(503, "desktop_connector_invalid")
        self._request_targets[(device, request)] = target["targetId"]
        self._request_routes[request_key] = "native"
        safe = _safe_delivery_view(result, target_id=target["targetId"], source="desktop", transport=transport)
        self._request_results[request_key] = safe
        return safe

    # ``send`` is intentionally an alias: AssistantAPI integrations tend to
    # call the mobile tool by that shorter name, while the explicit alias is
    # clearer in HTTP route code.
    send = send_handoff

    def _relay_status(self, device_id: str, request_id: str) -> dict[str, Any] | None:
        try:
            response = self.relay.deliveries(device_id)
        except Exception as exc:
            raise _map_error(exc) from exc
        items = response.get("items", []) if isinstance(response, Mapping) else []
        for item in items if isinstance(items, list) else ():
            if isinstance(item, Mapping) and item.get("requestId") == request_id:
                result = dict(item)
                # Keep this route compatible with MobileV2Client while not
                # adding private desktop details.  Relay text is the explicit
                # mobile-originated handoff body, not a session transcript.
                result.update({"source": "relay", "request_id": request_id})
                return result
        return None

    def status(
        self,
        device_id: str,
        request_id: str,
        *,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        """Return device-scoped connector/relay status without scanning transcripts.

        A request target is kept in memory for same-process replay.  After a
        restart callers must provide ``target_id``; guessing a thread ID is
        never accepted as an ownership proof.
        """

        self._ensure_open()
        device = _device_id(device_id)
        request = _request_id(request_id)
        relay_status = self._relay_status(device, request)
        if relay_status is not None:
            return relay_status
        selected_target = target_id or self._request_targets.get((device, request))
        if selected_target is None:
            raise MobileDesktopError(404, "request_not_found")
        target = self._resolve_target(device, selected_target)
        if self.desktop_connector is None:
            return self._awaiting_connector(device, target["targetId"], request, "auto")
        authorized = self._authorize_native(device, target)
        if authorized is None:
            raise MobileDesktopError(403, "desktop_target_not_authorized")
        status = getattr(self.desktop_connector, "status", None)
        if not callable(status):
            return _safe_delivery_view(
                {"requestId": request, "state": "UNKNOWN"},
                target_id=target["targetId"],
                source="desktop",
                transport="auto",
            )
        try:
            result = status(device, authorized, request)
        except MobileDesktopError:
            raise
        except Exception as exc:
            raise _map_error(exc) from exc
        if not isinstance(result, Mapping):
            raise MobileDesktopError(503, "desktop_connector_invalid")
        return _safe_delivery_view(result, target_id=target["targetId"], source="desktop", transport="auto")

    desktop_status = status

    def deliveries(self, device_id: str) -> dict[str, Any]:
        """Return relay queue state for one device; no desktop transcript read."""

        self._ensure_open()
        device = _device_id(device_id)
        try:
            result = self.relay.deliveries(device)
        except Exception as exc:
            raise _map_error(exc) from exc
        items = result.get("items", []) if isinstance(result, Mapping) else []
        return {"items": [dict(item) for item in items if isinstance(item, Mapping)], "source": "relay"}


DesktopBridge = MobileDesktop


def enqueue_codex_app(
    connection: sqlite3.Connection,
    *,
    target: str,
    prompt: str,
    request_id: str,
    repo_id: str | None = None,
    auto_route: bool = False,
) -> dict[str, Any]:
    """Trusted host seam for the existing Codex app handoff protocol."""

    try:
        return codex_delivery.enqueue(
            connection,
            target=target,
            prompt=prompt,
            request_id=request_id,
            repo_id=repo_id,
            auto_route=auto_route,
        )
    except Exception as exc:
        raise _map_error(exc) from exc


def claim_codex_app(
    connection: sqlite3.Connection,
    *,
    request_id: str,
    target: str,
) -> dict[str, Any]:
    """Trusted Codex-side consumer seam; mobile routes must not call it."""

    try:
        return codex_delivery.claim(connection, request_id=request_id, target=target)
    except Exception as exc:
        raise _map_error(exc) from exc


def finish_codex_app(
    connection: sqlite3.Connection,
    *,
    request_id: str,
    claim_token: str,
    outcome: str,
) -> dict[str, Any]:
    """Finish a claimed Codex app handoff with the existing state machine."""

    try:
        return codex_delivery.finish(
            connection,
            request_id=request_id,
            claim_token=claim_token,
            outcome=outcome,
        )
    except Exception as exc:
        raise _map_error(exc) from exc

