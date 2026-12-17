"""Loopback mobile gateway with read-only business data and local pairing grants.

Legacy pairing grants read-only access. Assistant pairing is opt-in on the PC.
TLS is terminated by the separately configured HTTPS listener.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from math import isfinite, log2
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from .config import home as labops_home


HOST = "127.0.0.1"
PORT = 18741
PAIR_PATH = "/mobile/v1/pair"
OVERVIEW_PATH = "/mobile/v1/overview"

# 18 random bytes provide 144 bits of entropy and encode to 24 URL-safe
# characters: long enough for a short-lived one-time code without making a
# phone user transcribe a 128-character blob.
PAIRING_CODE_BYTES = 18
MIN_PAIRING_CODE_CHARS = 22
TOKEN_BYTES = 48
DEFAULT_PAIRING_TTL_SECONDS = 10 * 60
DEFAULT_TOKEN_TTL_SECONDS = 30 * 24 * 60 * 60
MAX_HTTP_BODY_BYTES = 4096
HTTP_READ_TIMEOUT_SECONDS = 5.0
MAX_OVERVIEW_ITEMS = 100
OVERVIEW_DETAILS_HEADER = "X-LabOps-Overview"
OVERVIEW_DETAILS_VALUE = "details-v1"

_TITLE_LIMIT = 64
_REFERENCE_LIMIT = 80
_CANONICAL_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,7})?(?:Z|[+-]\d{2}:\d{2})$"
)
_SAFE_REFERENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_SENSITIVE_REFERENCE_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?token|authorization|bearer|credential|"
    r"password|passwd|private[_-]?key|secret|token)"
)
_SENSITIVE_TEXT_RE = re.compile(
    r"(?ix)"
    r"(?:\b[a-z]:[\\/]|\\\\|/|https?://|"
    r"(?:api[ _-]*key|access[ _-]*token|authorization|bearer|credential|"
    r"password|passwd|private[ _-]*key|secret|token)\b|"
    r"-----begin [^-]+ key-----|sk-[a-z0-9]{8,}|"
    r"(?:^|\s)(?:python(?:\.exe)?|pwsh|powershell|cmd(?:\.exe)?|bash|sh)(?:\s|$)|"
    r"(?:\.ps1|\.py|\.exe|\.env|\.pem|\.key)\b|--[a-z0-9_-]+)"
)

# These are the only business state values copied into the mobile view.  An
# unknown value is never echoed because a future producer may use a free-text
# status field.
_TASK_STATES = frozenset({
    "CREATED", "ACTIVE", "READY_FOR_INTEGRATION", "VERIFYING", "CLAIMED",
    "REVIEWING", "INTEGRATED", "ABANDONED", "BLOCKED", "REJECTED", "OPEN",
    "CLOSED",
})
_RUN_STATES = frozenset({
    "running", "completed", "failed", "stopped", "launch_incomplete",
    "orphaned", "unknown",
})
_QUEUE_STATES = frozenset({
    "DRAFT", "QUEUED", "ASKED", "WAIT_MANUAL", "WAIT_AUTO", "LAUNCHING",
    "LAUNCHED", "LAUNCH_FAILED", "CANCELLED",
})
_ALERT_STATES = frozenset({"PENDING", "ACCEPTED", "FAILED", "UNKNOWN", "SENT", "INBOX", "MERGED"})
_FIXED_PRIVATE_TITLE = "机密内容"
_FIXED_UNKNOWN_TITLE = "来源未知"
_FIXED_PRIVATE_STATE = "已隐藏"
_FIXED_UNKNOWN_STATE = "状态未知"
_PRIVATE_RUN_STALE_SECONDS = 15 * 60
_GUARDED_STATE_TTL_SECONDS = 45.0
_GUARDED_STATE_FILE_BYTES = 64 * 1024
_GUARDED_STATE_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_GUARDED_TERMINAL_WINDOW_SECONDS = 15 * 60
_GUARDED_STATE_CACHE_MAX_ENTRIES = 4
_ALERT_TITLES = {
    "agent_report": "Agent 回报",
    "agent_relay": "转述回报",
    "desktop_reply": "桌面回报",
    "verify_failed": "验证失败",
    "verify_blocked": "验证受阻",
    "awaiting_approval": "待审批",
    "review_blocking": "审查受阻",
    "integrity_conflict": "一致性冲突",
    "status_drift": "状态漂移",
    "legacy_drift": "旧流程漂移",
    "queue_launch_failed": "GPU 启动失败",
    "queue_launched": "GPU 已启动",
    "queue_idle_manual": "GPU 等待处理",
    "integration_approval": "待审批",
    "batch_urgent": "紧急摘要",
    "batch_digest": "批次摘要",
    "urgent": "紧急告警",
    "submitted": "已提交",
}

_GUARDED_STATE_CACHE_LOCK = threading.RLock()
_GUARDED_STATE_CACHE: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, list[dict[str, Any]]]] = {}


class MobileError(Exception):
    """Expected, safe-to-return mobile error.

    ``detail`` is intentionally not exposed by the HTTP or CLI surfaces.  It
    is retained only so callers embedding the module can distinguish local
    failures without accidentally printing database or token data.
    """

    def __init__(self, code: str, *, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail


class AuthenticationError(MobileError):
    def __init__(self):
        super().__init__("unauthorized")


class PairingError(MobileError):
    def __init__(self):
        # One response for malformed, unknown, expired, consumed, and
        # revoked codes prevents the pairing endpoint from becoming an oracle.
        super().__init__("pairing_invalid")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | str | None) -> datetime:
    if value is None:
        return _utc_now()
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise MobileError("clock_invalid") from exc
    else:
        raise MobileError("clock_invalid")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _timestamp(value: datetime | str | None = None) -> str:
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _as_utc(value)
    except MobileError:
        return None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _positive_ttl(value: int | float, *, maximum: int = 365 * 24 * 60 * 60) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MobileError("invalid_ttl")
    if int(value) != value or not 1 <= int(value) <= maximum:
        raise MobileError("invalid_ttl")
    return int(value)


@dataclass(frozen=True)
class PairingCode:
    code: str
    expires_at: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "expiresAt": self.expires_at}


class CredentialStore:
    """Independent, hash-only credential store.

    The connection is used only by this module.  Pairing-code consumption is a
    single ``BEGIN IMMEDIATE`` transaction, so two phones cannot redeem the
    same one-time code concurrently.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], datetime | str] | None = None,
        pairing_ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
        token_ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    ) -> None:
        self.path = Path(path).expanduser()
        self._in_memory = str(path) == ":memory:"
        if not self._in_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or _utc_now
        self.pairing_ttl_seconds = _positive_ttl(pairing_ttl_seconds)
        self.token_ttl_seconds = _positive_ttl(token_ttl_seconds)
        self._lock = threading.RLock()
        try:
            self.conn = sqlite3.connect(
                ":memory:" if self._in_memory else str(self.path), isolation_level=None, timeout=5.0,
                check_same_thread=False,
            )
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pairing_codes(
                    code_hash TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    revoked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS mobile_tokens(
                    token_hash TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS ix_pairing_codes_expiry
                    ON pairing_codes(expires_at);
                CREATE INDEX IF NOT EXISTS ix_mobile_tokens_expiry
                    ON mobile_tokens(expires_at);
                CREATE TABLE IF NOT EXISTS assistant_codes(
                    code_hash TEXT PRIMARY KEY REFERENCES pairing_codes(code_hash) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS assistant_devices(
                    token_hash TEXT PRIMARY KEY REFERENCES mobile_tokens(token_hash) ON DELETE CASCADE,
                    device_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS private_run_readers(
                    token_hash TEXT PRIMARY KEY REFERENCES mobile_tokens(token_hash) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS assistant_run_projects(
                    token_hash TEXT NOT NULL REFERENCES private_run_readers(token_hash) ON DELETE CASCADE,
                    project TEXT NOT NULL,
                    PRIMARY KEY(token_hash, project)
                );
                """
            )
        except (OSError, sqlite3.Error) as exc:
            raise MobileError("credentials_unavailable") from exc

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self) -> "CredentialStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _now(self, value: datetime | str | None = None) -> datetime:
        return _as_utc(value if value is not None else self._clock())

    def issue_pairing_code(self, *, ttl_seconds: int | None = None, assistant: bool = False) -> PairingCode:
        ttl = self.pairing_ttl_seconds if ttl_seconds is None else _positive_ttl(ttl_seconds)
        created = self._now()
        expires = created + timedelta(seconds=ttl)
        # Collision is fantastically unlikely, but retrying keeps the invariant
        # explicit and makes the method testable with a patched secrets source.
        with self._lock:
            for _ in range(3):
                code = secrets.token_urlsafe(PAIRING_CODE_BYTES)
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    self.conn.execute(
                        "INSERT INTO pairing_codes(code_hash,created_at,expires_at) VALUES(?,?,?)",
                        (_digest(code), _timestamp(created), _timestamp(expires)),
                    )
                    if assistant:
                        self.conn.execute("INSERT INTO assistant_codes VALUES(?)", (_digest(code),))
                    self.conn.commit()
                    return PairingCode(code, _timestamp(expires))
                except sqlite3.IntegrityError:
                    self.conn.rollback()
                except sqlite3.Error as exc:
                    self.conn.rollback()
                    raise MobileError("credentials_unavailable") from exc
            raise MobileError("credentials_unavailable")

    def consume_pairing_code(
        self,
        code: str,
        *,
        now: datetime | str | None = None,
        token_ttl_seconds: int | None = None,
    ) -> str | None:
        if not isinstance(code, str) or len(code) < MIN_PAIRING_CODE_CHARS or len(code) > 1024:
            return None
        ttl = self.token_ttl_seconds if token_ttl_seconds is None else _positive_ttl(token_ttl_seconds)
        current = self._now(now)
        current_text = _timestamp(current)
        token_expires = _timestamp(current + timedelta(seconds=ttl))
        token = secrets.token_urlsafe(TOKEN_BYTES)
        digest = _digest(code)
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                row = self.conn.execute(
                    "SELECT expires_at,consumed_at,revoked_at FROM pairing_codes WHERE code_hash=?",
                    (digest,),
                ).fetchone()
                if row is None:
                    self.conn.rollback()
                    return None
                expires = _parse_timestamp(row["expires_at"])
                if row["consumed_at"] or row["revoked_at"] or expires is None or expires <= current:
                    self.conn.rollback()
                    return None
                self.conn.execute(
                    "UPDATE pairing_codes SET consumed_at=? WHERE code_hash=? AND consumed_at IS NULL",
                    (current_text, digest),
                )
                if self.conn.execute("SELECT changes()").fetchone()[0] != 1:
                    self.conn.rollback()
                    return None
                self.conn.execute(
                    "INSERT INTO mobile_tokens(token_hash,created_at,expires_at) VALUES(?,?,?)",
                    (_digest(token), current_text, token_expires),
                )
                self.conn.execute(
                    "INSERT INTO assistant_devices(token_hash, device_id) "
                    "SELECT ?, ? FROM assistant_codes WHERE code_hash=?",
                    (_digest(token), secrets.token_hex(16), digest),
                )
                self.conn.commit()
                return token
            except sqlite3.Error as exc:
                self.conn.rollback()
                raise MobileError("credentials_unavailable") from exc

    def validate_token(self, token: str, *, now: datetime | str | None = None) -> bool:
        if not isinstance(token, str) or not token or len(token) > 1024:
            return False
        current = self._now(now)
        with self._lock:
            try:
                row = self.conn.execute(
                    "SELECT expires_at,revoked_at FROM mobile_tokens WHERE token_hash=?",
                    (_digest(token),),
                ).fetchone()
            except sqlite3.Error as exc:
                raise MobileError("credentials_unavailable") from exc
        if row is None or row["revoked_at"]:
            return False
        expires = _parse_timestamp(row["expires_at"])
        return expires is not None and expires > current

    def revoke_token(self, token: str, *, now: datetime | str | None = None) -> bool:
        if not isinstance(token, str) or not token or len(token) > 1024:
            return False
        revoked_at = _timestamp(self._now(now))
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                cursor = self.conn.execute(
                    "UPDATE mobile_tokens SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                    (revoked_at, _digest(token)),
                )
                changed = cursor.rowcount == 1
                self.conn.commit()
                return changed
            except sqlite3.Error as exc:
                self.conn.rollback()
                raise MobileError("credentials_unavailable") from exc

    def assistant_device(self, token: str) -> str | None:
        """Return the local grant only while the paired bearer is still valid."""
        with self._lock:
            if not self.validate_token(token):
                raise AuthenticationError()
            row = self.conn.execute(
                "SELECT device_id FROM assistant_devices WHERE token_hash=?", (_digest(token),)
            ).fetchone()
            return row["device_id"] if row else None

    def allows_private_runs(self, token: str) -> bool:
        """The local grant applies only to this still-active pairing."""
        with self._lock:
            return self.conn.execute(
                "SELECT 1 FROM private_run_readers JOIN mobile_tokens USING(token_hash) "
                "WHERE token_hash=? AND revoked_at IS NULL AND expires_at>?",
                (_digest(token), _timestamp(self._now())),
            ).fetchone() is not None

    def private_run_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT substr(t.token_hash,1,16) AS device,t.created_at,"
                "(p.token_hash IS NOT NULL) AS enabled FROM mobile_tokens t "
                "LEFT JOIN private_run_readers p USING(token_hash) "
                "WHERE t.revoked_at IS NULL AND t.expires_at>? ORDER BY t.created_at",
                (_timestamp(self._now()),),
            )
            return [{"device": r["device"], "pairedAt": r["created_at"],
                     "privateRuns": bool(r["enabled"])} for r in rows]

    def _active_pairing_hash(self, device: str) -> str:
        if not isinstance(device, str) or not re.fullmatch(r"[0-9a-f]{16}", device):
            raise MobileError("invalid_device")
        matches = self.conn.execute(
            "SELECT token_hash FROM mobile_tokens WHERE substr(token_hash,1,16)=? "
            "AND revoked_at IS NULL AND expires_at>?",
            (device, _timestamp(self._now())),
        ).fetchall()
        if len(matches) != 1:
            raise MobileError("device_not_identified")
        return matches[0]["token_hash"]

    def enable_assistant(self, device: str) -> None:
        """Grant assistant access to one current pairing from the host CLI."""
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute(
                    "INSERT INTO assistant_devices(token_hash,device_id) VALUES(?,?) "
                    "ON CONFLICT(token_hash) DO NOTHING",
                    (self._active_pairing_hash(device), secrets.token_hex(16)),
                )
                self.conn.commit()
            except (MobileError, sqlite3.Error):
                self.conn.rollback()
                raise

    def set_private_run_access(self, device: str, *, enabled: bool) -> None:
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                token_hash = self._active_pairing_hash(device)
                if enabled:
                    self.conn.execute("INSERT OR IGNORE INTO private_run_readers VALUES(?)", (token_hash,))
                else:
                    self.conn.execute("DELETE FROM private_run_readers WHERE token_hash=?", (token_hash,))
                self.conn.commit()
            except (MobileError, sqlite3.Error):
                self.conn.rollback()
                raise

    def assistant_run_projects(self, device: str) -> tuple[str, ...]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT project FROM assistant_run_projects JOIN private_run_readers USING(token_hash) "
                "JOIN assistant_devices USING(token_hash) "
                "JOIN mobile_tokens USING(token_hash) WHERE device_id=? AND revoked_at IS NULL "
                "AND expires_at>? ORDER BY project", (device, _timestamp(self._now())),
            )
            return tuple(row["project"] for row in rows)

    def set_assistant_run_project(self, device: str, project: str, *, enabled: bool) -> None:
        if not _safe_reference(project):
            raise MobileError("invalid_project")
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT token_hash FROM assistant_devices JOIN mobile_tokens USING(token_hash) "
                "JOIN private_run_readers USING(token_hash) WHERE device_id=? AND revoked_at IS NULL "
                "AND expires_at>?", (device, _timestamp(self._now())),
            ).fetchone()
            if row is None:
                raise MobileError("private_run_grant_required")
            pair = (row["token_hash"], project)
            if enabled:
                self.conn.execute("INSERT OR IGNORE INTO assistant_run_projects VALUES(?,?)", pair)
            else:
                self.conn.execute("DELETE FROM assistant_run_projects WHERE token_hash=? AND project=?", pair)

    def device_active(self, device: str) -> bool:
        with self._lock:
            return self.is_active_at(self.conn, device, _timestamp(self._now()))

    @staticmethod
    def is_active_at(conn, device: str, timestamp: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM assistant_devices JOIN mobile_tokens USING(token_hash) "
            "WHERE device_id=? AND revoked_at IS NULL AND expires_at>?",
            (device, timestamp),
        ).fetchone() is not None

    def active_assistant_devices(self):
        with self._lock:
            rows = self.conn.execute("SELECT device_id FROM assistant_devices JOIN mobile_tokens USING(token_hash) "
                                     "WHERE revoked_at IS NULL AND expires_at>?", (_timestamp(self._now()),))
            return [r[0] for r in rows]

    def revoke_all(self, *, now: datetime | str | None = None) -> int:
        revoked_at = _timestamp(self._now(now))
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                token_cursor = self.conn.execute(
                    "UPDATE mobile_tokens SET revoked_at=? WHERE revoked_at IS NULL",
                    (revoked_at,),
                )
                # Local emergency revocation also invalidates pairing codes
                # that have not yet been redeemed.  Consumed codes are already
                # one-time and do not need a second state transition.
                code_cursor = self.conn.execute(
                    "UPDATE pairing_codes SET revoked_at=? "
                    "WHERE consumed_at IS NULL AND revoked_at IS NULL",
                    (revoked_at,),
                )
                count = token_cursor.rowcount + code_cursor.rowcount
                self.conn.commit()
                return int(count)
            except sqlite3.Error as exc:
                self.conn.rollback()
                raise MobileError("credentials_unavailable") from exc

def _sqlite_readonly_uri(path: str | Path) -> str:
    candidate = Path(path).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise MobileError("business_db_unavailable") from exc
    if not resolved.is_file():
        raise MobileError("business_db_unavailable")
    # Path.as_uri() correctly escapes Windows drive paths and spaces on both
    # Windows and the POSIX test runners.
    return resolved.as_uri() + "?mode=ro"


def open_business_db(path: str | Path) -> sqlite3.Connection:
    """Open the LabOps business DB in strict SQLite read-only mode."""

    try:
        # The HTTP server uses a read-only connection from its short-lived
        # request threads.  SQLite still serializes access internally; this
        # flag only permits the connection to be shared for SELECTs.
        conn = sqlite3.connect(
            _sqlite_readonly_uri(path), uri=True, timeout=5.0, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA query_only").fetchone()[0] != 1:
            conn.close()
            raise MobileError("business_db_unavailable")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except MobileError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise MobileError("business_db_unavailable") from exc


def _same_file(left: str | Path, right: str | Path) -> bool:
    """Return true for the same path or an existing hardlink/symlink target."""

    try:
        if Path(left).exists() and Path(right).exists():
            try:
                if os.path.samefile(left, right):
                    return True
            except (OSError, ValueError):
                pass
        return Path(left).expanduser().resolve(strict=False) == Path(right).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None
    except sqlite3.Error as exc:
        raise MobileError("business_db_unavailable") from exc


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise MobileError("business_db_unavailable") from exc


def _safe_state(value: Any, allowed: frozenset[str], *, fallback: str = _FIXED_UNKNOWN_STATE) -> str:
    if not isinstance(value, str):
        return fallback
    if value in allowed:
        return value
    upper = value.upper()
    if upper in allowed:
        return upper
    lower = value.lower()
    if lower in allowed:
        return lower
    return fallback


def _safe_text_title(value: Any, limit: int = _TITLE_LIMIT) -> str | None:
    """Keep ordinary repository text bounded, rejecting paths and secrets."""

    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    compact = re.sub(r"\s+", " ", value.replace("\r", " ").replace("\n", " ")).strip()
    if not compact or _SENSITIVE_TEXT_RE.search(compact):
        return None
    if len(compact) > limit:
        compact = compact[: limit - 1] + "…"
    return compact


def _compact_label(value: str, limit: int) -> str:
    """Bound a safe display component while retaining both ends."""

    if len(value) <= limit:
        return value
    if limit <= 1:
        return "…"
    head = max(1, (limit - 1) // 2)
    tail = max(1, limit - head - 1)
    return value[:head] + "…" + value[-tail:]


def _safe_run_basename(value: Any) -> str | None:
    """Use only a safe final component of a run directory.

    ``PureWindowsPath`` handles both ``\\`` and ``/`` separators regardless of
    the host running the tests.  Ancestor components are intentionally never
    exposed because they can contain user names, workspace paths, or secrets.
    """

    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    try:
        name = PureWindowsPath(value).name
    except (TypeError, ValueError):
        return None
    if name in ("", ".", ".."):
        return None
    if _SENSITIVE_REFERENCE_RE.search(name) or _looks_opaque_identifier(name):
        return None
    return _safe_text_title(name)


def _looks_opaque_identifier(value: str) -> bool:
    """Reject long high-entropy basenames that are more likely credentials."""

    if len(value) < 24 or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", value):
        return False
    if re.fullmatch(r"[0-9a-f]{24,}", value, re.IGNORECASE):
        return True
    counts: dict[str, int] = {}
    for char in value:
        counts[char] = counts.get(char, 0) + 1
    entropy = -sum((count / len(value)) * log2(count / len(value)) for count in counts.values())
    return len(counts) >= 14 and entropy >= 4.25


def _safe_reference(value: Any) -> str | None:
    """Return only a bounded, display-safe public identity.

    References are identifiers, not free-form text.  In particular, paths,
    URLs, command fragments, and token-like values are never copied into a
    mobile response.  The caller still has to establish public provenance
    before using this helper.
    """

    if not isinstance(value, str) or not value or len(value) > _REFERENCE_LIMIT:
        return None
    if (not _SAFE_REFERENCE_RE.fullmatch(value)
            or _SENSITIVE_TEXT_RE.search(value)
            or _SENSITIVE_REFERENCE_RE.search(value)):
        return None
    return value


def _safe_canonical_timestamp(value: Any) -> str | None:
    """Keep only the canonical UTC timestamp format used by LabOps tables."""

    if not isinstance(value, str) or not _CANONICAL_TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        # ``fromisoformat`` validates calendar values.  Source databases from
        # Windows may carry seven fractional digits or a +00:00 suffix; both
        # are normalized to LabOps' second-resolution UTC representation.
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return _timestamp(parsed)


def _first_canonical_timestamp(*values: Any) -> str | None:
    for value in values:
        safe = _safe_canonical_timestamp(value)
        if safe is not None:
            return safe
    return None


def _safe_nonnegative_number(value: Any, *, maximum: float | None = None) -> int | float | None:
    """Keep one finite, non-negative numeric value from a progress hint."""

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(float(value)):
        return None
    number = float(value)
    if number < 0 or (maximum is not None and number > maximum):
        return None
    return int(number) if number.is_integer() else number


def _private_run_observation(row: sqlite3.Row, *, now: datetime, state: str) -> dict[str, Any]:
    """Build the smallest safe observation for a granted private v1 run.

    The source supplies a title, timestamps and a bounded progress hint.
    Only sanitized phase names, numeric measurements and scoped estimates
    enter the phone response.
    """

    private_text = _safe_text_title(_row_value(row, "private_text"))
    basename = _safe_run_basename(_row_value(row, "run_dir"))
    from .mobile_run_label import run_label
    experiment_name, summary = run_label(private_text, basename)
    project = _safe_reference(_row_value(row, "repo_id"))
    observed_at = _parse_timestamp(_row_value(row, "progress_at"))
    updated_at = _parse_timestamp(_row_value(row, "updated_at"))
    finished_at = _parse_timestamp(_row_value(row, "finished_at"))
    hint_at = observed_at

    parsed: dict[str, Any] = {}
    hint = _row_value(row, "progress_hint")
    if isinstance(hint, str) and hint:
        # The parser returns only the fixed numeric/phase vocabulary.  Import
        # lazily so the legacy gateway keeps its small startup surface.
        from .mobile_monitor import _parse_progress_hint
        parsed = _parse_progress_hint(hint, now=hint_at or now, private_trial_scope=True)

    progress: dict[str, Any] = {}
    for output in ("step", "totalSteps", "epoch", "totalEpochs", "phaseCompleted", "phaseTotal"):
        number = _safe_nonnegative_number(parsed.get(output))
        if number is not None:
            progress[output] = number
    if progress and hint_at is not None:
        progress["observedAt"] = _timestamp(hint_at)

    phase = _safe_text_title(parsed.get("phase"))
    reported_eta = _safe_nonnegative_number(
        parsed.get("etaSeconds"), maximum=365 * 24 * 60 * 60,
    )
    scope = parsed.get("progressScope", "stage")
    estimate_status = "reported"
    rate = parsed.get("throughput")
    if (reported_eta is None and parsed.get("throughputUnit") == "steps/s"
            and rate and 0 <= progress.get("step", -1) < progress.get("totalSteps", -1)):
        reported_eta = _safe_nonnegative_number(
            (progress["totalSteps"] - progress["step"]) / rate, maximum=365 * 24 * 60 * 60,
        )
        estimate_status = "estimated"
    if state == "completed":
        eta: dict[str, Any] = {
            "status": "complete", "scope": "experiment", "remainingSeconds": 0,
            "estimatedFinishAt": _timestamp(finished_at) if finished_at else "",
            "reason": "",
        }
    elif state == "unknown":
        eta = {
            "status": "unavailable", "remainingSeconds": -1,
            "estimatedFinishAt": "", "reason": "run_identity_unknown",
        }
    elif state == "running" and reported_eta is not None and hint_at is not None and (
            0 <= (now - hint_at).total_seconds() <= _PRIVATE_RUN_STALE_SECONDS):
        finish = hint_at + timedelta(seconds=float(reported_eta))
        if finish >= now:
            eta = {
                "status": estimate_status, "scope": scope,
                "remainingSeconds": round((finish - now).total_seconds(), 1),
                "estimatedFinishAt": _timestamp(finish), "reason": "",
            }
        else:
            eta = {"status": "unavailable", "scope": scope, "remainingSeconds": -1,
                   "estimatedFinishAt": "", "reason": "checkpoint_update_due"}
    elif state == "running":
        eta = {
            "status": "unavailable", "remainingSeconds": -1,
            "estimatedFinishAt": "", "reason": "v1_fallback_eta_not_reported",
        }
    else:
        eta = {
            "status": "unavailable", "remainingSeconds": -1,
            "estimatedFinishAt": "", "reason": "run_ended_early",
        }

    freshness_at = (
        observed_at if state == "running" and parsed
        else None if state == "unknown"
        else updated_at or observed_at
    )
    if freshness_at is None:
        freshness = {
            "state": "unknown",
            "reason": "run_identity_unknown" if state == "unknown" else "v1_fallback_timestamp_missing",
            "observedAt": "",
        }
    elif state != "running":
        freshness = {"state": "terminal", "reason": "", "observedAt": _timestamp(freshness_at)}
    elif not 0 <= (now - freshness_at).total_seconds() <= _PRIVATE_RUN_STALE_SECONDS:
        freshness = {
            "state": "stale", "reason": "v1_fallback_timestamp_stale",
            "observedAt": _timestamp(freshness_at),
        }
    else:
        freshness = {"state": "fresh", "reason": "", "observedAt": _timestamp(freshness_at)}

    result: dict[str, Any] = {
        "experimentName": experiment_name,
        "summary": summary,
        "source": "v1_private_fallback",
        "privateFallback": True,
        "eta": eta,
        "freshness": freshness,
    }
    if scope == "trial" and state == "running":
        missing = {"status": "unavailable", "remainingSeconds": -1, "estimatedFinishAt": ""}
        stage = {**missing, "scope": "stage", "reason": "stage_plan_missing"}
        result["etaScopes"] = {
            "trial": {**eta, "scope": "trial"}, "stage": stage,
            "experiment": {**missing, "scope": "experiment", "reason": "experiment_plan_missing"},
        }
        result["eta"] = stage
    if project is not None:
        result["project"] = project
    if phase is not None:
        result["phase"] = phase
    if progress:
        result["progress"] = progress
    return result


def _safe_round(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _row_value(row: sqlite3.Row, name: str) -> Any:
    return row[name] if name in row.keys() else None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return a table's columns for compatibility with older LabOps DBs."""

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise MobileError("business_db_unavailable")
    if not _table_exists(conn, table):
        return set()
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error as exc:
        raise MobileError("business_db_unavailable") from exc


def _optional_item_fields(
    conn: sqlite3.Connection,
    table: str,
    names: Iterable[str],
) -> str:
    """Build internal, allowlisted ``item`` projections with NULL fallbacks."""

    columns = _table_columns(conn, table)
    expressions = [
        f"item.{name} AS {name}" if name in columns else f"NULL AS {name}"
        for name in names
    ]
    return ", ".join(expressions)


def _provenance(row: sqlite3.Row) -> str:
    if row["public_repo"]:
        return "public"
    if row["known_repo"]:
        return "private"
    return "unknown"


def _joined_rows(
    conn: sqlite3.Connection,
    *,
    table: str,
    fields: str,
    text_field: str | None = None,
    include_private_text: bool = False,
) -> list[sqlite3.Row]:
    """Read one stable view and only classify public text through a JOIN.

    ``public_repo`` is populated only by ``confidential=0``.  ``known_repo``
    distinguishes a confidential row from a repo ID that no longer exists.
    """

    if not _table_exists(conn, table):
        return []
    requested_text = text_field is not None
    columns = _table_columns(conn, table)
    has_repos = _table_exists(conn, "repos")
    if text_field is not None:
        text_column = text_field.rsplit(".", 1)[-1]
        if text_column not in columns:
            text_field = None

    projections = [fields]
    if requested_text:
        if not has_repos or text_field is None:
            projections.append("NULL AS public_text")
            if include_private_text:
                projections.append("NULL AS private_text")
        else:
            projections.append(
                f"CASE WHEN public_repo.repo_id IS NOT NULL THEN {text_field} ELSE NULL END AS public_text"
            )
            if include_private_text:
                projections.append(
                    f"CASE WHEN known_repo.repo_id IS NOT NULL AND public_repo.repo_id IS NULL "
                    f"THEN {text_field} ELSE NULL END AS private_text"
                )
    projection_sql = ", ".join(projections)
    if not has_repos:
        return _rows(
            conn,
            f"SELECT {projection_sql}, 0 AS public_repo, 0 AS known_repo "
            f"FROM {table} AS item ORDER BY item.rowid DESC LIMIT ?",
            (MAX_OVERVIEW_ITEMS,),
        )
    return _rows(
        conn,
        f"SELECT {projection_sql}, "
        "CASE WHEN public_repo.repo_id IS NOT NULL THEN 1 ELSE 0 END AS public_repo, "
        "CASE WHEN known_repo.repo_id IS NOT NULL THEN 1 ELSE 0 END AS known_repo "
        f"FROM {table} AS item "
        "LEFT JOIN repos AS public_repo "
        "ON public_repo.repo_id=item.repo_id AND public_repo.confidential=0 "
        "LEFT JOIN repos AS known_repo ON known_repo.repo_id=item.repo_id "
        "ORDER BY item.rowid DESC LIMIT ?",
        (MAX_OVERVIEW_ITEMS,),
    )


def _item(title: str, state: str) -> dict[str, Any]:
    # Keep this constructor as the final boundary: every mobile list item has
    # exactly the two documented string fields, never a row-shaped payload.
    return {"title": str(title), "state": str(state)}


def _latest_rounds(conn: sqlite3.Connection, task_ids: Iterable[Any]) -> dict[Any, int]:
    """Return latest positive rounds only for the displayed task rows."""

    columns = _table_columns(conn, "rounds")
    if not {"task_id", "n"}.issubset(columns):
        return {}
    selected = list(dict.fromkeys(task_id for task_id in task_ids if task_id is not None))
    if not selected:
        return {}
    placeholders = ",".join("?" for _ in selected)
    rows = _rows(
        conn,
        f"SELECT task_id, MAX(n) AS round FROM rounds WHERE task_id IN ({placeholders}) GROUP BY task_id",
        tuple(selected),
    )
    result: dict[Any, int] = {}
    for row in rows:
        round_number = _safe_round(row["round"])
        if round_number is not None:
            result[row["task_id"]] = round_number
    return result


def _add_detail_fields(
    item: dict[str, Any],
    row: sqlite3.Row,
    *,
    provenance: str,
    reference: Any = None,
    created_at: Any = None,
    updated_at: Any = None,
    round_number: Any = None,
    allow_private: bool = False,
) -> None:
    """Append only independently validated metadata to an overview item."""

    if provenance == "unknown" or (provenance == "private" and not allow_private):
        return
    project = _safe_reference(_row_value(row, "repo_id"))
    if project is not None:
        item["project"] = project
    updated = _safe_canonical_timestamp(updated_at)
    if updated is not None:
        item["updatedAt"] = updated
    created = _safe_canonical_timestamp(created_at)
    if created is not None:
        item["createdAt"] = created
    safe_round = _safe_round(round_number)
    if safe_round is not None:
        item["round"] = safe_round
    safe_reference = _safe_reference(reference)
    if safe_reference is not None:
        item["reference"] = safe_reference


def _task_items(conn: sqlite3.Connection, *, details: bool = False) -> list[dict[str, Any]]:
    fields = "item.task_id,item.state,item.repo_id"
    if details:
        fields += ", " + _optional_item_fields(conn, "tasks", ("created_at", "updated_at", "brief"))
    rows = _joined_rows(
        conn, table="tasks", fields=fields, text_field="item.goal"
    )
    rounds = (
        _latest_rounds(conn, (_row_value(row, "task_id") for row in rows))
        if details else {}
    )
    result = []
    for row in rows:
        provenance = _provenance(row)
        if provenance == "public":
            summary_source = row["public_text"]
            title = _safe_text_title(summary_source)
            if title is None and details:
                summary_source = _row_value(row, "brief")
                title = _safe_text_title(summary_source)
                if title is None:
                    title = _safe_reference(_row_value(row, "task_id"))
            title = title or "任务"
            state = _safe_state(row["state"], _TASK_STATES)
        elif provenance == "private":
            title, state = _FIXED_PRIVATE_TITLE, _FIXED_PRIVATE_STATE
        else:
            title, state = _FIXED_UNKNOWN_TITLE, _FIXED_UNKNOWN_STATE
        item = _item(title, state)
        if details and provenance == "public":
            summary = _safe_text_title(summary_source, limit=240)
            if summary is not None and len(summary) > _TITLE_LIMIT:
                item["summary"] = summary
            _add_detail_fields(
                item,
                row,
                provenance=provenance,
                reference=_row_value(row, "task_id"),
                created_at=_row_value(row, "created_at"),
                updated_at=_row_value(row, "updated_at"),
                round_number=rounds.get(_row_value(row, "task_id")),
            )
        result.append(item)
    return result


def _private_run_title(row: sqlite3.Row) -> str:
    """Build a short, non-path title for an authorized private run."""

    title = _safe_text_title(_row_value(row, "private_text"))
    run_name = _safe_run_basename(_row_value(row, "run_dir"))
    # A SHA is useful as an opaque reference, but not as a human-facing title.
    if run_name is not None and re.fullmatch(r"[0-9a-f]{64}", run_name, re.IGNORECASE):
        run_name = None
    base = title or run_name or "运行"
    project = _safe_reference(_row_value(row, "repo_id"))
    timestamp = _first_canonical_timestamp(
        _row_value(row, "started_at"),
        _row_value(row, "updated_at"),
        _row_value(row, "finished_at"),
    )
    time_part = timestamp[11:16] + "Z" if timestamp is not None else None
    if project:
        suffix_length = len(time_part) + 3 if time_part else 0
        component_budget = max(8, _TITLE_LIMIT - suffix_length - 3)
        project_part = _compact_label(project, min(20, max(8, component_budget // 3)))
        base_part = _compact_label(base, max(8, component_budget - len(project_part)))
        parts = [project_part, base_part]
    else:
        parts = [_compact_label(base, _TITLE_LIMIT - (len(time_part) + 3 if time_part else 0))]
    if time_part:
        parts.append(time_part)
    rendered = _safe_text_title(" · ".join(parts))
    return rendered or "运行"


def _mobile_path_key(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return None
    try:
        return os.path.normcase(os.path.normpath(value.replace("/", "\\"))).rstrip("\\/").casefold()
    except (OSError, TypeError, ValueError):
        return None


def _mobile_path_within(candidate: Any, base: Any) -> bool:
    candidate_key = _mobile_path_key(candidate)
    base_key = _mobile_path_key(base)
    if candidate_key is None or base_key is None:
        return False
    return candidate_key == base_key or candidate_key.startswith(base_key + "\\")


def _registered_repo_roots(conn: sqlite3.Connection) -> list[tuple[str, str, bool]]:
    """Return registered roots longest-first for nested-repository matching."""

    columns = _table_columns(conn, "repos")
    if not {"repo_id", "path", "confidential"}.issubset(columns):
        return []
    rows = _rows(
        conn,
        "SELECT repo_id,path,confidential FROM repos WHERE path IS NOT NULL",
    )
    roots = []
    for row in rows:
        repo_id = row["repo_id"]
        path = row["path"]
        if isinstance(repo_id, str) and _mobile_path_key(path) is not None:
            roots.append((repo_id, path, bool(row["confidential"])))
    return sorted(roots, key=lambda item: len(_mobile_path_key(item[1]) or ""), reverse=True)


def _guarded_state_root() -> Path:
    override = os.environ.get("LABOPS_BG_STATE_ROOT")
    if override:
        return Path(override).expanduser()
    profile = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(profile) / ".codex" / "background-state"


def _read_guarded_json(path: Path) -> dict[str, Any] | None:
    """Read one small guarded record; never follow symlinks or read logs."""

    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _GUARDED_STATE_FILE_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _guarded_state_record(
    directory: Path, *, status: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not _GUARDED_STATE_KEY_RE.fullmatch(directory.name):
        return None
    launch = _read_guarded_json(directory / "launch.json")
    process = _read_guarded_json(directory / "process.json")
    status = status or _read_guarded_json(directory / "status.json")
    if launch is None or process is None or status is None:
        return None
    working_directory = launch.get("workingDirectory")
    if not isinstance(working_directory, str) or not working_directory.strip():
        return None
    process_pid = process.get("pid")
    if isinstance(process_pid, bool) or not isinstance(process_pid, int) or process_pid <= 0:
        return None
    process_started_at = _safe_canonical_timestamp(process.get("processStartedAtUtc"))
    if process_started_at is None:
        return None
    launch_run_dir = launch.get("runDirectory")
    process_run_dir = process.get("runDirectory")
    if (launch_run_dir is not None and process_run_dir is not None
            and _mobile_path_key(launch_run_dir) != _mobile_path_key(process_run_dir)):
        return None
    run_dir = launch_run_dir or process_run_dir
    if not isinstance(run_dir, str) or not run_dir.strip():
        return None
    status_value = status.get("status")
    if not isinstance(status_value, str):
        return None
    status_value = status_value.lower()
    if status_value not in {"running", "completed", "failed", "stopped", "launch_incomplete"}:
        return None
    status_pid = status.get("pid")
    if isinstance(status_pid, bool) or (status_pid is not None and not isinstance(status_pid, int)):
        status_pid = None
    started_at = _first_canonical_timestamp(status.get("startedAtUtc"), process_started_at)
    finished_at = _safe_canonical_timestamp(status.get("finishedAtUtc"))
    updated_at = _first_canonical_timestamp(status.get("updatedAtUtc"), finished_at)
    return {
        "run_key": directory.name.casefold(),
        "working_directory": working_directory,
        "run_dir": run_dir,
        "script_path": launch["scriptPath"] if isinstance(launch.get("scriptPath"), str) else "",
        "status": status_value,
        "process_pid": process_pid,
        "process_started_at": process_started_at,
        # Kept only for the identity distinction check; this value is never
        # used as the live process identity.
        "status_pid": status_pid,
        "started_at": started_at,
        "finished_at": finished_at,
        "updated_at": updated_at,
    }


def _guarded_process_identities(pids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """Probe all candidate PIDs without spawning a process on Windows.

    ``process.json`` is authoritative for the PID/start pair.  ``status.json``
    may carry a different launcher PID, so it is deliberately not probed.  A
    non-Windows host has no supported process identity probe and is therefore
    conservative: callers render ``unknown``.
    """

    values = sorted({pid for pid in pids if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0})
    if not values or os.name != "nt":
        return {}
    try:
        import ctypes
        from ctypes import wintypes

        class _FileTime(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        get_process_times = kernel32.GetProcessTimes
        get_process_times.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_FileTime), ctypes.POINTER(_FileTime),
            ctypes.POINTER(_FileTime), ctypes.POINTER(_FileTime),
        ]
        get_process_times.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
    except (AttributeError, OSError, TypeError):
        return {}

    result: dict[int, dict[str, Any]] = {}
    for pid in values:
        handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            creation = _FileTime()
            exit_time = _FileTime()
            kernel_time = _FileTime()
            user_time = _FileTime()
            if not get_process_times(
                    handle, ctypes.byref(creation), ctypes.byref(exit_time),
                    ctypes.byref(kernel_time), ctypes.byref(user_time)
            ):
                continue
            ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            if ticks <= 0:
                continue
            seconds = ticks / 10_000_000 - 11_644_473_600
            started = datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")
            result[pid] = {"id": pid, "start_utc": started}
        except (OSError, OverflowError, ValueError):
            continue
        finally:
            close_handle(handle)
    return result


def _guarded_identity_matches(record: dict[str, Any], process: dict[str, Any] | None) -> bool:
    if process is None or process.get("id") != record.get("process_pid"):
        return False
    expected = _parse_timestamp(record.get("process_started_at"))
    observed = _parse_timestamp(process.get("start_utc"))
    return expected is not None and observed is not None and abs((observed - expected).total_seconds()) <= 2.0


def _load_guarded_private_records(
    roots: list[tuple[str, str, bool]], state_root: Path,
    *, known_run_keys: set[str], now: datetime, previous_records: Iterable[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    from .mobile_run_progress import observed_progress
    try:
        if state_root.is_symlink() or not state_root.is_dir():
            return []
        children = [
            child for child in state_root.iterdir()
            if child.is_dir() and not child.is_symlink() and _GUARDED_STATE_KEY_RE.fullmatch(child.name)
        ]
    except (OSError, RuntimeError, ValueError):
        return []

    candidates: list[dict[str, Any]] = []
    for child in children:
        status = _read_guarded_json(child / "status.json")
        status_value = status.get("status") if status else None
        if not isinstance(status_value, str):
            continue
        status_value = status_value.lower()
        if status_value not in {"running", "completed", "failed", "stopped", "launch_incomplete"}:
            continue
        if status_value != "running":
            finished_at = _safe_canonical_timestamp(status.get("finishedAtUtc"))
            key_known = child.name.casefold() in known_run_keys
            recent = finished_at is not None and abs((now - _parse_timestamp(finished_at)).total_seconds()) <= _GUARDED_TERMINAL_WINDOW_SECONDS
            if not key_known and not recent:
                continue
        record = _guarded_state_record(child, status=status)
        if record is None:
            continue
        selected = next(
            (
                (repo_id, repo_path, confidential)
                for repo_id, repo_path, confidential in roots
                if _mobile_path_within(record["working_directory"], repo_path)
            ),
            None,
        )
        if selected is None:
            continue
        repo_id, matching_root, confidential = selected
        if not confidential:
            continue
        if not _mobile_path_within(record["run_dir"], matching_root):
            continue
        record["repo_id"] = repo_id
        record["repo_root"] = matching_root
        candidates.append(record)

    running_pids = [record["process_pid"] for record in candidates if record["status"] == "running"]
    identities = _guarded_process_identities(running_pids)
    histories = {(old["run_key"], old["process_pid"], old["process_started_at"], old["run_dir"]): old["sample_history"]
                 for old in previous_records if old.get("sample_history") and old.get("display_state") == "running"}
    for record in candidates:
        record["display_state"] = record["status"]
        if record["status"] != "running":
            continue
        if not _guarded_identity_matches(record, identities.get(record["process_pid"])):
            record["display_state"] = "unknown"
            continue
        started = _parse_timestamp(record["process_started_at"])
        if started is not None:
            identity = (record["run_key"], record["process_pid"], record["process_started_at"], record["run_dir"])
            observation = observed_progress(record["repo_root"], record["run_dir"], record["script_path"], started, now,
                                            previous=histories.get(identity))
            if observation is not None:
                sample, observed = observation
                record["forecasts"] = sample.pop("_forecasts", None)
                record["sample_history"] = sample.pop("_history", None)
                record["progress_hint"] = json.dumps(sample, ensure_ascii=False)
                record["progress_at"] = _timestamp(observed)
    return candidates


def _guarded_private_records(
    conn: sqlite3.Connection,
    *,
    private_rows: list[tuple[int, sqlite3.Row]],
    now: datetime,
) -> list[dict[str, Any]]:
    roots = _registered_repo_roots(conn)
    if not any(confidential for _repo_id, _path, confidential in roots):
        return []
    # ``private_rows`` is already the bounded, sanitized view selected for this
    # mobile response.  Only its currently-running keys are needed to retain a
    # matching guarded terminal record; querying every historical private row
    # here would defeat the status-first/TTL design.
    known_run_keys = {
        run_key.casefold()
        for _index, row in private_rows
        for run_key in [_row_value(row, "run_key")]
        if (isinstance(run_key, str) and isinstance(_row_value(row, "status"), str)
                and _row_value(row, "status").casefold() == "running")
    }
    state_root = _guarded_state_root()
    root_key = _mobile_path_key(str(state_root)) or str(state_root)
    cache_key = (
        root_key,
        tuple((repo_id, (_mobile_path_key(path) or path) + ("#private" if confidential else "#public"))
              for repo_id, path, confidential in roots)
    )
    now_mono = time.monotonic()
    with _GUARDED_STATE_CACHE_LOCK:
        cached = _GUARDED_STATE_CACHE.get(cache_key)
        if cached is not None and now_mono - cached[0] < _GUARDED_STATE_TTL_SECONDS:
            return [dict(item) for item in cached[1]]
        records = _load_guarded_private_records(
            roots, state_root, known_run_keys=known_run_keys,
            now=now, previous_records=cached[1] if cached else (),
        )
        if len(_GUARDED_STATE_CACHE) >= _GUARDED_STATE_CACHE_MAX_ENTRIES:
            oldest_key = min(_GUARDED_STATE_CACHE, key=lambda key: _GUARDED_STATE_CACHE[key][0])
            _GUARDED_STATE_CACHE.pop(oldest_key, None)
        _GUARDED_STATE_CACHE[cache_key] = (now_mono, records)
        return [dict(item) for item in records]


def _guarded_private_item(
    record: dict[str, Any], *, private_text: Any, now: datetime,
) -> dict[str, Any]:
    row = {
        "repo_id": record["repo_id"],
        "run_dir": record["run_dir"],
        "private_text": private_text,
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "updated_at": record.get("progress_at") or record.get("updated_at"),
        "progress_hint": record.get("progress_hint"),
        "progress_at": record.get("progress_at"),
    }
    state = record["display_state"]
    item = _item(_private_run_title(row), state)
    _add_detail_fields(
        item, row, provenance="private", reference=record["run_key"],
        created_at=record.get("started_at"), updated_at=row["updated_at"],
        allow_private=True,
    )
    observation = _private_run_observation(row, now=now, state=state)
    if state == "running" and record.get("forecasts"):
        fresh = observation["freshness"]["state"] == "fresh"
        scoped = {scope: forecast.payload(scope, now, fresh, _PRIVATE_RUN_STALE_SECONDS)
                  for scope, forecast in record["forecasts"].items()}
        observation["etaScopes"] = scoped
        observation["eta"] = scoped.get("stage") or scoped["experiment"]
    observation["source"] = "v1_private_guarded"
    # v2.0.1 uses this compatibility bit to keep the item on the v1 fallback
    # presentation path.  Guarded enrichment must not remove it.
    observation["privateFallback"] = True
    item.update(observation)
    return item


def _merge_guarded_private_item(
    existing: dict[str, Any], guarded: dict[str, Any], *, state: str,
) -> dict[str, Any]:
    """Overlay identity/state while retaining already-cleaned DB telemetry."""

    merged = dict(existing)
    merged["state"] = state
    for key in ("project", "reference", "createdAt", "updatedAt", "source"):
        if key in guarded:
            merged[key] = guarded[key]
    # Keep the v2.0.1 presentation contract even after guarded enrichment.
    merged["privateFallback"] = True
    live_at = _parse_timestamp(guarded.get("freshness", {}).get("observedAt"))
    prior_at = _parse_timestamp(existing.get("progress", {}).get("observedAt"))
    if (state == "running" and ("phase" in guarded or "progress" in guarded)
            and live_at and (not prior_at or live_at >= prior_at)):
        for key in ("phase", "progress", "eta", "freshness", "etaScopes"):
            merged.pop(key, None)
            if key in guarded:
                merged[key] = guarded[key]
    if state != "running" or "eta" not in merged:
        merged["eta"] = guarded["eta"]
    if state != "running":
        merged.pop("etaScopes", None)
    if state != "running" or "freshness" not in merged:
        merged["freshness"] = guarded["freshness"]
    return merged


def _merge_guarded_private_runs(
    result: list[dict[str, Any]], private_rows: list[tuple[int, sqlite3.Row]],
    conn: sqlite3.Connection, *, now: datetime,
) -> list[dict[str, Any]]:
    records = _guarded_private_records(conn, private_rows=private_rows, now=now)
    if not records:
        return result
    by_run_key: dict[tuple[str, str], int] = {}
    by_run_dir: dict[tuple[str, str], int] = {}
    private_row_by_index: dict[int, sqlite3.Row] = {}
    for index, row in private_rows:
        private_row_by_index[index] = row
        repo_id = _row_value(row, "repo_id")
        if not isinstance(repo_id, str):
            continue
        run_key = _row_value(row, "run_key")
        if isinstance(run_key, str):
            by_run_key[(repo_id, run_key.casefold())] = index
        run_dir = _mobile_path_key(_row_value(row, "run_dir"))
        if run_dir is not None:
            by_run_dir[(repo_id, run_dir)] = index

    seen: set[tuple[str, str]] = set()
    new_items: list[dict[str, Any]] = []
    for record in records:
        repo_id = record["repo_id"]
        run_key = record["run_key"]
        run_dir = _mobile_path_key(record["run_dir"])
        identity = (repo_id, run_dir or run_key)
        if identity in seen:
            continue
        seen.add(identity)
        index = by_run_key.get((repo_id, run_key))
        if index is None and run_dir is not None:
            index = by_run_dir.get((repo_id, run_dir))
        if index is None and record["display_state"] not in {"running", "unknown"}:
            finished_at = _parse_timestamp(record.get("finished_at"))
            if finished_at is None or abs((now - finished_at).total_seconds()) > _GUARDED_TERMINAL_WINDOW_SECONDS:
                continue
        private_text = _row_value(private_row_by_index[index], "private_text") if index is not None else None
        item = _guarded_private_item(record, private_text=private_text, now=now)
        if index is None:
            new_items.append(item)
        else:
            result[index] = _merge_guarded_private_item(
                result[index], item, state=record["display_state"],
            )
    return (new_items + result)[:MAX_OVERVIEW_ITEMS]


def _run_items(
    conn: sqlite3.Connection,
    *,
    details: bool = False,
    private_runs: bool = False,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    enriched = details or private_runs
    observation_now = _as_utc(now)
    fields = "item.status,item.repo_id"
    if enriched:
        fields = "item.run_key," + fields
        fields += ", " + _optional_item_fields(
            conn, "bg_runs", (
                "run_dir", "started_at", "finished_at", "created_at", "updated_at",
                "progress_hint", "progress_at",
            )
        )
    rows = _joined_rows(
        conn,
        table="bg_runs",
        fields=fields,
        text_field="item.title",
        include_private_text=private_runs,
    )
    result = []
    private_rows: list[tuple[int, sqlite3.Row]] = []
    for row in rows:
        provenance = _provenance(row)
        if provenance == "public":
            title = _safe_text_title(row["public_text"]) or "运行"
            state = _safe_state(row["status"], _RUN_STATES)
        elif provenance == "private" and private_runs:
            title = _private_run_title(row)
            state = _safe_state(row["status"], _RUN_STATES)
        elif provenance == "private":
            title, state = _FIXED_PRIVATE_TITLE, _FIXED_PRIVATE_STATE
        else:
            title, state = _FIXED_UNKNOWN_TITLE, _FIXED_UNKNOWN_STATE
        item = _item(title, state)
        if details and provenance == "public":
            created_at = _first_canonical_timestamp(
                _row_value(row, "started_at"), _row_value(row, "created_at")
            )
            updated_at = _first_canonical_timestamp(
                _row_value(row, "finished_at"), _row_value(row, "updated_at")
            )
            _add_detail_fields(
                item,
                row,
                provenance=provenance,
                reference=_row_value(row, "run_key"),
                created_at=created_at,
                updated_at=updated_at,
            )
        elif details and provenance == "private" and private_runs:
            created_at = _first_canonical_timestamp(
                _row_value(row, "started_at"), _row_value(row, "created_at")
            )
            updated_at = _first_canonical_timestamp(
                _row_value(row, "finished_at"), _row_value(row, "updated_at")
            )
            _add_detail_fields(
                item,
                row,
                provenance=provenance,
                reference=_row_value(row, "run_key"),
                created_at=created_at,
                updated_at=updated_at,
                allow_private=True,
            )
            item.update(_private_run_observation(row, now=observation_now, state=state))
        result.append(item)
        if details and private_runs and provenance == "private":
            private_rows.append((len(result) - 1, row))
    if details and private_runs:
        result = _merge_guarded_private_runs(result, private_rows, conn, now=observation_now)
    return result


def _queue_items(conn: sqlite3.Connection, *, details: bool = False) -> list[dict[str, Any]]:
    fields = "item.status,item.repo_id"
    if details:
        fields = "item.queue_id," + fields
        fields += ", " + _optional_item_fields(conn, "gpu_queue", ("created_at", "updated_at"))
    rows = _joined_rows(
        conn, table="gpu_queue", fields=fields, text_field="item.title"
    )
    result = []
    for row in rows:
        provenance = _provenance(row)
        if provenance == "public":
            title = _safe_text_title(row["public_text"]) or "GPU 队列"
            state = _safe_state(row["status"], _QUEUE_STATES)
        elif provenance == "private":
            title, state = _FIXED_PRIVATE_TITLE, _FIXED_PRIVATE_STATE
        else:
            title, state = _FIXED_UNKNOWN_TITLE, _FIXED_UNKNOWN_STATE
        item = _item(title, state)
        if details and provenance == "public":
            _add_detail_fields(
                item,
                row,
                provenance=provenance,
                reference=_row_value(row, "queue_id"),
                created_at=_row_value(row, "created_at"),
                updated_at=_row_value(row, "updated_at"),
            )
        result.append(item)
    return result


def _disabled_notification_kinds(conn: sqlite3.Connection) -> set[str]:
    if not _table_exists(conn, "meta"):
        return set()
    rows = _rows(conn, "SELECT value FROM meta WHERE key='notify_kinds_disabled' LIMIT 1")
    if not rows or not isinstance(rows[0]["value"], str):
        return set()
    return {item.strip() for item in rows[0]["value"].split(",") if item.strip()}


def _alert_items(conn: sqlite3.Connection, *, details: bool = False) -> list[dict[str, Any]]:
    if not _table_exists(conn, "notifications"):
        return []
    disabled = _disabled_notification_kinds(conn)
    notification_columns = _table_columns(conn, "notifications") if details else set()
    created_projection = (
        "item.created_at AS alert_created_at"
        if "created_at" in notification_columns else "NULL AS alert_created_at"
    )
    task_columns = _table_columns(conn, "tasks") if _table_exists(conn, "tasks") else set()
    has_task_links = bool({"repo_id", "task_id"}.issubset(task_columns)) and _table_exists(conn, "repos")
    if has_task_links:
        rows = _rows(
            conn,
            f"SELECT item.kind,item.status,item.task_id,{created_projection},tasks.repo_id AS repo_id, "
            "CASE WHEN public_repo.repo_id IS NOT NULL THEN 1 ELSE 0 END AS public_repo, "
            "CASE WHEN known_repo.repo_id IS NOT NULL THEN 1 ELSE 0 END AS known_repo "
            "FROM notifications AS item "
            "LEFT JOIN tasks ON tasks.task_id=item.task_id "
            "LEFT JOIN repos AS public_repo "
            "ON public_repo.repo_id=tasks.repo_id AND public_repo.confidential=0 "
            "LEFT JOIN repos AS known_repo ON known_repo.repo_id=tasks.repo_id "
            "ORDER BY item.rowid DESC LIMIT ?",
            (MAX_OVERVIEW_ITEMS,),
        )
    else:
        rows = _rows(
            conn,
            f"SELECT kind,status,task_id,{created_projection},NULL AS repo_id,"
            "0 AS public_repo,0 AS known_repo "
            "FROM notifications AS item ORDER BY item.rowid DESC LIMIT ?",
            (MAX_OVERVIEW_ITEMS,),
        )
    result = []
    for row in rows:
        kind = row["kind"] if isinstance(row["kind"], str) else ""
        if kind in disabled:
            continue
        provenance = _provenance(row)
        if row["task_id"] is None and kind in _ALERT_TITLES:
            # The kind itself is a controlled source for system-level notices.
            provenance = "public"
        if provenance == "public":
            title = _ALERT_TITLES.get(kind, "系统告警")
            state = _safe_state(row["status"], _ALERT_STATES)
        elif provenance == "private":
            title, state = _FIXED_PRIVATE_TITLE, _FIXED_PRIVATE_STATE
        else:
            title, state = _FIXED_UNKNOWN_TITLE, _FIXED_UNKNOWN_STATE
        item = _item(title, state)
        if details and provenance == "public":
            _add_detail_fields(
                item,
                row,
                provenance=provenance,
                reference=_row_value(row, "task_id"),
                created_at=_row_value(row, "alert_created_at"),
            )
        result.append(item)

    # The pause marker's value can contain human text.  Read only its presence
    # and expose a fixed status.
    if _table_exists(conn, "meta"):
        paused = _rows(conn, "SELECT 1 FROM meta WHERE key='wechat_paused_at' LIMIT 1")
        if paused:
            result.append(_item("告警已暂停", "已暂停"))
    return result[:MAX_OVERVIEW_ITEMS]


def build_overview(
    conn: sqlite3.Connection,
    *,
    now: datetime | str | None = None,
    details: bool = False,
    private_runs: bool = False,
) -> dict[str, Any]:
    """Build the mobile view from an already-open DB.

    The default response is intentionally unchanged for existing paired
    clients.  ``details`` is an explicit representation opt-in, while
    ``private_runs`` is an independent credential-derived capability and is
    never inferred from the request header.
    """

    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row
    started = False
    if not conn.in_transaction:
        try:
            conn.execute("BEGIN")
            started = True
        except sqlite3.Error as exc:
            raise MobileError("business_db_unavailable") from exc
    observation_now = _as_utc(now)
    try:
        # ``now`` is deliberately generated here rather than read from business
        # metadata: the timestamp is the response generation time, not user text.
        result = {
            "updatedAt": _timestamp(observation_now),
            "tasks": _task_items(conn, details=details),
            "runs": _run_items(
                conn, details=details, private_runs=private_runs, now=observation_now,
            ),
            "queue": _queue_items(conn, details=details),
            "alerts": _alert_items(conn, details=details),
        }
    except BaseException:
        if started:
            conn.rollback()
        raise
    else:
        if started:
            conn.commit()
    return result


class MobileGateway:
    """Protocol-level gateway used by the HTTP handler and offline tests."""

    def __init__(
        self,
        business_db: str | Path | sqlite3.Connection,
        credentials_db: str | Path | CredentialStore,
    ) -> None:
        if not isinstance(business_db, sqlite3.Connection):
            credential_path = credentials_db.path if isinstance(credentials_db, CredentialStore) else credentials_db
            if _same_file(business_db, credential_path):
                raise MobileError("credentials_must_be_separate")
        self._owns_business = not isinstance(business_db, sqlite3.Connection)
        self.business_path = Path(business_db) if self._owns_business else None
        self.business = open_business_db(business_db) if self._owns_business else business_db
        self._owns_credentials = not isinstance(credentials_db, CredentialStore)
        self.credentials = (
            CredentialStore(credentials_db)
            if self._owns_credentials else credentials_db
        )
        self._business_lock = threading.RLock()
        self._assistant_api = None

    def assistant_api(self):
        from .mobile_api import AssistantAPI
        with self._business_lock:
            if self._assistant_api is None:
                self._assistant_api = AssistantAPI(self)
            return self._assistant_api

    def close(self) -> None:
        if self._assistant_api is not None:
            self._assistant_api.close()
        if self._owns_business:
            self.business.close()
        if self._owns_credentials:
            self.credentials.close()

    def exchange_pairing_code(self, code: str) -> str:
        token = self.credentials.consume_pairing_code(code)
        if token is None:
            raise PairingError()
        return token

    pair = exchange_pairing_code

    def overview(self, token: str, *, details: bool = False) -> dict[str, Any]:
        if not self.credentials.validate_token(token):
            raise AuthenticationError()
        with self._business_lock:
            private_runs = self.credentials.allows_private_runs(token)
            return build_overview(self.business, details=details, private_runs=private_runs)


class MobileHTTPServer(ThreadingHTTPServer):
    """IPv4-only HTTP server; HTTPS belongs to the fronting Funnel."""

    address_family = socket.AF_INET
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], gateway: MobileGateway):
        host, port = server_address
        if host != HOST:
            raise ValueError("loopback_only")
        if port not in (0, PORT):
            raise ValueError("fixed_port_only")
        self.gateway = gateway
        super().__init__((HOST, port), MobileRequestHandler)


class MobileRequestHandler(BaseHTTPRequestHandler):
    server: MobileHTTPServer
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:  # noqa: N802 - stdlib hook name
        super().setup()
        self.request.settimeout(HTTP_READ_TIMEOUT_SECONDS)

    # BaseHTTPRequestHandler logs request paths by default.  Suppressing it
    # prevents accidental query/header secrets from reaching a console or file.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib hook name
        return

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Do not let the threaded server print tracebacks containing request
        # metadata.  The client receives only the fixed protocol error below.
        return

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        bearer_challenge: bool = False,
        vary: str | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if vary is not None:
            self.send_header("Vary", vary)
        if bearer_challenge:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _path(self) -> str:
        parsed = urlsplit(self.path)
        # Query strings are unnecessary for both endpoints.  Rejecting them
        # also avoids ever reflecting a secret accidentally supplied in a URL.
        return parsed.path if not parsed.query and not parsed.fragment else ""

    def _read_json(
        self,
        limit: int = MAX_HTTP_BODY_BYTES,
        *,
        allow_empty: bool = False,
    ) -> dict[str, Any] | None:
        """Read one JSON object, with an opt-in empty-body compatibility path."""

        raw_length = self.headers.get("Content-Length")
        content_type = self.headers.get("Content-Type", "")
        has_transfer_encoding = self.headers.get("Transfer-Encoding") is not None
        valid_content_type = content_type.lower().split(";", 1)[0].strip() == "application/json"
        if has_transfer_encoding:
            return None
        if raw_length is None:
            if allow_empty and (not content_type or valid_content_type):
                return {}
            return None
        if not valid_content_type:
            return None
        try:
            length = int(raw_length)
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        if length == 0 and allow_empty:
            return {}
        try:
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, OSError):
            return None
        return payload if isinstance(payload, dict) else None

    def _authorization_token(self) -> str | None:
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1:
            return None
        value = values[0]
        if not isinstance(value, str) or not value.startswith("Bearer "):
            return None
        token = value[7:]
        return token if token and " " not in token and "\t" not in token else None

    def do_POST(self) -> None:  # noqa: N802 - stdlib hook name
        if self.path.startswith("/mobile/v2/"):
            self._assistant_request("POST")
            return
        if self._path() != PAIR_PATH:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        payload = self._read_json()
        code = payload.get("code") if payload is not None else None
        if payload is None or set(payload) != {"code"} or not isinstance(code, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
            return
        try:
            token = self.server.gateway.exchange_pairing_code(code)
        except PairingError:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "pairing_invalid"})
            return
        except MobileError:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "service_unavailable"})
            return
        # The token is returned exactly once to the caller and is never written
        # to the credential database or server logs.
        self._send_json(HTTPStatus.OK, {"token": token})

    def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
        if self.path.startswith("/mobile/v2/"):
            self._assistant_request("GET")
            return
        if self._path() != OVERVIEW_PATH:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        token = self._authorization_token()
        if token is None:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized"},
                bearer_challenge=True,
                vary=f"Authorization, {OVERVIEW_DETAILS_HEADER}",
            )
            return
        detail_headers = self.headers.get_all(OVERVIEW_DETAILS_HEADER, [])
        details = len(detail_headers) == 1 and detail_headers[0] == OVERVIEW_DETAILS_VALUE
        try:
            payload = (
                self.server.gateway.overview(token, details=True)
                if details else self.server.gateway.overview(token)
            )
        except AuthenticationError:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized"},
                bearer_challenge=True,
                vary=f"Authorization, {OVERVIEW_DETAILS_HEADER}",
            )
            return
        except MobileError:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "service_unavailable"},
                vary=f"Authorization, {OVERVIEW_DETAILS_HEADER}",
            )
            return
        self._send_json(HTTPStatus.OK, payload, vary=f"Authorization, {OVERVIEW_DETAILS_HEADER}")

    def _assistant_request(self, method: str) -> None:
        from .mobile_api import ApiError
        try:
            token = self._authorization_token()
            if not token:
                raise AuthenticationError()
            gateway = self.server.gateway
            if method == "POST" and self.path in ("/mobile/v2/peer/claim", "/mobile/v2/peer/reply",
                                                  "/mobile/v2/peer/forward", "/mobile/v2/peer/partners"):
                if not token.startswith("labops_peer_"):
                    raise AuthenticationError()
                body = self._read_json(64 * 1024)
                if body is None:
                    raise ApiError(400, "invalid_request")
                result = gateway.assistant_api().relay.peer(
                    token, self.path.rsplit("/", 1)[1], body, gateway.credentials.device_active)
                self._send_json(200, result)
                return
            device = gateway.credentials.assistant_device(token)
            if method == "GET" and self.path == "/mobile/v2/capabilities":
                self._send_json(200, {"assistant": device is not None})
                return
            if device is None:
                raise ApiError(403, "assistant_pairing_required")
            allow_empty_push_unregistration = method == "POST" and self.path == "/mobile/v2/push/unregister"
            body = (self._read_json(64 * 1024, allow_empty=allow_empty_push_unregistration)
                    if method == "POST" else {})
            if body is None:
                raise ApiError(400, "invalid_request")
            result = gateway.assistant_api().handle(device, method, self.path, body)
            self._send_json(200, result)
        except AuthenticationError:
            self._send_json(401, {"error": "unauthorized"}, bearer_challenge=True)
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.code})
        except (OSError, sqlite3.Error, MobileError):
            self._send_json(503, {"error": "service_unavailable"})

    def do_PUT(self) -> None:  # noqa: N802 - stdlib hook name
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"})

    do_PATCH = do_PUT
    do_DELETE = do_PUT


def create_server(
    business_db: str | Path | sqlite3.Connection,
    credentials_db: str | Path | CredentialStore,
    *,
    port: int = PORT,
) -> MobileHTTPServer:
    """Create the loopback server.

    ``port=0`` is accepted solely for offline tests; the CLI's ``serve`` path
    always uses the fixed production port 18741.
    """

    gateway = MobileGateway(business_db, credentials_db)
    try:
        server = MobileHTTPServer((HOST, port), gateway)
        api = gateway.assistant_api()
        if any((api.root / name).is_file() for name in ("inbox.sqlite3","push.sqlite3")):
            api.start_reminders()
        return server
    except Exception:
        gateway.close()
        raise


def serve(
    *,
    business_db: str | Path | None = None,
    credentials_db: str | Path | None = None,
    pair: bool = False,
    assistant: bool = False,
) -> None:
    """Run the fixed loopback HTTP service until interrupted.

    ``pair`` is intentionally opt-in.  When requested, the one-time code is
    generated only after the business database has opened and the listening
    socket has been bound, then printed once with the startup record.
    """

    if assistant and not pair:
        raise MobileError("assistant_requires_pair")
    business_path = Path(business_db) if business_db is not None else _default_business_db()
    credentials_path = Path(credentials_db) if credentials_db is not None else _default_credentials_db()
    server = create_server(business_path, credentials_path, port=PORT)
    try:
        startup = {"ok": True, "host": HOST, "port": PORT}
        if pair:
            credentials = server.gateway.credentials
            code = credentials.issue_pairing_code(assistant=True) if assistant else credentials.issue_pairing_code()
            startup["pair"] = code.as_dict()
        print(json.dumps(startup, separators=(",", ":")), flush=True)
        server.serve_forever()
    finally:
        server.server_close()
        server.gateway.close()


def _default_business_db() -> Path:
    return labops_home() / "labops.db"


def _default_credentials_db() -> Path:
    return labops_home() / "mobile-credentials.db"


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    """Register mobile subcommands on a standalone or parent parser."""

    if parser is None:
        parser = argparse.ArgumentParser(prog="python -m labops.mobile")
    sub = parser.add_subparsers(dest="mobile_command", required=True, parser_class=type(parser))

    pair = sub.add_parser("pair", help="locally create a one-time pairing code")
    pair.add_argument("--credentials-db", "--credentials", dest="credentials_db")
    pair.add_argument("--ttl", type=int, default=DEFAULT_PAIRING_TTL_SECONDS, dest="ttl_seconds")
    pair.add_argument("--assistant", action="store_true", help="grant assistant access to this pairing only")

    revoke = sub.add_parser("revoke", help="locally revoke all mobile credentials")
    revoke.add_argument("--all", action="store_true", dest="revoke_all", required=True)
    revoke.add_argument("--credentials-db", "--credentials", dest="credentials_db")

    devices = sub.add_parser("private-runs", help="manage per-phone read access to private run summaries locally")
    choice = devices.add_mutually_exclusive_group()
    choice.add_argument("--allow", metavar="DEVICE")
    choice.add_argument("--deny", metavar="DEVICE")
    devices.add_argument("--credentials-db", "--credentials", dest="credentials_db")

    runs = sub.add_parser("assistant-runs", help="share read-only training summaries with a paired phone's assistant")
    runs.add_argument("--device", help="paired assistant ID (defaults to the sole active assistant)")
    runs.add_argument("--credentials-db", dest="credentials_db")
    choice = runs.add_mutually_exclusive_group()
    choice.add_argument("--allow", metavar="REPO")
    choice.add_argument("--deny", metavar="REPO")

    share = sub.add_parser("thread-share", help="manage read-only project conversation history for a paired assistant")
    share.add_argument("--device", help="paired assistant device ID (defaults to the sole active assistant)")
    choice = share.add_mutually_exclusive_group()
    choice.add_argument("--allow", metavar="REPO")
    choice.add_argument("--deny", metavar="REPO")
    share.add_argument("--claude-session", metavar="HOST_SESSION", help="share only the named Claude Desktop conversation")
    share.add_argument("--credentials-db", "--credentials", dest="credentials_db")
    share.add_argument("--business-db", "--db", dest="business_db")

    enable = sub.add_parser("enable-assistant", help="locally enable the assistant for an existing paired phone")
    enable.add_argument("device", help="device fingerprint from mobile private-runs")
    enable.add_argument("--credentials-db", "--credentials", dest="credentials_db")

    mode = sub.add_parser("handoff-mode", help="read or change dispatch mode for one paired Codex chat")
    mode.add_argument("--device-id", required=True)
    mode.add_argument("--target-id", required=True)
    mode.add_argument("--mode", choices=("view-only", "send"))

    for name, help_text in (("codex-poll", "find an authorized phone message for a desktop chat"),
                            ("codex-receipt", "publish a verified desktop reply in its original phone chat")):
        route = sub.add_parser(name, help=help_text)
        route.add_argument("--device-id", required=True)
        route.add_argument("--target-id", required=True)
        route.add_argument("--wait-seconds", type=int, default=0,
                           help="wait up to 300 seconds for this queue or reply")
        if name == "codex-receipt":
            route.add_argument("--request-id", required=True)
        else:
            route.add_argument("--since")

    serve_parser = sub.add_parser("serve", help="serve the loopback-only mobile gateway")
    serve_parser.add_argument("--business-db", "--db", dest="business_db")
    serve_parser.add_argument("--credentials-db", "--credentials", dest="credentials_db")
    serve_parser.add_argument("--assistant", action="store_true", help="grant assistant access with --pair")
    serve_parser.add_argument(
        "--pair", action="store_true",
        help="issue one one-time pairing code after the local port is bound",
    )
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    try:
        if args.mobile_command == "handoff-mode":
            from .mobile_api import ApiError
            from .mobile_app_delivery import _active
            from .mobile_native import AppBindingStore, NativeDeliveryError
            from .mobile_relay import Relay
            root = _default_credentials_db().with_suffix(".db.assistant")
            if not _active(root, args.device_id):
                raise MobileError("assistant_pairing_required")
            try:
                bound = any(b["connector"] == "codex_app" and b["deviceId"] == args.device_id
                            and b["targetId"] == args.target_id for b in AppBindingStore(root).read()["bindings"])
                if not bound:
                    raise MobileError("codex_app_binding_required")
                relay = Relay(root)
                if args.mode is not None:
                    relay.set_view_only(args.device_id, args.target_id, args.mode == "view-only")
                return {"mode": "view-only" if relay.is_view_only(args.device_id, args.target_id) else "send"}
            except (ApiError, NativeDeliveryError) as exc:
                raise MobileError(exc.code) from exc
        if args.mobile_command == "codex-poll":
            from .mobile_app_queue import wait_for_queue
            from .mobile_native import NativeDeliveryError
            root = _default_credentials_db().with_suffix(".db.assistant")
            try:
                return wait_for_queue(root, _default_business_db(), device_id=args.device_id,
                                      target_id=args.target_id, since=args.since, wait_seconds=args.wait_seconds)
            except NativeDeliveryError as exc:
                raise MobileError(exc.code) from exc
        if args.mobile_command == "codex-receipt":
            from .mobile_app_delivery import record_phone_receipt
            if not 0 <= args.wait_seconds <= 300:
                raise MobileError("invalid_wait_seconds")
            deadline = time.monotonic() + args.wait_seconds
            with closing(open_business_db(_default_business_db())) as conn:
                while True:
                    receipt = record_phone_receipt(conn, args.request_id,
                                                   device_id=args.device_id, target_id=args.target_id)
                    remaining = deadline - time.monotonic()
                    if receipt["state"] not in {"SENT", "SENDING"} or remaining <= 0:
                        return receipt
                    time.sleep(min(3.0, remaining))
        if args.mobile_command == "pair":
            path = Path(args.credentials_db) if args.credentials_db else _default_credentials_db()
            with CredentialStore(path) as store:
                return store.issue_pairing_code(ttl_seconds=args.ttl_seconds, assistant=args.assistant).as_dict()
        if args.mobile_command == "revoke":
            path = Path(args.credentials_db) if args.credentials_db else _default_credentials_db()
            with CredentialStore(path) as store:
                if args.revoke_all:
                    return {"revoked": store.revoke_all()}
                raise MobileError("usage")
        if args.mobile_command == "private-runs":
            path = Path(args.credentials_db) if args.credentials_db else _default_credentials_db()
            with CredentialStore(path) as store:
                if args.allow is not None or args.deny is not None:
                    device = args.allow if args.allow is not None else args.deny
                    store.set_private_run_access(device, enabled=args.allow is not None)
                return {"devices": store.private_run_devices()}
        if args.mobile_command == "assistant-runs":
            path = Path(args.credentials_db) if args.credentials_db else _default_credentials_db()
            if not path.is_file():
                raise MobileError("assistant_pairing_required")
            with CredentialStore(path) as store:
                devices = store.active_assistant_devices()
                device = args.device
                if device is None and len(devices) == 1:
                    device = devices[0]
                if device not in devices:
                    raise MobileError("specify_device" if device is None and devices else "assistant_pairing_required")
                if args.allow is not None or args.deny is not None:
                    store.set_assistant_run_project(device, args.allow if args.allow is not None else args.deny,
                                                    enabled=args.allow is not None)
                return {"projects": list(store.assistant_run_projects(device))}
        if args.mobile_command == "thread-share":
            from .mobile_api import ApiError
            from .mobile_thread_shares import (
                ThreadShareHost, list_claude_session_shares, list_project_shares,
                set_claude_session_share, set_project_share,
            )
            credentials = Path(args.credentials_db) if args.credentials_db else _default_credentials_db()
            business = Path(args.business_db) if args.business_db else _default_business_db()
            if not credentials.is_file():
                raise MobileError("assistant_pairing_required")
            with closing(MobileGateway(business, credentials)) as gateway:
                devices = gateway.credentials.active_assistant_devices()
                device = args.device
                if not device:
                    if len(devices) != 1:
                        raise MobileError("specify_device" if devices else "assistant_pairing_required")
                    device = devices[0]
                host = ThreadShareHost(credentials.parent / (credentials.name + ".assistant"), gateway)
                try:
                    if args.claude_session:
                        if not (args.allow or args.deny):
                            raise MobileError("specify_project")
                        set_claude_session_share(host, device, args.allow or args.deny, args.claude_session,
                                                 enabled=bool(args.allow))
                    elif args.allow or args.deny:
                        set_project_share(host, device, args.allow or args.deny, enabled=bool(args.allow))
                    return {"projects": list_project_shares(host, device),
                            "claudeSessions": list_claude_session_shares(host, device)}
                except ApiError as exc:
                    raise MobileError(exc.code) from exc
        if args.mobile_command == "enable-assistant":
            path = Path(args.credentials_db) if args.credentials_db else _default_credentials_db()
            with CredentialStore(path) as store:
                store.enable_assistant(args.device)
            return {"device": args.device, "assistant": True}
        if args.mobile_command == "serve":
            serve(
                business_db=args.business_db,
                credentials_db=args.credentials_db,
                pair=getattr(args, "pair", False),
                **({"assistant": True} if getattr(args, "assistant", False) else {}),
            )
            return {}
        raise MobileError("usage")
    except (OSError, sqlite3.Error) as exc:
        raise MobileError("service_unavailable") from exc


def main(argv: Iterable[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(list(argv) if argv is not None else None)
        result = dispatch(args)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, separators=(",", ":")))
        return 0
    except MobileError as exc:
        print(json.dumps({"ok": False, "error": exc.code}, separators=(",", ":")))
        return 3
    except (OSError, sqlite3.Error):
        # Do not expose paths, SQL, or platform errors from a CLI invocation.
        print(json.dumps({"ok": False, "error": "service_unavailable"}, separators=(",", ":")))
        return 10
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error": "interrupted"}, separators=(",", ":")))
        return 130


if __name__ == "__main__":
    sys.exit(main())

