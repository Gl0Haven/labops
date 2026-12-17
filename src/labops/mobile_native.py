"""Host-owned native delivery worker for the durable mobile Relay.

The phone can enqueue a target-scoped Relay item, but it cannot create this
binding or claim the desktop surface.  A local computer operator binds
``deviceId + targetId + repoId + threadId`` in ``mobile-native.json``.  The
single synchronous :meth:`NativeDelivery.pump` worker then atomically claims
one pending Relay item and hands it to an already-authorized connector.
The same pump performs read-only reconciliation for connectors that implement
``status(binding, item)``; Codex maps the existing desktop request/rollout
status back to ``SENT``, ``REPLIED``, ``FAILED`` or ``UNKNOWN`` and preserves
an in-flight ``SENDING`` state without a second send.

Codex uses the existing ``desktop.desktop_send`` IPC path with the fixed
``secretary`` actor.  It never borrows Opus/MCP identity and never falls back
to Codex-app handoff.  Claude has no built-in connector here; without an
operator-supplied authorized connector it remains ``WAITING_LINKED_PEER``.
No connector reads transcript bodies or extracts desktop credentials.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from . import desktop
from .config import home
from .errors import ValidationError
from .mobile_api import ApiError
from .mobile_relay import Relay


NATIVE_CONFIG_VERSION = 1
NATIVE_CONFIG_FILENAME = "mobile-native.json"
_DEVICE_RE = re.compile(r"^[^\x00\x01-\x1f\x7f]{1,128}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_THREAD_RE = re.compile(r"^[^\x00\x01-\x1f\x7f]{1,160}$")
_ERROR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")
_KINDS = frozenset({"codex", "claude"})
_CONNECTORS = frozenset({"codex_desktop", "codex_app", "authorized", "linked_peer"})
_TERMINAL = frozenset({"SENT", "UNKNOWN", "FAILED", "REPLIED", "CANCELLED"})
_RECONCILE_STATES = ("SENT", "UNKNOWN", "SENDING")
_BUSY_CODES = frozenset({"codex_thread_busy", "codex_turn_state_unverified", "codex_send_in_progress"})
_RECEIPT_KEYS = frozenset({
    "state", "phase", "turnId", "turn_id", "requestId", "request_id", "transport",
    "error", "code", "accepted", "replayed",
})


class NativeDeliveryError(Exception):
    """Safe local host error; mobile routes never receive connector details."""

    def __init__(self, code: str, *, status: int = 400, detail: Mapping[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.status = int(status)
        self.detail = dict(detail or {})


class NativeBusy(Exception):
    def __init__(self, code: str = "codex_thread_busy"):
        super().__init__(code)
        self.code = code


class NativeConnector(Protocol):
    """Host-owned callback: ``send(binding, item)`` returns a safe state map.

    ``state`` is one of ``SENT``, ``ACCEPTED``, ``DELIVERED``, ``SENDING``,
    ``BUSY``, ``FAILED`` or ``UNKNOWN``.  An optional ``receipt`` map is
    reduced to the allowlisted scalar metadata before it reaches Relay/mobile
    status.
    """

    def send(self, binding: Mapping[str, Any], item: Mapping[str, Any]) -> Mapping[str, Any]: ...

    # Optional for a connector that can reconcile a previously SENT request;
    # NativeDelivery checks this method without guessing another signature.
    def status(self, binding: Mapping[str, Any], item: Mapping[str, Any]) -> Mapping[str, Any]: ...


def _safe_root(value: str | Path | None) -> Path:
    root = Path(value).expanduser() if value is not None else home() / "mobile-credentials.db.assistant"
    if str(root).startswith(("\\\\", "//")):
        raise NativeDeliveryError("invalid_native_root")
    try:
        if root.is_symlink():
            raise NativeDeliveryError("native_root_reparse_point")
        return root.resolve()
    except (OSError, RuntimeError) as exc:
        raise NativeDeliveryError("invalid_native_root") from exc


def _id(value: Any, *, code: str = "invalid_native_id", pattern: re.Pattern[str] = _ID_RE) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise NativeDeliveryError(code)
    return value


def _text(value: Any, *, code: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise NativeDeliveryError(code)
    return value.strip()


def _safe_receipt(value: Any) -> dict[str, Any]:
    """Keep only bounded, non-path receipt metadata from a connector."""

    if not isinstance(value, Mapping):
        return {"state": "unverified"}
    result: dict[str, Any] = {}
    for key in _RECEIPT_KEYS:
        item = value.get(key)
        if key == "error" and item is not None:
            result[key] = _safe_error(item)
            continue
        if item is None or isinstance(item, (str, int, float, bool)):
            if item is not None and len(str(item)) <= 256:
                result[key] = item
    nested = value.get("receipt")
    if isinstance(nested, Mapping):
        nested_result: dict[str, Any] = {}
        for key in _RECEIPT_KEYS:
            item = nested.get(key)
            if key == "error" and item is not None:
                nested_result[key] = _safe_error(item)
                continue
            if item is not None and isinstance(item, (str, int, float, bool)) and len(str(item)) <= 256:
                nested_result[key] = item
        if nested_result:
            result["receipt"] = nested_result
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 4096:
        return {"state": "unverified"}
    return result


def _safe_error(value: Any) -> str:
    """Turn connector failures into a code, never a free-form secret-bearing message."""

    if isinstance(value, str) and _ERROR_RE.fullmatch(value):
        return value
    return "native_connector_error"


def _validate_binding(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise NativeDeliveryError("invalid_native_binding", status=503)
    device = _text(value.get("deviceId", value.get("device_id")), code="invalid_device_id", maximum=128)
    if _DEVICE_RE.fullmatch(device) is None:
        raise NativeDeliveryError("invalid_device_id")
    target = _id(value.get("targetId", value.get("target_id")), code="invalid_target", pattern=_TARGET_RE)
    repo = _id(value.get("repoId", value.get("repo_id")), code="invalid_repo_id")
    thread = _text(value.get("threadId", value.get("thread_id")), code="invalid_thread", maximum=160)
    if _THREAD_RE.fullmatch(thread) is None:
        raise NativeDeliveryError("invalid_thread")
    kind = value.get("kind")
    connector = value.get("connector", "codex_desktop" if kind == "codex" else "linked_peer")
    if kind not in _KINDS or connector not in _CONNECTORS:
        raise NativeDeliveryError("invalid_native_binding")
    if kind == "codex" and connector == "linked_peer":
        raise NativeDeliveryError("invalid_native_binding")
    allow_thread_read = value.get("allowThreadRead", False)
    if type(allow_thread_read) is not bool:
        raise NativeDeliveryError("invalid_native_binding")
    if connector == "codex_app" and (kind != "codex" or allow_thread_read
                                       or not desktop.UUID_RE.fullmatch(thread) or thread != thread.lower()):
        raise NativeDeliveryError("invalid_native_binding")
    binding = {
        "deviceId": device, "targetId": target, "repoId": repo,
        "threadId": thread, "kind": kind, "connector": connector,
    }
    if allow_thread_read:
        binding["allowThreadRead"] = True
    return binding


class NativeBindingStore:
    """Atomic local config; it contains no tokens or desktop credentials."""

    filename = NATIVE_CONFIG_FILENAME

    def __init__(self, root: str | Path, *, create: bool = False):
        self.root = _safe_root(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / self.filename

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": NATIVE_CONFIG_VERSION, "bindings": []}
        if self.path.is_symlink() or not self.path.is_file():
            raise NativeDeliveryError("native_config_invalid", status=503)
        try:
            with self.path.open("r", encoding="utf-8") as stream:
                value = json.load(stream)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise NativeDeliveryError("native_config_invalid", status=503) from exc
        if not isinstance(value, Mapping) or value.get("version") != NATIVE_CONFIG_VERSION:
            raise NativeDeliveryError("native_config_version_unsupported", status=503)
        raw = value.get("bindings", [])
        if not isinstance(raw, list):
            raise NativeDeliveryError("native_config_invalid", status=503)
        bindings = [_validate_binding(item) for item in raw]
        keys = [(item["deviceId"], item["targetId"]) for item in bindings]
        if len(set(keys)) != len(keys):
            raise NativeDeliveryError("native_config_invalid", status=503)
        return {"version": NATIVE_CONFIG_VERSION, "bindings": bindings}

    def write(self, value: Mapping[str, Any]) -> dict[str, Any]:
        bindings = [_validate_binding(item) for item in value.get("bindings", [])]
        config = {"version": NATIVE_CONFIG_VERSION, "bindings": bindings}
        if len({(item["deviceId"], item["targetId"]) for item in bindings}) != len(bindings):
            raise NativeDeliveryError("native_config_invalid", status=503)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.root, prefix=".mobile-native-", suffix=".tmp", delete=False,
            ) as stream:
                temporary = stream.name
                json.dump(config, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
        except OSError as exc:
            raise NativeDeliveryError("native_config_write_failed", status=503) from exc
        finally:
            if temporary:
                with contextlib.suppress(OSError):
                    Path(temporary).unlink()
        return config

    def bind(self, binding: Mapping[str, Any], *, replace: bool = False) -> dict[str, Any]:
        normalized = _validate_binding(binding)
        config = self.read()
        rows = list(config["bindings"])
        key = (normalized["deviceId"], normalized["targetId"])
        index = next((i for i, row in enumerate(rows)
                      if (row["deviceId"], row["targetId"]) == key), None)
        if index is not None and not replace and rows[index] != normalized:
            raise NativeDeliveryError("native_binding_exists", status=409)
        if index is None:
            rows.append(normalized)
        else:
            rows[index] = normalized
        self.write({"bindings": rows})
        return normalized

    def unbind(self, device_id: str, target_id: str) -> bool:
        device = _text(device_id, code="invalid_device_id", maximum=128)
        target = _id(target_id, code="invalid_target")
        config = self.read()
        rows = [row for row in config["bindings"]
                if (row["deviceId"], row["targetId"]) != (device, target)]
        changed = len(rows) != len(config["bindings"])
        if changed:
            self.write({"bindings": rows})
        return changed


class AppBindingStore(NativeBindingStore):
    # Old gateways must never interpret an app grant as an executable IPC binding.
    filename = "mobile-codex-app.json"


def check_app_claim(conn, row, source):
    from .mobile_app_delivery import authorize_claim
    authorize_claim(conn, row, source)


class CodexDesktopConnector:
    """Host connector around the existing current-user Codex IPC path."""

    def __init__(self, business_path: str | Path, *, codex_connect: Callable | None = None):
        self.business_path = Path(business_path).expanduser()
        self.codex_connect = codex_connect

    def send(self, binding: Mapping[str, Any], item: Mapping[str, Any]) -> Mapping[str, Any]:
        if not self.business_path.is_file():
            raise NativeDeliveryError("business_db_unavailable", status=503)
        conn = sqlite3.connect(str(self.business_path), isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            result = desktop.desktop_send(
                conn,
                kind="codex",
                target=binding["threadId"],
                prompt=item["text"],
                request_id=item["requestId"],
                actor="secretary",
                repo_id=binding["repoId"],
                origin="mobile",
                transport="ipc",
                codex_connect=self.codex_connect,
            )
        except ValidationError as exc:
            detail = getattr(exc, "detail", {})
            # LabOps ValidationError keeps the generic class code
            # ("validation"); its concrete code is the exception message.
            code = str(exc)
            if code in _BUSY_CODES:
                raise NativeBusy(code) from None
            if isinstance(detail, Mapping) and detail.get("state") == "UNKNOWN":
                return {"state": "UNKNOWN", "error": code}
            return {"state": "FAILED", "error": code}
        finally:
            conn.close()
        # desktop_send is idempotent by request_id and returns the durable
        # row when the request already exists.  Preserve that state: turning
        # UNKNOWN/FAILED/SENDING into SENT would make a reconnect look like a
        # second successful send and create ghost turns on the phone.
        if not isinstance(result, Mapping):
            result = {"state": "UNKNOWN", "error": "native_connector_invalid"}
        raw_state = result.get("state")
        state = raw_state.upper() if isinstance(raw_state, str) else "UNKNOWN"
        if state not in {"SENT", "ACCEPTED", "DELIVERED", "SENDING", "FAILED", "UNKNOWN"}:
            state = "UNKNOWN"
        accepted = state in {"SENT", "ACCEPTED", "DELIVERED"}
        output: dict[str, Any] = {
            "state": state,
            "receipt": _safe_receipt({
                "state": state,
                "transport": "codex_ipc",
                "accepted": accepted,
                "replayed": result.get("replayed") if isinstance(result.get("replayed"), bool) else None,
                "error": result.get("error"),
            }),
        }
        if result.get("error") is not None:
            output["error"] = _safe_error(result.get("error"))
        return output

    def status(self, binding: Mapping[str, Any], item: Mapping[str, Any]) -> Mapping[str, Any]:
        """Read only the durable desktop request/rollout for this request ID."""

        if not self.business_path.is_file():
            return {"state": "UNKNOWN", "error": "business_db_unavailable"}
        conn = sqlite3.connect(str(self.business_path), isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            try:
                observed = desktop.desktop_status(
                    conn, request_id=item["requestId"], include_codex_app=False,
                )
            except ValidationError as exc:
                return {"state": "UNKNOWN", "error": _safe_error(str(exc))}
            # secretary_view removes rollout paths, cwd and the full detail
            # object; confidential repositories also suppress the reply.
            return desktop.secretary_view(conn, observed)
        except (OSError, sqlite3.Error) as exc:
            del exc
            return {"state": "UNKNOWN", "error": "desktop_status_unavailable"}
        finally:
            conn.close()


class NativeDelivery:
    """Single host worker for operator-bound native Relay deliveries."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        relay: Relay | None = None,
        business_path: str | Path | None = None,
        connectors: Mapping[str, NativeConnector] | None = None,
        codex_connector: NativeConnector | None = None,
        claude_connector: NativeConnector | None = None,
        device_active: Callable[[str], bool] | None = None,
    ):
        self.root = _safe_root(root)
        self.relay = relay or Relay(self.root)
        self.store = NativeBindingStore(self.root)
        self.app_store = AppBindingStore(self.root)
        self._device_active = device_active
        supplied = dict(connectors or {})
        if codex_connector is not None:
            supplied["codex"] = codex_connector
        if claude_connector is not None:
            supplied["claude"] = claude_connector
        self._connectors = supplied
        self._business_path = Path(business_path).expanduser() if business_path is not None else None
        self._active_claims: dict[tuple[str, str], str] = {}
        self._next_binding = 0
        self._lock = threading.RLock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._active_claims.clear()

    def _ensure_open(self) -> None:
        if self._closed:
            raise NativeDeliveryError("native_unavailable", status=503)

    def bindings(self) -> list[dict[str, Any]]:
        self._ensure_open()
        return self.store.read()["bindings"] + self.app_store.read()["bindings"]

    def bind(
        self,
        device_id: str,
        target_id: str,
        repo_id: str,
        thread_id: str,
        *,
        kind: str = "codex",
        connector: str | None = None,
        replace: bool = False,
        allow_thread_read: bool = False,
    ) -> dict[str, Any]:
        self._ensure_open()
        binding = _validate_binding({
            "deviceId": device_id, "targetId": target_id, "repoId": repo_id,
            "threadId": thread_id, "kind": kind,
            "allowThreadRead": allow_thread_read,
            "connector": connector or ("codex_desktop" if kind == "codex" else "linked_peer"),
        })
        targets = self.relay.targets(binding["deviceId"]).get("items", [])
        matched = next((row for row in targets if row.get("targetId") == binding["targetId"]), None)
        if matched is None:
            raise NativeDeliveryError("target_not_found", status=404)
        if not matched.get("granted"):
            raise NativeDeliveryError("target_not_granted", status=403)
        if matched.get("kind") != binding["kind"] or matched.get("threadId") != binding["threadId"]:
            raise NativeDeliveryError("native_binding_target_mismatch", status=409)
        app = binding["connector"] == "codex_app"
        store, other = (self.app_store, self.store) if app else (self.store, self.app_store)
        if any((item["deviceId"], item["targetId"]) == (device_id, target_id)
               for item in other.read()["bindings"]):
            raise NativeDeliveryError("native_binding_exists", status=409)
        if app:
            from .mobile_app_delivery import validate_host_binding
            validate_host_binding(self._business_path, self.root, binding, self._device_active)
            return store.bind(binding, replace=replace)
        if self._business_path is not None:
            if not self._business_path.is_file():
                raise NativeDeliveryError("business_db_unavailable", status=503)
            try:
                with contextlib.closing(sqlite3.connect(str(self._business_path), isolation_level=None, timeout=5.0)) as conn:
                    row = conn.execute(
                        "SELECT trusted_for_exec FROM repos WHERE repo_id=?", (binding["repoId"],)
                    ).fetchone()
            except sqlite3.Error as exc:
                raise NativeDeliveryError("business_db_unavailable", status=503) from exc
            if row is None:
                raise NativeDeliveryError("repo_not_found", status=404)
            if not bool(row[0]):
                raise NativeDeliveryError("repo_not_trusted_for_exec", status=403)
        return self.store.bind(binding, replace=replace)

    def unbind(self, device_id: str, target_id: str) -> dict[str, Any]:
        self._ensure_open()
        changed = self.store.unbind(device_id, target_id)
        changed = self.app_store.unbind(device_id, target_id) or changed
        self._active_claims.pop((device_id, target_id), None)
        return {"deviceId": device_id, "targetId": target_id, "removed": changed}

    def _connector(self, binding: Mapping[str, Any]) -> NativeConnector | None:
        if binding["connector"] == "codex_app":
            from .mobile_app_delivery import AppConnector
            return AppConnector(self._business_path, self.root)
        custom = self._connectors.get(binding["kind"])
        if custom is None:
            custom = self._connectors.get(binding["connector"])
        if custom is not None:
            return custom
        if binding["kind"] == "codex" and binding["connector"] == "codex_desktop" and self._business_path:
            return CodexDesktopConnector(self._business_path)
        return None

    @staticmethod
    def _waiting(binding: Mapping[str, Any]) -> dict[str, Any]:
        linked_peer = binding["kind"] == "claude" and binding["connector"] == "linked_peer"
        state = "WAITING_LINKED_PEER" if linked_peer else "AWAITING_CONNECTOR"
        next_action = "use_linked_peer" if linked_peer else "bind_authorized_desktop_connector"
        return {
            "deviceId": binding["deviceId"], "targetId": binding["targetId"],
            "requestId": None, "state": state, "source": "mobile",
            "actor": "secretary", "transport": "native", "nextAction": next_action,
        }

    def _reconcile_item(self, binding: Mapping[str, Any], connector: NativeConnector,
                        item: Mapping[str, Any]) -> dict[str, Any] | None:
        status = getattr(connector, "status", None)
        if not callable(status):
            return None
        try:
            observed = status(binding, item)
        except Exception as exc:
            # A status failure is not proof that the send succeeded.  Keep the
            # durable row unchanged and expose only a bounded diagnostic.
            current = self.relay.native_status(binding["deviceId"], item["requestId"])
            if current is None:
                return None
            return self._view(binding, current, replayed=True) | {
                "phase": "status_unavailable",
                "error": _safe_error(type(exc).__name__),
            }
        if not isinstance(observed, Mapping):
            current = self.relay.native_status(binding["deviceId"], item["requestId"])
            if current is None:
                return None
            return self._view(binding, current, replayed=True) | {
                "phase": "status_unavailable",
                "error": "native_connector_invalid",
            }
        phase = str(observed.get("phase", "")).lower()
        raw_state = observed.get("state")
        observed_state = raw_state.upper() if isinstance(raw_state, str) else "UNKNOWN"
        if phase == "interrupted" or observed_state in {"FAILED", "CANCELLED"}:
            outcome = "failed"
            reply = None
        elif phase == "completed":
            outcome = "replied"
            reply = observed.get("reply") if isinstance(observed.get("reply"), str) else ""
        elif phase == "session_gone" or observed_state == "UNKNOWN":
            outcome = "unknown"
            reply = None
        elif observed_state == "SENDING":
            # SENDING is a temporary durable state.  It is not evidence of a
            # successful turn, so leave it alone.  Returning no reconciliation
            # row lets the normal pump return this same request once, instead
            # of emitting duplicate entries for one temporary item.
            return None
        elif observed_state in {"SENT", "ACCEPTED", "DELIVERED"}:
            outcome = "sent"
            reply = None
        else:
            # Unknown or provider-specific states must not be promoted to
            # SENT.  The same request can be checked again on reconnect.
            outcome = "unknown"
            reply = None
        error = observed.get("error")
        saved = self.relay.native_observe(
            binding["deviceId"], item["requestId"], outcome=outcome,
            receipt=_safe_receipt(observed), reply=reply,
            error=_safe_error(error) if error is not None else None,
        )
        return self._view(binding, saved, replayed=True) | {
            key: observed[key] for key in ("phase", "hint", "confidential")
            if key in observed and isinstance(observed[key], (str, bool))
        }

    def _reconcile_binding(self, binding: Mapping[str, Any], limit: int) -> list[dict[str, Any]]:
        connector = self._connector(binding)
        if connector is None or not callable(getattr(connector, "status", None)):
            return []
        key = (binding["deviceId"], binding["targetId"])
        if key in self._active_claims:
            return []
        rows = self.relay.native_items(
            binding["deviceId"], binding["targetId"], states=_RECONCILE_STATES, limit=limit,
        )
        result = []
        for item in rows:
            observed = self._reconcile_item(binding, connector, item)
            if observed is not None:
                result.append(observed)
        return result

    @staticmethod
    def _view(binding: Mapping[str, Any], result: Mapping[str, Any], *, replayed: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "deviceId": binding["deviceId"], "targetId": binding["targetId"],
            "requestId": result.get("requestId"), "state": result.get("state", "UNKNOWN"),
            "source": "mobile", "actor": "secretary", "transport": "native",
        }
        if replayed:
            out["replayed"] = True
        for key in ("error", "receipt", "reply", "updatedAt"):
            if result.get(key) is not None:
                out[key] = result[key]
        if out["state"] == "UNKNOWN":
            out["retrySafe"] = False
        return out

    def _pump_binding(self, binding: Mapping[str, Any], *, request_id=None) -> dict[str, Any] | None:
        connector = self._connector(binding)
        if connector is None:
            return self._waiting(binding)
        key = (binding["deviceId"], binding["targetId"])
        token = self._active_claims.get(key)
        try:
            claim = self.relay.native_claim(binding["deviceId"], binding["targetId"], claim_token=token,
                                            messages_only=binding["connector"] == "codex_app", request_id=request_id)
        except ApiError as exc:
            if exc.code != "target_not_granted":
                raise
            self._active_claims.pop(key, None)
            return None
        item = claim.get("item")
        if item is None:
            return None
        token = claim.get("claimToken")
        if not isinstance(token, str):
            status = self.relay.native_status(binding["deviceId"], item.get("requestId")) or item
            return self._view(binding, status, replayed=True)
        self._active_claims[key] = token
        state = str(item.get("state", "CLAIMED"))
        if state in _TERMINAL:
            self._active_claims.pop(key, None)
            return self._view(binding, self.relay.native_status(binding["deviceId"], item["requestId"]) or item,
                              replayed=True)
        try:
            self.relay.native_transition(binding["deviceId"], item["requestId"], token, "sending")
            sender = getattr(connector, "send", None)
            if not callable(sender):
                if callable(connector):
                    sender = connector
                else:
                    raise NativeDeliveryError("native_connector_invalid", status=503)
            result = sender(binding, item)
            if not isinstance(result, Mapping):
                result = {"state": "UNKNOWN", "error": "native_connector_invalid"}
            raw_state = str(result.get("state", "UNKNOWN")).upper()
            if raw_state in {"ACCEPTED", "DELIVERED", "SENT"}:
                outcome = "sent"
            elif raw_state == "BUSY":
                raise NativeBusy(_safe_error(result.get("error", "codex_thread_busy")))
            elif raw_state == "SENDING":
                outcome = "sending"
            elif raw_state == "FAILED":
                outcome = "failed"
            else:
                outcome = "unknown"
            saved = self.relay.native_transition(
                binding["deviceId"], item["requestId"], token, outcome,
                receipt=_safe_receipt(result),
                error=_safe_error(result.get("error")) if result.get("error") is not None else None,
            )
            self._active_claims.pop(key, None)
            return self._view(binding, saved)
        except NativeBusy as exc:
            saved = self.relay.native_transition(
                binding["deviceId"], item["requestId"], token, "busy", error=exc.code,
            )
            return self._view(binding, saved)
        except NativeDeliveryError as exc:
            saved = self.relay.native_transition(
                binding["deviceId"], item["requestId"], token, "unknown",
                receipt={"state": "unknown", "code": exc.code}, error=exc.code,
            )
            self._active_claims.pop(key, None)
            return self._view(binding, saved)
        except Exception as exc:
            saved = self.relay.native_transition(
                binding["deviceId"], item["requestId"], token, "unknown",
                receipt={"state": "unknown"}, error=type(exc).__name__,
            )
            self._active_claims.pop(key, None)
            return self._view(binding, saved)

    def pump(
        self,
        *,
        limit: int = 8,
        device_id: str | None = None,
        target_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Claim and deliver at most one outstanding item per bound target."""

        self._ensure_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 64:
            raise NativeDeliveryError("invalid_limit")
        if device_id is not None:
            device_id = _text(device_id, code="invalid_device_id", maximum=128)
        if target_id is not None:
            target_id = _id(target_id, code="invalid_target", pattern=_TARGET_RE)
        result: list[dict[str, Any]] = []
        with self._lock:
            bindings = [row for row in self.bindings()
                        if (device_id is None or row["deviceId"] == device_id)
                        and (target_id is None or row["targetId"] == target_id)]
            if not bindings:
                return []
            start = self._next_binding % len(bindings)
            self._next_binding = (start + 1) % len(bindings)
            for binding in bindings[start:] + bindings[:start]:
                if len(result) >= limit:
                    break
                slots = limit - len(result)
                if slots > 1:
                    result.extend(self._reconcile_binding(binding, slots - 1))
                item = self._pump_binding(binding)
                if item is not None:
                    result.append(item)
                elif slots == 1:
                    result.extend(self._reconcile_binding(binding, 1))
        return result

    def status(self, device_id: str, request_id: str) -> dict[str, Any]:
        self._ensure_open()
        device = _text(device_id, code="invalid_device_id", maximum=128)
        request = _text(request_id, code="invalid_request_id", maximum=96)
        result = self.relay.native_status(device, request)
        if result is None:
            raise NativeDeliveryError("request_not_found", status=404)
        target_id = result["targetId"]
        binding = next((row for row in self.bindings()
                        if row["deviceId"] == device and row["targetId"] == target_id), None)
        if binding is None:
            raise NativeDeliveryError("native_binding_not_found", status=404)
        connector = self._connector(binding)
        if result["state"] in _RECONCILE_STATES and connector is not None:
            rows = self.relay.native_items(device, target_id, states=_RECONCILE_STATES, limit=1, request_id=request)
            if rows:
                observed = self._reconcile_item(binding, connector, rows[0])
                if observed is not None:
                    return observed
                result = self.relay.native_status(device, request) or result
        return self._view(binding, result)


def _default_root(value: str | None) -> Path:
    return _safe_root(value) if value else _safe_root(None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m labops.mobile_native")
    parser.add_argument("--root")
    parser.add_argument("--business-db", "--db", dest="business_db")
    commands = parser.add_subparsers(dest="command", required=True)
    bind = commands.add_parser("bind")
    bind.add_argument("--device-id", "--device", dest="device_id", required=True)
    bind.add_argument("--target-id", "--target", dest="target_id", required=True)
    bind.add_argument("--repo-id", "--repo", dest="repo_id", required=True)
    bind.add_argument("--thread-id", "--thread", dest="thread_id", required=True)
    bind.add_argument("--kind", choices=tuple(sorted(_KINDS)), default="codex")
    bind.add_argument("--connector", choices=tuple(sorted(_CONNECTORS)),
                      help="codex_app grants this paired phone access to exchange messages with this exact "
                           "Codex thread via the desktop app sender. The desktop claims each queued handoff.")
    bind.add_argument("--replace", action="store_true")
    bind.add_argument("--allow-thread-read", action="store_true",
                      help="Allow the paired device's DeepSeek assistant to read this thread's visible messages")
    commands.add_parser("list")
    unbind = commands.add_parser("unbind")
    unbind.add_argument("--device-id", required=True)
    unbind.add_argument("--target-id", required=True)
    pump = commands.add_parser("pump")
    pump.add_argument("--device-id")
    pump.add_argument("--target-id")
    pump.add_argument("--limit", type=int, default=8)
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    root = _default_root(args.root)
    business_path = args.business_db
    if business_path is None and args.root is None:
        candidate = home() / "labops.db"
        # Keep fixture/config-only commands usable on a fresh host, while the
        # production pump automatically attaches to the normal LabOps DB when
        # it exists.
        business_path = str(candidate) if candidate.is_file() else None
    worker = NativeDelivery(root, business_path=business_path)
    try:
        if args.command == "bind":
            return {"binding": worker.bind(
                args.device_id, args.target_id, args.repo_id, args.thread_id,
                kind=args.kind, connector=args.connector, replace=args.replace,
                allow_thread_read=args.allow_thread_read,
            )}
        if args.command == "list":
            return {"bindings": worker.bindings()}
        if args.command == "unbind":
            return worker.unbind(args.device_id, args.target_id)
        if args.command == "pump":
            return {"items": worker.pump(limit=args.limit, device_id=args.device_id, target_id=args.target_id)}
        raise NativeDeliveryError("invalid_request")
    finally:
        worker.close()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        print(json.dumps(dispatch(build_parser().parse_args(argv)), ensure_ascii=False, separators=(",", ":")))
        return 0
    except NativeDeliveryError as exc:
        print(json.dumps({"error": exc.code}, ensure_ascii=False, separators=(",", ":")))
        return 1
    except ApiError as exc:
        print(json.dumps({"error": exc.code}, ensure_ascii=False, separators=(",", ":")))
        return 1
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        del exc
        print(json.dumps({"error": "native_unavailable"}, ensure_ascii=False, separators=(",", ":")))
        return 1


__all__ = [
    "NATIVE_CONFIG_VERSION", "NATIVE_CONFIG_FILENAME", "NativeDeliveryError", "NativeBusy",
    "NativeConnector", "NativeBindingStore", "CodexDesktopConnector", "NativeDelivery",
    "build_parser", "dispatch", "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
