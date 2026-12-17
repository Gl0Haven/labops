"""Explicitly enabled Huawei Push Kit notifications for the mobile client.

The module is intentionally independent from :mod:`labops.mobile` and from the
HTTP server.  It has one small integration boundary:

``PushNotifications(root).status/register/dispatch``.

Importing the module never reads a key, creates a database, or opens a socket.
The Huawei transport is created only when the caller explicitly enables the
feature and points ``LABOPS_HUAWEI_PUSH_SERVICE_ACCOUNT_FILE`` at a key file.
The service account file is read only at construction time and the push token
is protected with Windows CurrentUser DPAPI before it is stored.

Huawei's current HarmonyOS NEXT REST API uses a V3 URL and a JWT signed with
RSASSA-PSS/SHA-256 (``PS256``).  The small RSA/PSS implementation below keeps
the base package dependency-free; no OAuth or legacy V1/V2 request is used.

The request and response fields were checked against the official V103 pages:
``push-jwt-token``, ``push-send-alert`` and
``push-scenariozed-api-response`` on developer.huawei.com.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from .mobile_api import ApiError


__all__ = [
    "HuaweiPushTransport",
    "PushNotifications",
    "PushTransport",
    "DPAPIProtector",
    "PushError",
    "build_huawei_jwt",
    "PUSH_ENABLED_ENV",
    "PUSH_SERVICE_ACCOUNT_ENV",
    "PUSH_PROJECT_ENV",
    "PUSH_DEEP_LINK_ACTION",
    "PUSH_DEEP_LINK_URI",
    "PUSH_DEEP_LINK_DATA_KEY",
]


PUSH_ENABLED_ENV = "LABOPS_HUAWEI_PUSH_ENABLED"
PUSH_SERVICE_ACCOUNT_ENV = "LABOPS_HUAWEI_PUSH_SERVICE_ACCOUNT_FILE"
PUSH_PROJECT_ENV = "LABOPS_HUAWEI_PUSH_PROJECT_ID"
PUSH_DB_FILENAME = "push.sqlite3"
PUSH_JWT_AUDIENCE = "https://oauth-login.cloud.huawei.com/oauth2/v3/token"
PUSH_API_BASE = "https://push-api.cloud.huawei.com/v3"
PUSH_DEEP_LINK_ACTION = "com.labops.companion.OPEN_INBOX"
PUSH_DEEP_LINK_URI = "labops://inbox/deep-link"
PUSH_DEEP_LINK_DATA_KEY = "labopsInboxOpaque"
PUSH_DEEP_LINK_TTL_SECONDS = 24 * 60 * 60
PUSH_GENERIC_TITLE = "Labops"
PUSH_GENERIC_BODY = "打开 LabOps 收件箱查看"

_DEVICE_RE = re.compile(r"^[^\x00\r\n\t]{1,256}$")
_NOTICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DEEP_LINK_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_PROJECT_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_KEY_ID_RE = re.compile(r"^[^\x00\r\n]{1,256}$")
_TOKEN_MAX = 4096
_TITLE_MAX = 120
_BODY_MAX = 1024
_SENSITIVE_TEXT_RE = re.compile(
    r"(?ix)(?:\b(?:run[_ -]?id|prompt|push[_ -]?token|access[_ -]?token|api[_ -]?key|"
    r"secret|password|passwd|private[_ -]?key|authorization|bearer|device[_ -]?id|"
    r"repo(?:sitory)?|file[_ -]?path|personal|email|phone)\b|"
    r"手机号|个人|隐私|机密|私密)"
)
_URL_OR_PATH_RE = re.compile(r"(?ix)(?:https?://|[a-z]:[\\/]|\\\\|[\w.+-]+@[\w.-]+\.[a-z]{2,})")


class PushError(Exception):
    """Expected local push error with a safe public code."""

    def __init__(self, code: str, *, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status

    def as_dict(self) -> dict[str, str]:
        return {"error": self.code}


class PushTransport(Protocol):
    """Injected transport seam used by the service and by offline tests."""

    def send(self, *, token: str, title: str, body: str) -> Mapping[str, Any]: ...


def _api_error(code: str, status: int = 400) -> ApiError:
    return ApiError(status, code)


def _now_seconds(clock: Callable[[], Any]) -> float:
    value = clock()
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PushError("invalid_clock", status=500) from exc
    if not result == result or result in (float("inf"), float("-inf")):
        raise PushError("invalid_clock", status=500)
    return result


def _iso(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_device(value: Any) -> str:
    if not isinstance(value, str) or not _DEVICE_RE.fullmatch(value):
        raise _api_error("invalid_device")
    return value


def _device_hash(value: str) -> str:
    # The database never contains the caller's device identifier.
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_token(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _TOKEN_MAX:
        raise _api_error("invalid_push_token")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise _api_error("invalid_push_token")
    return value


def _validate_text(value: Any, *, kind: str, limit: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise _api_error(f"invalid_notice_{kind}")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise _api_error(f"invalid_notice_{kind}")
    if _SENSITIVE_TEXT_RE.search(value) or _URL_OR_PATH_RE.search(value):
        raise _api_error("sensitive_notice_blocked", 400)
    return value


def _validate_notice(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _api_error("invalid_notice")
    allowed = {"noticeId", "id", "title", "body", "read", "readAt", "revoked", "revokedAt"}
    if set(value) - allowed:
        raise _api_error("invalid_notice_fields")
    notice_id = value.get("noticeId", value.get("id"))
    if not isinstance(notice_id, str) or _NOTICE_ID_RE.fullmatch(notice_id) is None:
        raise _api_error("invalid_notice_id")
    title = _validate_text(value.get("title"), kind="title", limit=_TITLE_MAX)
    body = _validate_text(value.get("body"), kind="body", limit=_BODY_MAX)
    for key in ("read", "revoked"):
        if key in value and type(value[key]) is not bool:
            raise _api_error(f"invalid_notice_{key}")
    for key in ("readAt", "revokedAt"):
        if key in value and value[key] is not None and not isinstance(value[key], str):
            raise _api_error(f"invalid_notice_{key}")
    return {
        "noticeId": notice_id,
        "title": title,
        "body": body,
        "read": bool(value.get("read", False) or value.get("readAt")),
        "revoked": bool(value.get("revoked", False) or value.get("revokedAt")),
        "payloadHash": _hash(_json_bytes({"noticeId": notice_id, "title": title, "body": body}).decode()),
    }


def _active_devices(active: Any) -> list[str]:
    if active is None:
        return []
    if isinstance(active, Mapping):
        values = [key for key, enabled in active.items() if enabled]
    elif isinstance(active, (str, bytes, bytearray)):
        raise _api_error("invalid_active_devices")
    else:
        try:
            values = list(active)
        except TypeError as exc:
            raise _api_error("invalid_active_devices") from exc
    if len(values) > 256:
        raise _api_error("too_many_active_devices")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        item = _validate_device(value)
        if item not in seen:
            result.append(item)
            seen.add(item)
    return result


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data: bytes) -> tuple[_DATA_BLOB, Any]:
    raw = ctypes.create_string_buffer(data)
    return _DATA_BLOB(len(data), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte))), raw


def _blob_bytes(value: _DATA_BLOB) -> bytes:
    if not value.cbData or not value.pbData:
        return b""
    return ctypes.string_at(value.pbData, value.cbData)


class DPAPIProtector:
    """Windows CurrentUser DPAPI with per-device optional entropy."""

    def protect(self, data: bytes, *, entropy: bytes = b"") -> bytes:
        return self._call(data, entropy=entropy, decrypt=False)

    def unprotect(self, data: bytes, *, entropy: bytes = b"") -> bytes:
        return self._call(data, entropy=entropy, decrypt=True)

    def _call(self, data: bytes, *, entropy: bytes, decrypt: bool) -> bytes:
        if os.name != "nt":
            raise PushError("dpapi_unavailable", status=503)
        if not isinstance(data, (bytes, bytearray)) or not isinstance(entropy, (bytes, bytearray)):
            raise PushError("dpapi_failed", status=500)
        try:
            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            source, source_raw = _blob(bytes(data))
            entropy_blob, entropy_raw = _blob(bytes(entropy)) if entropy else (None, None)
            result = _DATA_BLOB()
            _ = (source_raw, entropy_raw)
            flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
            if decrypt:
                function = crypt32.CryptUnprotectData
                function.argtypes = [
                    ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(ctypes.c_wchar_p),
                    ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_uint32, ctypes.POINTER(_DATA_BLOB),
                ]
                function.restype = ctypes.c_bool
                description = ctypes.c_wchar_p()
                ok = function(ctypes.byref(source), ctypes.byref(description),
                              ctypes.byref(entropy_blob) if entropy_blob else None,
                              None, None, flags, ctypes.byref(result))
                if not ok:
                    raise PushError("dpapi_failed", status=500)
                try:
                    return _blob_bytes(result)
                finally:
                    kernel32.LocalFree(result.pbData)
                    if description:
                        kernel32.LocalFree(description)
            function = crypt32.CryptProtectData
            function.argtypes = [
                ctypes.POINTER(_DATA_BLOB), ctypes.c_wchar_p, ctypes.POINTER(_DATA_BLOB),
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DATA_BLOB),
            ]
            function.restype = ctypes.c_bool
            ok = function(ctypes.byref(source), "LabOps mobile push token",
                          ctypes.byref(entropy_blob) if entropy_blob else None,
                          None, None, flags, ctypes.byref(result))
            if not ok:
                raise PushError("dpapi_failed", status=500)
            try:
                return _blob_bytes(result)
            finally:
                kernel32.LocalFree(result.pbData)
        except PushError:
            raise
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            raise PushError("dpapi_failed", status=500) from exc


# ----- Minimal DER/RSA-PSS support for Huawei's PS256 JWT -----------------


def _der_item(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset + 2 > len(data):
        raise PushError("invalid_service_account", status=503)
    tag = data[offset]
    length_byte = data[offset + 1]
    offset += 2
    if length_byte & 0x80:
        count = length_byte & 0x7F
        if count == 0 or count > 4 or offset + count > len(data):
            raise PushError("invalid_service_account", status=503)
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    else:
        length = length_byte
    end = offset + length
    if end > len(data):
        raise PushError("invalid_service_account", status=503)
    return tag, data[offset:end], end


def _der_items(data: bytes) -> list[tuple[int, bytes]]:
    result: list[tuple[int, bytes]] = []
    offset = 0
    while offset < len(data):
        tag, value, offset = _der_item(data, offset)
        result.append((tag, value))
    return result


def _der_int(value: bytes) -> int:
    if not value or value[0] & 0x80:
        # A positive INTEGER may contain one leading zero byte.
        if not value or value[0] != 0:
            raise PushError("invalid_service_account", status=503)
    result = int.from_bytes(value, "big", signed=False)
    if result <= 0:
        raise PushError("invalid_service_account", status=503)
    return result


def _rsa_private_numbers(pem: str) -> tuple[int, int]:
    if not isinstance(pem, str):
        raise PushError("invalid_service_account", status=503)
    match = re.search(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----(.*?)-----END \1-----", pem, re.S)
    if not match:
        raise PushError("invalid_service_account", status=503)
    try:
        encoded = re.sub(r"\s+", "", match.group(2))
        der = base64.b64decode(encoded, validate=True)
        tag, outer, end = _der_item(der, 0)
        if tag != 0x30 or end != len(der):
            raise ValueError
        items = _der_items(outer)
        if len(items) >= 3 and items[0][0] == 0x02 and items[1][0] == 0x30 and items[2][0] == 0x04:
            inner_tag, inner, inner_end = _der_item(items[2][1], 0)
            if inner_tag != 0x30 or inner_end != len(items[2][1]):
                raise ValueError
            items = _der_items(inner)
        if len(items) < 4 or any(tag != 0x02 for tag, _ in items[:4]):
            raise ValueError
        # PKCS#1 RSAPrivateKey: version, n, e, d, ...
        modulus = _der_int(items[1][1])
        private_exponent = _der_int(items[3][1])
        if modulus.bit_length() < 1024:
            raise ValueError
        return modulus, private_exponent
    except (ValueError, TypeError, base64.binascii.Error) as exc:
        raise PushError("invalid_service_account", status=503) from exc


def _mgf1(seed: bytes, length: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < length:
        output.extend(hashlib.sha256(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(output[:length])


def _rsa_pss_sha256(message: bytes, modulus: int, private_exponent: int) -> bytes:
    modulus_bits = modulus.bit_length()
    em_bits = modulus_bits - 1
    em_len = (em_bits + 7) // 8
    salt_length = 32
    if em_len < 32 + salt_length + 2:
        raise PushError("invalid_service_account", status=503)
    digest = hashlib.sha256(message).digest()
    salt = secrets.token_bytes(salt_length)
    hashed = hashlib.sha256(b"\x00" * 8 + digest + salt).digest()
    padding = b"\x00" * (em_len - salt_length - 32 - 2)
    data_block = bytearray(padding + b"\x01" + salt)
    mask = _mgf1(hashed, em_len - 32 - 1)
    for index, value in enumerate(mask):
        data_block[index] ^= value
    data_block[0] &= 0xFF >> (8 * em_len - em_bits)
    encoded = bytes(data_block) + hashed + b"\xbc"
    signature = pow(int.from_bytes(encoded, "big"), private_exponent, modulus)
    return signature.to_bytes((modulus_bits + 7) // 8, "big")


def build_huawei_jwt(service_account: Mapping[str, Any], *, now: int | float | None = None) -> str:
    """Create Huawei's PS256 service-account JWT without network access."""

    if not isinstance(service_account, Mapping):
        raise PushError("invalid_service_account", status=503)
    key_id = service_account.get("key_id")
    subject = service_account.get("sub_account")
    private_key = service_account.get("private_key")
    if not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None:
        raise PushError("invalid_service_account", status=503)
    if not isinstance(subject, str) or not 1 <= len(subject) <= 256 or "\x00" in subject:
        raise PushError("invalid_service_account", status=503)
    current = int(time.time() if now is None else now)
    if current < 0:
        raise PushError("invalid_service_account", status=503)
    header = {"alg": "PS256", "kid": key_id, "typ": "JWT"}
    payload = {"aud": PUSH_JWT_AUDIENCE, "iss": subject, "exp": current + 3600, "iat": current}
    encoded_header = _b64(_json_bytes(header))
    encoded_payload = _b64(_json_bytes(payload))
    modulus, private_exponent = _rsa_private_numbers(private_key)
    signature = _rsa_pss_sha256(f"{encoded_header}.{encoded_payload}".encode("ascii"), modulus, private_exponent)
    return f"{encoded_header}.{encoded_payload}.{_b64(signature)}"


def _load_service_account(path_value: str, project_override: str | None = None) -> tuple[dict[str, Any], str]:
    if not isinstance(path_value, str) or not path_value.strip():
        raise PushError("push_not_configured", status=503)
    path = Path(path_value)
    try:
        if not path.is_file():
            raise PushError("push_not_configured", status=503)
        # Explicitly read-only.  No agconnect/default credential discovery.
        with path.open("r", encoding="utf-8") as stream:
            account = json.load(stream)
    except PushError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PushError("invalid_service_account", status=503) from exc
    if not isinstance(account, dict):
        raise PushError("invalid_service_account", status=503)
    project = project_override or account.get("project_id")
    if not isinstance(project, str) or _PROJECT_RE.fullmatch(project) is None:
        raise PushError("invalid_service_account", status=503)
    if project_override and account.get("project_id") not in (None, project_override):
        raise PushError("project_mismatch", status=503)
    # Validate all fields needed before constructing the transport, but do not
    # copy unknown fields into responses or persistent state.
    for field in ("key_id", "sub_account", "private_key"):
        if field not in account:
            raise PushError("invalid_service_account", status=503)
    _rsa_private_numbers(account["private_key"])
    return account, project


class HuaweiPushTransport:
    """Synchronous standard-library Huawei V3 transport.

    Construction validates only in-memory configuration.  ``send`` is the
    sole method that opens a network connection, so a caller can safely create
    the service in an HTTP process without a background request on import.
    """

    def __init__(
        self,
        service_account: Mapping[str, Any],
        project_id: str | None = None,
        *,
        opener: Callable[..., Any] | None = None,
        clock: Callable[[], Any] | None = None,
        timeout: float = 15.0,
    ) -> None:
        if not isinstance(service_account, Mapping):
            raise PushError("invalid_service_account", status=503)
        project = project_id or service_account.get("project_id")
        if not isinstance(project, str) or _PROJECT_RE.fullmatch(project) is None:
            raise PushError("invalid_service_account", status=503)
        self.service_account = dict(service_account)
        self.project_id = project
        self.opener = opener or urllib.request.urlopen
        self.clock = clock or time.time
        self.timeout = timeout

    @property
    def endpoint(self) -> str:
        return f"{PUSH_API_BASE}/{self.project_id}/messages:send"

    def send(self, *, token: str, title: str, body: str) -> Mapping[str, Any]:
        # Keep the original three-argument transport contract intact.  The
        # dispatcher uses ``send_deep_link`` when available; direct callers
        # and old fixtures continue to receive the legacy action-only shape.
        return self._send(token=token, title=title, body=body, deep_link=None)

    def send_deep_link(self, *, token: str, title: str, body: str, deep_link: str) -> Mapping[str, Any]:
        if not isinstance(deep_link, str) or _DEEP_LINK_RE.fullmatch(deep_link) is None:
            return {"accepted": False, "code": "invalid_deep_link"}
        return self._send(token=token, title=title, body=body, deep_link=deep_link)

    def _send(self, *, token: str, title: str, body: str, deep_link: str | None) -> Mapping[str, Any]:
        jwt = build_huawei_jwt(self.service_account, now=int(_now_seconds(self.clock)))
        click_action: dict[str, Any] = {
            "actionType": 1,
            "action": PUSH_DEEP_LINK_ACTION,
        }
        if deep_link is not None:
            # The action is already registered by the current Harmony app.
            # URI is included for Huawei's standard action/URI contract; when
            # both are present Huawei resolves the action first.
            click_action["uri"] = PUSH_DEEP_LINK_URI
            click_action["data"] = {PUSH_DEEP_LINK_DATA_KEY: deep_link}
        payload = {
            "payload": {
                "notification": {
                    "category": "MARKETING",
                    "title": title,
                    "body": body,
                    "clickAction": click_action,
                    "foregroundShow": True,
                }
            },
            "target": {"token": [token]},
            "pushOptions": {"ttl": 86400},
        }
        request = urllib.request.Request(
            self.endpoint,
            data=_json_bytes(payload),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {jwt}",
                "push-type": "0",
            },
            method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                raw = response.read(128 * 1024)
            decoded = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Do not copy Huawei's response body into the local inbox/log.
            return {"accepted": False, "code": str(exc.code)}
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return {"accepted": False, "code": "transport_error"}
        if not isinstance(decoded, Mapping):
            return {"accepted": False, "code": "invalid_response"}
        code = str(decoded.get("code", ""))
        request_id = decoded.get("requestId")
        if not isinstance(request_id, str) or len(request_id) > 160 or "\x00" in request_id:
            request_id = None
        return {
            "accepted": code == "80000000",
            "code": code or "unknown",
            "requestId": request_id,
        }


class PushNotifications:
    """Persistent, privacy-bounded notification dispatcher.

    ``enabled=True`` is a deliberate programmatic enablement for an injected
    transport (normally a test transport).  Production uses the environment
    gate ``LABOPS_HUAWEI_PUSH_ENABLED=1`` plus the explicit service-account
    file variable.  With no gate, all operations are local no-ops and no DB is
    created.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        transport: PushTransport | None = None,
        protector: Any | None = None,
        clock: Callable[[], Any] | None = None,
        enabled: bool | None = None,
        rate_limit_per_minute: int = 10,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if type(rate_limit_per_minute) is not int or not 1 <= rate_limit_per_minute <= 1000:
            raise _api_error("invalid_push_rate_limit")
        self.root = Path(root)
        self.path = self.root / PUSH_DB_FILENAME
        self._env = os.environ if env is None else env
        if enabled is None:
            enabled = str(self._env.get(PUSH_ENABLED_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}
        if type(enabled) is not bool:
            raise _api_error("invalid_push_enabled")
        self._enabled = enabled
        self._closed = False
        self._clock = clock or time.time
        self._protector = protector or DPAPIProtector()
        self._rate_limit = rate_limit_per_minute
        self._transport: PushTransport | None = transport if enabled else None
        self._config_error: str | None = None
        if self._enabled and self._transport is None:
            try:
                account, project = _load_service_account(
                    self._env.get(PUSH_SERVICE_ACCOUNT_ENV, ""),
                    self._env.get(PUSH_PROJECT_ENV) or None,
                )
                self._transport = HuaweiPushTransport(account, project, clock=self._clock)
            except PushError as exc:
                self._config_error = exc.code

    @property
    def enabled(self) -> bool:
        return self._enabled and not self._closed

    @property
    def configured(self) -> bool:
        return self.enabled and self._config_error is None and self._transport is not None

    def _require_open(self) -> None:
        if self._closed:
            raise _api_error("push_closed", 503)

    def _time(self) -> float:
        try:
            return _now_seconds(self._clock)
        except PushError as exc:
            raise _api_error(exc.code, exc.status) from None

    def _connect(self) -> sqlite3.Connection:
        self._require_open()
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, timeout=5.0)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS devices(
                  device_hash TEXT PRIMARY KEY,
                  token_blob BLOB,
                  token_fingerprint TEXT,
                  registered_at REAL NOT NULL,
                  updated_at REAL NOT NULL,
                  revoked_at REAL
                );
                CREATE TABLE IF NOT EXISTS deliveries(
                  device_hash TEXT NOT NULL,
                  notice_id TEXT NOT NULL,
                  payload_hash TEXT NOT NULL,
                  state TEXT NOT NULL,
                  cloud_code TEXT,
                  cloud_request_id TEXT,
                  cloud_accepted_at REAL,
                  device_delivered_at REAL,
                  read_at REAL,
                  revoked_at REAL,
                  created_at REAL NOT NULL,
                  updated_at REAL NOT NULL,
                  PRIMARY KEY(device_hash, notice_id)
                );
                CREATE TABLE IF NOT EXISTS rate_events(
                  device_hash TEXT NOT NULL,
                  at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deep_links(
                  link_hash TEXT PRIMARY KEY,
                  device_hash TEXT NOT NULL,
                  notice_id TEXT NOT NULL,
                  expires_at REAL NOT NULL,
                  revoked_at REAL,
                  created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS rate_events_by_device ON rate_events(device_hash, at);
                CREATE INDEX IF NOT EXISTS deep_links_by_device ON deep_links(device_hash, notice_id);
                CREATE INDEX IF NOT EXISTS deep_links_expiry ON deep_links(expires_at);
                """
            )
            return db
        except (OSError, sqlite3.Error) as exc:
            raise _api_error("push_storage_unavailable", 503) from exc

    def status(self, device: str) -> dict[str, Any]:
        device = _validate_device(device)
        result: dict[str, Any] = {
            "device": device,
            "enabled": self.enabled,
            "configured": self.configured,
            "registered": False,
            "revoked": False,
            "tokenPresent": False,
            "registeredAt": None,
            "cloudAccepted": 0,
            "deviceDelivered": 0,
            "lastCloudAcceptedAt": None,
            "lastDeviceDeliveredAt": None,
        }
        if self._config_error:
            result["configurationError"] = self._config_error
        if not self.enabled:
            return result
        if not self.configured:
            return result
        if not self.path.exists():
            return result
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM devices WHERE device_hash=?", (_device_hash(device),)).fetchone()
            if row:
                result.update({
                    "registered": row["token_blob"] is not None and row["revoked_at"] is None,
                    "revoked": row["revoked_at"] is not None,
                    "tokenPresent": row["token_blob"] is not None and row["revoked_at"] is None,
                    "registeredAt": _iso(row["registered_at"])
                    if row["token_blob"] is not None and row["revoked_at"] is None else None,
                })
            dhash = _device_hash(device)
            counts = db.execute(
                "SELECT COUNT(cloud_accepted_at),COUNT(device_delivered_at),MAX(cloud_accepted_at),"
                "MAX(device_delivered_at) FROM deliveries WHERE device_hash=?", (dhash,)
            ).fetchone()
            result.update({
                "cloudAccepted": int(counts[0] or 0),
                "deviceDelivered": int(counts[1] or 0),
                "lastCloudAcceptedAt": _iso(counts[2]),
                "lastDeviceDeliveredAt": _iso(counts[3]),
            })
        return result

    def register(self, device: str, body: Mapping[str, Any]) -> dict[str, Any]:
        device = _validate_device(device)
        if not isinstance(body, Mapping) or set(body) - {"pushToken", "action"}:
            raise _api_error("invalid_push_registration")
        action = body.get("action", "register")
        if action == "unbind" or (action == "register" and body.get("pushToken") is None):
            return self.unregister(device)
        if action != "register":
            raise _api_error("invalid_push_registration")
        if not self.enabled:
            return {"device": device, "enabled": False, "registered": False, "revoked": False, "stored": False}
        if not self.configured:
            raise _api_error(self._config_error or "push_not_configured", 503)
        token = _validate_token(body.get("pushToken"))
        dhash = _device_hash(device)
        now = self._time()
        try:
            protected = self._protector.protect(token.encode("utf-8"), entropy=bytes.fromhex(dhash))
        except PushError as exc:
            raise _api_error(exc.code, exc.status) from None
        except (OSError, TypeError, ValueError) as exc:
            raise _api_error("dpapi_failed", 503) from exc
        except Exception as exc:
            raise _api_error("dpapi_failed", 503) from exc
        if not isinstance(protected, (bytes, bytearray)) or not protected:
            raise _api_error("dpapi_failed", 503)
        with closing(self._connect()) as db, db:
            db.execute("""INSERT INTO devices(device_hash,token_blob,token_fingerprint,registered_at,updated_at,revoked_at)
                         VALUES(?,?,?,?,?,NULL)
                         ON CONFLICT(device_hash) DO UPDATE SET token_blob=excluded.token_blob,
                         token_fingerprint=excluded.token_fingerprint,registered_at=excluded.registered_at,
                         updated_at=excluded.updated_at,revoked_at=NULL""",
                       (dhash, bytes(protected), _hash(token), now, now))
        return {"device": device, "enabled": True, "registered": True, "revoked": False, "stored": True}

    def unregister(self, device: str) -> dict[str, Any]:
        device = _validate_device(device)
        if not self.path.exists():
            return {"device": device, "enabled": self.enabled, "registered": False, "revoked": False, "unbound": False}
        now = self._time()
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE devices SET token_blob=NULL,token_fingerprint=NULL,revoked_at=?,updated_at=? "
                                 "WHERE device_hash=?", (now, now, _device_hash(device))).rowcount
        return {"device": device, "enabled": self.enabled, "registered": False, "revoked": bool(changed), "unbound": bool(changed)}

    def mark_read(self, device: str, notice_id: str) -> dict[str, Any]:
        return self._mark_suppressed(device, notice_id, "read")

    def revoke(self, device: str, notice_id: str) -> dict[str, Any]:
        return self._mark_suppressed(device, notice_id, "revoked")

    def resolve_deep_link(self, device: str, link: str) -> str | None:
        """Resolve a tap for its registered device, even if the cloud ACK was lost."""
        device = _validate_device(device)
        if not isinstance(link, str) or _DEEP_LINK_RE.fullmatch(link) is None:
            return None
        if not self.enabled or not self.configured or not self.path.exists():
            return None
        now = self._time()
        dhash = _device_hash(device)
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT dl.notice_id,dl.expires_at,dl.revoked_at,
                          d.state,d.revoked_at AS delivery_revoked,
                          v.token_blob IS NOT NULL AS registered,v.revoked_at AS device_revoked
                     FROM deep_links dl
                     JOIN devices v ON v.device_hash=dl.device_hash
                     LEFT JOIN deliveries d ON d.device_hash=dl.device_hash
                                             AND d.notice_id=dl.notice_id
                    WHERE dl.link_hash=? AND dl.device_hash=?""",
                (_hash(link), dhash),
            ).fetchone()
        if row is None or row["expires_at"] <= now or row["revoked_at"] is not None:
            return None
        if row["device_revoked"] is not None or not row["registered"]:
            return None
        if row["state"] not in {"cloud_accepted", "device_delivered", "sending", "unknown"}:
            return None
        if row["delivery_revoked"] is not None:
            return None
        return row["notice_id"]

    def _mark_suppressed(self, device: str, notice_id: str, kind: str) -> dict[str, Any]:
        device = _validate_device(device)
        if not isinstance(notice_id, str) or _NOTICE_ID_RE.fullmatch(notice_id) is None:
            raise _api_error("invalid_notice_id")
        if not self.enabled:
            return {"device": device, "noticeId": notice_id, kind: True, "enabled": False}
        now = self._time()
        dhash = _device_hash(device)
        column = "read_at" if kind == "read" else "revoked_at"
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT payload_hash FROM deliveries WHERE device_hash=? AND notice_id=?",
                             (dhash, notice_id)).fetchone()
            if row:
                db.execute(f"UPDATE deliveries SET {column}=? ,updated_at=? WHERE device_hash=? AND notice_id=?",
                           (now, now, dhash, notice_id))
            else:
                db.execute("INSERT INTO deliveries(device_hash,notice_id,payload_hash,state,read_at,revoked_at,created_at,updated_at) "
                           "VALUES(?,?,?,'suppressed',?,?,?,?)",
                           (dhash, notice_id, "", now if kind == "read" else None,
                            now if kind == "revoked" else None, now, now))
        return {"device": device, "noticeId": notice_id, kind: True, "enabled": True}

    def record_delivery(self, device: str, notice_id: str) -> dict[str, Any]:
        device = _validate_device(device)
        if not isinstance(notice_id, str) or _NOTICE_ID_RE.fullmatch(notice_id) is None:
            raise _api_error("invalid_notice_id")
        if not self.enabled:
            return {"device": device, "noticeId": notice_id, "deviceDelivered": False, "enabled": False}
        now = self._time()
        dhash = _device_hash(device)
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT cloud_accepted_at,device_delivered_at FROM deliveries WHERE device_hash=? AND notice_id=?",
                             (dhash, notice_id)).fetchone()
            if not row:
                raise _api_error("notice_unknown", 404)
            if row["device_delivered_at"] is None:
                if row["cloud_accepted_at"] is None:
                    raise _api_error("cloud_acceptance_required", 409)
                db.execute("UPDATE deliveries SET state='device_delivered',device_delivered_at=?,updated_at=? "
                           "WHERE device_hash=? AND notice_id=?", (now, now, dhash, notice_id))
        return {"device": device, "noticeId": notice_id, "deviceDelivered": True, "enabled": True}

    def dispatch(self, notices: Sequence[Mapping[str, Any]], *, active: Iterable[str] | Mapping[str, bool] | None = None) -> dict[str, Any]:
        if isinstance(notices, Mapping):
            notices = [notices]
        if not isinstance(notices, Sequence) or isinstance(notices, (str, bytes, bytearray)):
            raise _api_error("invalid_notices")
        if len(notices) > 128:
            raise _api_error("too_many_notices")
        normalized = [_validate_notice(item) for item in notices]
        devices = _active_devices(active)
        result: dict[str, Any] = {
            "enabled": self.enabled,
            "configured": self.configured,
            "accepted": 0,
            "deviceDelivered": 0,
            "skipped": 0,
            "results": [],
        }
        if not self.enabled or not normalized or not devices:
            if self._config_error:
                result["configurationError"] = self._config_error
            result["skipped"] = len(normalized) * len(devices)
            return result
        if not self.configured:
            result["configurationError"] = self._config_error or "push_not_configured"
            result["skipped"] = len(normalized) * len(devices)
            return result
        now = self._time()
        for notice in normalized:
            for device in devices:
                item = self._dispatch_one(notice, device, now)
                result["results"].append(item)
                state = item["state"]
                if state == "cloud_accepted":
                    result["accepted"] += 1
                if state == "device_delivered":
                    result["deviceDelivered"] += 1
                if state != "cloud_accepted" and state != "device_delivered":
                    result["skipped"] += 1
        return result

    def _dispatch_one(self, notice: Mapping[str, Any], device: str, now: float) -> dict[str, Any]:
        dhash = _device_hash(device)
        base = {"device": device, "noticeId": notice["noticeId"], "cloudAccepted": False, "deviceDelivered": False}
        with closing(self._connect()) as db:
            # Claim the durable row before reading it.  A deferred transaction
            # lets two gateway instances both observe "no delivery" and then
            # race through INSERT OR REPLACE, causing two provider sends.  The
            # immediate transaction serializes this check-and-claim boundary;
            # the network call remains outside the SQLite transaction.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM devices WHERE device_hash=?", (dhash,)).fetchone()
            if not row:
                return {**base, "state": "unregistered"}
            if row["revoked_at"] is not None:
                return {**base, "state": "revoked"}
            if row["token_blob"] is None:
                return {**base, "state": "unregistered"}
            existing = db.execute("SELECT * FROM deliveries WHERE device_hash=? AND notice_id=?",
                                  (dhash, notice["noticeId"])).fetchone()
            if existing and existing["payload_hash"] and existing["payload_hash"] != notice["payloadHash"]:
                return {**base, "state": "idempotency_conflict"}
            if notice["read"] or (existing and existing["read_at"] is not None):
                if not existing:
                    db.execute("INSERT INTO deliveries(device_hash,notice_id,payload_hash,state,read_at,created_at,updated_at) "
                               "VALUES(?,?,?,'suppressed',?,?,?)", (dhash, notice["noticeId"], notice["payloadHash"], now, now, now))
                elif notice["read"] and existing["read_at"] is None:
                    db.execute("UPDATE deliveries SET read_at=?,updated_at=? WHERE device_hash=? AND notice_id=?",
                               (now, now, dhash, notice["noticeId"]))
                return {**base, "state": "read"}
            if notice["revoked"] or (existing and existing["revoked_at"] is not None):
                if not existing:
                    db.execute("INSERT INTO deliveries(device_hash,notice_id,payload_hash,state,revoked_at,created_at,updated_at) "
                               "VALUES(?,?,?,'suppressed',?,?,?)", (dhash, notice["noticeId"], notice["payloadHash"], now, now, now))
                elif notice["revoked"] and existing["revoked_at"] is None:
                    db.execute("UPDATE deliveries SET revoked_at=?,updated_at=? WHERE device_hash=? AND notice_id=?",
                               (now, now, dhash, notice["noticeId"]))
                return {**base, "state": "revoked_notice"}
            if existing and existing["device_delivered_at"] is not None:
                return {**base, "state": "device_delivered", "cloudAccepted": True, "deviceDelivered": True,
                        "cloudRequestId": existing["cloud_request_id"]}
            if existing and existing["cloud_accepted_at"] is not None:
                return {**base, "state": "duplicate", "cloudAccepted": True,
                        "cloudRequestId": existing["cloud_request_id"]}
            if existing and existing["state"] in {"sending", "unknown", "transport_unknown"}:
                # A process can die after the provider accepted the request
                # but before the response was persisted.  Re-sending here
                # would duplicate a real system notification.  Durable
                # unknown is terminal until an operator reconciles it.
                if existing["state"] == "sending":
                    db.execute("UPDATE deliveries SET state='unknown',cloud_code=?,updated_at=? "
                               "WHERE device_hash=? AND notice_id=? AND state='sending'",
                               ("transport_unknown", now, dhash, notice["noticeId"]))
                return {**base, "state": "unknown"}
            cutoff = now - 60.0
            db.execute("DELETE FROM rate_events WHERE device_hash=? AND at<?", (dhash, cutoff))
            used = int(db.execute("SELECT COUNT(*) FROM rate_events WHERE device_hash=?", (dhash,)).fetchone()[0])
            if used >= self._rate_limit:
                return {**base, "state": "rate_limited"}
            try:
                token = self._protector.unprotect(bytes(row["token_blob"]), entropy=bytes.fromhex(dhash))
            except PushError:
                return {**base, "state": "token_unavailable"}
            except (OSError, TypeError, ValueError):
                return {**base, "state": "token_unavailable"}
            if not isinstance(token, bytes):
                return {**base, "state": "token_unavailable"}
            deep_link = None
            if callable(getattr(self._transport, "send_deep_link", None)):
                # Only the raw handle travels through the provider call.  The
                # durable database receives its SHA-256 digest below.
                deep_link = secrets.token_hex(32)
            db.execute("INSERT OR REPLACE INTO deliveries(device_hash,notice_id,payload_hash,state,created_at,updated_at) "
                       "VALUES(?,?,?,'sending',COALESCE((SELECT created_at FROM deliveries WHERE device_hash=? AND notice_id=?),?),?)",
                       (dhash, notice["noticeId"], notice["payloadHash"], dhash, notice["noticeId"], now, now))
            if deep_link is not None:
                db.execute("DELETE FROM deep_links WHERE expires_at<=?", (now,))
                db.execute("INSERT INTO deep_links(link_hash,device_hash,notice_id,expires_at,revoked_at,created_at) "
                           "VALUES(?,?,?,?,NULL,?)",
                           (_hash(deep_link), dhash, notice["noticeId"],
                            now + PUSH_DEEP_LINK_TTL_SECONDS, now))
            db.execute("INSERT INTO rate_events(device_hash,at) VALUES(?,?)", (dhash, now))
            db.commit()
        try:
            token_text = token.decode("utf-8")
            sender = getattr(self._transport, "send_deep_link", None)
            if deep_link is not None and callable(sender):
                # Huawei notification panels get only a fixed generic body;
                # event text stays in the authenticated inbox response.
                raw = sender(token=token_text, title=PUSH_GENERIC_TITLE,
                             body=PUSH_GENERIC_BODY, deep_link=deep_link)
            else:
                raw = self._transport.send(token=token_text, title=notice["title"], body=notice["body"])
        except Exception:
            self._finish_delivery(dhash, notice["noticeId"], now, accepted=False,
                                  code="transport_unknown", request_id=None, state="unknown")
            return {**base, "state": "unknown"}
        accepted, code, request_id = self._transport_result(raw)
        if not accepted and code in {"transport_error", "invalid_response", "408", "429", "500", "502", "503", "504"}:
            # The provider may have accepted a request before the response
            # was lost.  Treat network/5xx/invalid-response outcomes as
            # unknown, retaining the handle for a tap but never resending.
            self._finish_delivery(dhash, notice["noticeId"], now, accepted=False, code=code,
                                  request_id=request_id, state="unknown")
            return {**base, "state": "unknown", "cloudCode": code}
        self._finish_delivery(dhash, notice["noticeId"], now, accepted=accepted, code=code,
                              request_id=request_id)
        if accepted:
            return {**base, "state": "cloud_accepted", "cloudAccepted": True, "cloudRequestId": request_id}
        return {**base, "state": "cloud_rejected", "cloudCode": code}

    @staticmethod
    def _transport_result(raw: Any) -> tuple[bool, str, str | None]:
        if not isinstance(raw, Mapping):
            return False, "invalid_response", None
        accepted = raw.get("accepted") is True or str(raw.get("code", "")) == "80000000"
        code = str(raw.get("code", "80000000" if accepted else "transport_error"))
        request_id = raw.get("requestId")
        if not isinstance(request_id, str) or len(request_id) > 160 or "\x00" in request_id:
            request_id = None
        return accepted, code, request_id

    def _finish_delivery(self, dhash: str, notice_id: str, now: float, *, accepted: bool, code: str,
                         request_id: str | None, state: str | None = None) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE deliveries SET state=?,cloud_code=?,cloud_request_id=?,cloud_accepted_at=?,updated_at=? "
                       "WHERE device_hash=? AND notice_id=?", ("cloud_accepted" if accepted else (state or "cloud_rejected"), code,
                       request_id, now if accepted else None, now, dhash, notice_id))
            if not accepted and state != "unknown":
                db.execute("UPDATE deep_links SET revoked_at=? WHERE device_hash=? AND notice_id=? AND revoked_at IS NULL",
                           (now, dhash, notice_id))

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> "PushNotifications":
        self._require_open()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

