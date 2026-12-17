"""Controlled experiment operations exposed to the mobile v2 gateway.

This module is deliberately a control *adapter*, not a launcher.  A template
is registered by trusted server code and contains a repository-local
PowerShell entrypoint plus a typed parameter schema.  Mobile requests can only
refer to that registered template; they never provide a command, argv, path,
environment, or launcher.  Queue state remains authoritative in ``gpuq`` and
actual process ownership remains with the host's background-run adapter.

The HTTP class at the end is intentionally standalone so ``mobile_api.py`` can
mount it without importing control behaviour into the read-only monitor path.
Authentication and assistant pairing still belong to the outer mobile API;
this module adds the independent device/project grant check.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import parse_qsl, urlsplit

from . import gpuq
from .canon import canonical_json
from .db import connect, tx
from .errors import IllegalTransition, ValidationError
from .mobile_monitor import compare_short_control
from .tasks import repo_row


EXPERIMENT_API_VERSION = "2.0"
EXPERIMENT_PATH = "/mobile/v2/experiments"
EXPERIMENT_ACTORS = frozenset({"codex", "opus", "gemini"})
# ``secretary`` is a host-owned direct-fallback/audit identity. It is not a
# general experiment actor, so the preferred actor/grant matrix above stays
# unchanged; only an explicitly enabled fallback may use it.
FALLBACK_ACTORS = EXPERIMENT_ACTORS | {"secretary"}
EXPERIMENT_OPERATIONS = frozenset({
    "view", "enqueue", "cancel", "start", "stop", "retry", "resume", "priority", "evidence",
})
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
TEMPLATE_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
PARAMETER_NAME_RE = re.compile(r"^[a-z][A-Za-z0-9_]{0,31}$")
CHECKPOINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
RUN_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
SAFE_TEXT_RE = re.compile(
    r"(?ix)(?:[A-Za-z]:[\\/]|\\\\|(?:^|\s)--[A-Za-z0-9_-]+|"
    r"(?:^|\s)(?:python|python3|pwsh|powershell|cmd|bash|sh)(?:\.exe)?(?:\s|$)|"
    r"(?:api[ _-]*key|access[ _-]*token|authorization|bearer|password|passwd|"
    r"private[ _-]*key|credential|secret|token)\b|https?://|\.env\b|\.pem\b|\.key\b)"
)
FORBIDDEN_CONTROL_FIELDS = frozenset({
    "entrypoint", "scriptPath", "argv", "args", "command", "shell", "env",
    "environment", "workingDirectory", "runDirectory", "launcher", "program",
})
MAX_PRIORITY = 100
MIN_PRIORITY = -100
WAITING_QUEUE_STATES = frozenset({"DRAFT", "QUEUED", "ASKED", "WAIT_MANUAL", "WAIT_AUTO"})
_UTC = timezone.utc


def _utc_now() -> datetime:
    return datetime.now(_UTC)


def _as_utc(value: datetime | str | None) -> datetime:
    if value is None:
        return _utc_now()
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ExperimentError("clock_invalid", status=503) from exc
    else:
        raise ExperimentError("clock_invalid", status=503)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_UTC)
    return parsed.astimezone(_UTC)


def _timestamp(value: datetime | str | None = None) -> str:
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _identifier(value: Any, *, field_name: str, maximum: int = 128) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value) or len(value) > maximum:
        raise ExperimentError(f"invalid_{field_name}")
    return value


def _request_id(value: Any) -> str:
    if not isinstance(value, str) or not REQUEST_ID_RE.fullmatch(value):
        raise ExperimentError("invalid_request_id")
    return value


def _public_run_id(value: Any) -> str | None:
    if isinstance(value, str) and ID_RE.fullmatch(value):
        return value[:12]
    return None


def _safe_text(value: Any, *, field_name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ExperimentError(f"invalid_{field_name}")
    if "\x00" in value or "\r" in value or "\n" in value or SAFE_TEXT_RE.search(value):
        raise ExperimentError(f"invalid_{field_name}")
    return value.strip()


def _safe_relative(value: Any, *, field_name: str, suffix: str | None = None) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ExperimentError(f"invalid_{field_name}")
    normalized = value.replace("\\", "/")
    windows = PureWindowsPath(value)
    posix = PurePosixPath(normalized)
    if windows.is_absolute() or windows.drive or posix.is_absolute() or ".." in posix.parts:
        raise ExperimentError(f"invalid_{field_name}")
    if suffix and posix.suffix.casefold() != suffix.casefold():
        raise ExperimentError(f"invalid_{field_name}")
    return "/".join(posix.parts)


class ExperimentError(Exception):
    """Expected, safe error at the mobile control boundary."""

    def __init__(self, code: str, *, status: int = 400, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class ParameterSpec:
    """A server-owned, JSON-safe typed parameter declaration."""

    name: str
    kind: str
    required: bool = True
    default: Any = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple[Any, ...] = ()
    max_length: int = 128
    pattern: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not PARAMETER_NAME_RE.fullmatch(self.name):
            raise ExperimentError("invalid_parameter_schema")
        if self.kind not in {"int", "float", "bool", "string", "enum"}:
            raise ExperimentError("invalid_parameter_schema")
        if not isinstance(self.required, bool):
            raise ExperimentError("invalid_parameter_schema")
        if isinstance(self.max_length, bool) or not isinstance(self.max_length, int) or not 1 <= self.max_length <= 512:
            raise ExperimentError("invalid_parameter_schema")
        for value in (self.minimum, self.maximum):
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                raise ExperimentError("invalid_parameter_schema")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ExperimentError("invalid_parameter_schema")
        if not isinstance(self.choices, tuple) or not self.choices:
            if self.kind == "enum":
                raise ExperimentError("invalid_parameter_schema")
        if self.kind != "enum" and self.choices:
            raise ExperimentError("invalid_parameter_schema")
        if self.pattern is not None:
            if self.kind != "string" or not isinstance(self.pattern, str) or len(self.pattern) > 128:
                raise ExperimentError("invalid_parameter_schema")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ExperimentError("invalid_parameter_schema") from exc
        if self.required and self.default is not None:
            raise ExperimentError("invalid_parameter_schema")
        if not self.required and self.default is not None:
            self._coerce(self.default)
        if self.kind == "enum":
            for choice in self.choices:
                if isinstance(choice, (dict, list, tuple, set)) or isinstance(choice, bool) and self.kind != "bool":
                    raise ExperimentError("invalid_parameter_schema")
                if isinstance(choice, str):
                    _safe_text(choice, field_name="parameter_choice", maximum=self.max_length)

    def _coerce(self, value: Any) -> Any:
        if self.kind == "bool":
            if type(value) is not bool:
                raise ExperimentError("invalid_parameter_value")
            return value
        if self.kind == "int":
            if type(value) is not int:
                raise ExperimentError("invalid_parameter_value")
            number: int | float = value
        elif self.kind == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ExperimentError("invalid_parameter_value")
            number = float(value)
        elif self.kind == "string":
            if (not isinstance(value, str) or len(value) > self.max_length or "\x00" in value
                    or "/" in value or "\\" in value):
                raise ExperimentError("invalid_parameter_value")
            if "\r" in value or "\n" in value or SAFE_TEXT_RE.search(value):
                raise ExperimentError("invalid_parameter_value")
            if self.pattern and re.fullmatch(self.pattern, value) is None:
                raise ExperimentError("invalid_parameter_value")
            return value
        else:
            if value not in self.choices:
                raise ExperimentError("invalid_parameter_value")
            if isinstance(value, str):
                _safe_text(value, field_name="parameter_value", maximum=self.max_length)
            return value
        if self.minimum is not None and number < self.minimum:
            raise ExperimentError("parameter_below_minimum")
        if self.maximum is not None and number > self.maximum:
            raise ExperimentError("parameter_above_maximum")
        return number

    def coerce(self, value: Any) -> Any:
        try:
            return self._coerce(value)
        except ExperimentError:
            raise
        except Exception as exc:
            raise ExperimentError("invalid_parameter_value") from exc

    def as_contract(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "name": self.name, "type": self.kind, "required": self.required,
        }
        if self.default is not None:
            result["default"] = self.default
        if self.minimum is not None:
            result["minimum"] = self.minimum
        if self.maximum is not None:
            result["maximum"] = self.maximum
        if self.choices:
            result["choices"] = list(self.choices)
        if self.pattern:
            result["pattern"] = self.pattern
        return result


@dataclass(frozen=True)
class ExperimentTemplate:
    """A trusted repository-local experiment definition.

    ``entrypoint`` and ``config_paths`` are never accepted from mobile input.
    They are kept here only so the server can derive the queue registration.
    """

    template_id: str
    repo_id: str
    title: str
    entrypoint: str
    context: str
    run_prefix: str
    parameters: tuple[ParameterSpec, ...] = ()
    config_paths: tuple[str, ...] = ()
    context_commit: str | None = None
    parameter_transport: str | None = None
    supports_resume: bool = False
    resume_parameter: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.template_id, str) or not TEMPLATE_ID_RE.fullmatch(self.template_id):
            raise ExperimentError("invalid_template_schema")
        _identifier(self.repo_id, field_name="repo_id")
        _safe_text(self.title, field_name="template_title", maximum=120)
        object.__setattr__(self, "entrypoint", _safe_relative(self.entrypoint, field_name="template_entrypoint", suffix=".ps1"))
        _safe_text(self.context, field_name="template_context", maximum=600)
        if not isinstance(self.run_prefix, str) or not RUN_PREFIX_RE.fullmatch(self.run_prefix):
            raise ExperimentError("invalid_template_schema")
        if (not isinstance(self.parameters, tuple)
                or not all(isinstance(spec, ParameterSpec) for spec in self.parameters)
                or len({spec.name for spec in self.parameters}) != len(self.parameters)):
            raise ExperimentError("invalid_template_schema")
        transport = self.parameter_transport
        if transport is None:
            # A parameterized template defaults to Codex orchestration.  A
            # traditional fixed entrypoint may direct-fallback only when it
            # has no typed parameters at all.
            transport = "codex" if self.parameters else "none"
        if transport not in {"none", "codex", "queue_context"}:
            raise ExperimentError("invalid_template_schema")
        if self.parameters and transport == "none":
            raise ExperimentError("parameter_transport_required")
        if not self.parameters and transport != "none":
            raise ExperimentError("invalid_template_schema")
        object.__setattr__(self, "parameter_transport", transport)
        normalized_configs = tuple(_safe_relative(path, field_name="template_config_path") for path in self.config_paths)
        if len(set(normalized_configs)) != len(normalized_configs) or len(normalized_configs) > 10:
            raise ExperimentError("invalid_template_schema")
        object.__setattr__(self, "config_paths", normalized_configs)
        if self.context_commit is not None and not re.fullmatch(r"(?i)(?:[0-9a-f]{40}|[0-9a-f]{64})", self.context_commit):
            raise ExperimentError("invalid_template_schema")
        if not isinstance(self.supports_resume, bool):
            raise ExperimentError("invalid_template_schema")
        if self.supports_resume:
            if not isinstance(self.resume_parameter, str) or self.resume_parameter not in {spec.name for spec in self.parameters}:
                raise ExperimentError("invalid_template_schema")
            spec = self.parameter(self.resume_parameter)
            if spec.kind != "string":
                raise ExperimentError("invalid_template_schema")
        elif self.resume_parameter is not None:
            raise ExperimentError("invalid_template_schema")

    def parameter(self, name: str) -> ParameterSpec:
        for spec in self.parameters:
            if spec.name == name:
                return spec
        raise ExperimentError("invalid_resume_parameter")

    def normalise_params(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, Mapping):
            raise ExperimentError("invalid_parameters")
        known = {spec.name: spec for spec in self.parameters}
        extras = set(params) - set(known)
        if extras:
            raise ExperimentError("unknown_parameter")
        result: dict[str, Any] = {}
        for spec in self.parameters:
            if spec.name in params:
                result[spec.name] = spec.coerce(params[spec.name])
            elif spec.required:
                raise ExperimentError("missing_parameter")
            elif spec.default is not None:
                result[spec.name] = spec.coerce(spec.default)
        return result

    def as_contract(self) -> dict[str, Any]:
        return {
            "templateId": self.template_id,
            "repoId": self.repo_id,
            "title": self.title,
            "parameters": [spec.as_contract() for spec in self.parameters],
            "parameterTransport": self.parameter_transport,
            "supportsResume": self.supports_resume,
        }


class TemplateRegistry:
    """Process-local registry populated by trusted code, never by HTTP."""

    def __init__(self, templates: Sequence[ExperimentTemplate] = ()) -> None:
        self._lock = threading.RLock()
        self._templates: dict[str, ExperimentTemplate] = {}
        for template in templates:
            self.register(template)

    def register(self, template: ExperimentTemplate) -> ExperimentTemplate:
        if not isinstance(template, ExperimentTemplate):
            raise ExperimentError("invalid_template_schema")
        with self._lock:
            if template.template_id in self._templates:
                raise ExperimentError("template_already_registered", status=409)
            self._templates[template.template_id] = template
        return template

    def get(self, template_id: str) -> ExperimentTemplate:
        with self._lock:
            template = self._templates.get(template_id)
        if template is None:
            raise ExperimentError("template_not_found", status=404)
        return template

    def list(self, *, repo_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            values = tuple(self._templates.values())
        return [template.as_contract() for template in sorted(values, key=lambda item: item.template_id)
                if repo_id is None or template.repo_id == repo_id]


@dataclass(frozen=True)
class ProjectGrant:
    grant_id: str
    repo_id: str
    operations: tuple[str, ...]
    preferred_actor: str
    fallback_actor: str | None
    allow_fallback: bool
    expires_at: str


class GrantStore:
    """Hash-only device/project grants plus mobile operation metadata.

    This store is intentionally separate from the business DB.  Device IDs
    and request payloads are never persisted in cleartext.  Queue state itself
    remains in ``gpu_queue``; the sidecar only records ownership/template
    metadata needed to authorize future operations.
    """

    def __init__(self, path: str | Path = ":memory:", *, clock: Callable[[], datetime | str] | None = None) -> None:
        self._in_memory = str(path) == ":memory:"
        self.path = Path(path) if not self._in_memory else Path(":memory:")
        if not self._in_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or _utc_now
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            ":memory:" if self._in_memory else str(self.path),
            isolation_level=None, timeout=5.0, check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mobile_project_grants(
                grant_id TEXT PRIMARY KEY, device_hash TEXT NOT NULL, repo_id TEXT NOT NULL,
                operations_json TEXT NOT NULL, preferred_actor TEXT NOT NULL,
                fallback_actor TEXT, allow_fallback INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_mobile_grants_device_repo
                ON mobile_project_grants(device_hash,repo_id,expires_at);
            CREATE TABLE IF NOT EXISTS mobile_experiment_ops(
                device_hash TEXT NOT NULL, request_id TEXT NOT NULL, kind TEXT NOT NULL,
                payload_hash TEXT NOT NULL, status TEXT NOT NULL, response_json TEXT,
                error_code TEXT, error_status INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(device_hash,request_id)
            );
            CREATE TABLE IF NOT EXISTS mobile_experiment_queue(
                queue_id TEXT PRIMARY KEY, device_hash TEXT NOT NULL, repo_id TEXT NOT NULL,
                template_id TEXT NOT NULL, params_json TEXT NOT NULL, priority INTEGER NOT NULL,
                actor TEXT NOT NULL, fallback_used INTEGER NOT NULL DEFAULT 0,
                retry_of TEXT, resume_of TEXT, request_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_mobile_exp_queue_device
                ON mobile_experiment_queue(device_hash,repo_id,priority,created_at);
            CREATE TABLE IF NOT EXISTS mobile_tuning_evidence(
                evidence_id TEXT PRIMARY KEY, device_hash TEXT NOT NULL, repo_id TEXT NOT NULL,
                queue_id TEXT, result_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            """
        )
        op_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(mobile_experiment_ops)")}
        if "error_status" not in op_columns:
            self.conn.execute("ALTER TABLE mobile_experiment_ops ADD COLUMN error_status INTEGER")
        queue_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(mobile_experiment_queue)")}
        if "request_id" not in queue_columns:
            self.conn.execute("ALTER TABLE mobile_experiment_queue ADD COLUMN request_id TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def device_hash(device_id: str) -> str:
        if not isinstance(device_id, str) or not device_id or len(device_id) > 256:
            raise ExperimentError("unauthorized", status=401)
        return hashlib.sha256(device_id.encode("utf-8")).hexdigest()

    def create_grant(self, device_id: str, repo_id: str, operations: Sequence[str], *,
                     ttl_seconds: int = 24 * 60 * 60, preferred_actor: str = "codex",
                     fallback_actor: str | None = "secretary", allow_fallback: bool = True) -> dict[str, Any]:
        device_hash = self.device_hash(device_id)
        _identifier(repo_id, field_name="repo_id")
        if not isinstance(operations, Sequence) or isinstance(operations, (str, bytes)):
            raise ExperimentError("invalid_grant")
        if not all(isinstance(operation, str) for operation in operations):
            raise ExperimentError("invalid_grant")
        normalized = tuple(sorted(set(operations)))
        if not normalized or set(normalized) - EXPERIMENT_OPERATIONS:
            raise ExperimentError("invalid_grant")
        if preferred_actor not in EXPERIMENT_ACTORS:
            raise ExperimentError("invalid_grant")
        if fallback_actor is not None and fallback_actor not in FALLBACK_ACTORS:
            raise ExperimentError("invalid_grant")
        if not isinstance(allow_fallback, bool) or (allow_fallback and fallback_actor is None):
            raise ExperimentError("invalid_grant")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 365 * 24 * 60 * 60:
            raise ExperimentError("invalid_grant")
        created = _timestamp(self._clock())
        expires = _timestamp(_as_utc(self._clock()) + timedelta(seconds=ttl_seconds))
        grant_id = "grant_" + secrets.token_hex(12)
        with self._lock, tx(self.conn):
            self.conn.execute(
                "INSERT INTO mobile_project_grants(grant_id,device_hash,repo_id,operations_json,"
                "preferred_actor,fallback_actor,allow_fallback,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (grant_id, device_hash, repo_id, canonical_json(list(normalized)).decode(),
                 preferred_actor, fallback_actor, int(allow_fallback), created, expires),
            )
        return {
            "grantId": grant_id, "repoId": repo_id, "operations": list(normalized),
            "preferredActor": preferred_actor, "fallbackActor": fallback_actor,
            "allowFallback": allow_fallback, "expiresAt": expires,
        }

    def revoke(self, grant_id: str) -> bool:
        _identifier(grant_id, field_name="grant_id")
        with self._lock, tx(self.conn):
            cursor = self.conn.execute(
                "UPDATE mobile_project_grants SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL",
                (_timestamp(self._clock()), grant_id),
            )
        return cursor.rowcount == 1

    def authorize(self, device_id: str, repo_id: str, operation: str, *, now_value: str | None = None) -> ProjectGrant:
        device_hash = self.device_hash(device_id)
        _identifier(repo_id, field_name="repo_id")
        if operation not in EXPERIMENT_OPERATIONS:
            raise ExperimentError("invalid_operation")
        current = now_value or _timestamp(self._clock())
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM mobile_project_grants WHERE device_hash=? AND repo_id=? "
                "AND revoked_at IS NULL ORDER BY expires_at DESC LIMIT 1",
                (device_hash, repo_id),
            ).fetchone()
        if row is None or row["expires_at"] <= current:
            raise ExperimentError("project_grant_required", status=403)
        try:
            operations = tuple(json.loads(row["operations_json"]))
        except (TypeError, json.JSONDecodeError):
            raise ExperimentError("project_grant_required", status=403) from None
        if operation not in operations:
            raise ExperimentError("operation_not_granted", status=403)
        return ProjectGrant(
            grant_id=row["grant_id"], repo_id=repo_id, operations=operations,
            preferred_actor=row["preferred_actor"], fallback_actor=row["fallback_actor"],
            allow_fallback=bool(row["allow_fallback"]), expires_at=row["expires_at"],
        )

    def device_active(self, device_id: str, *, now_value: str | None = None) -> bool:
        device_hash = self.device_hash(device_id)
        current = now_value or _timestamp(self._clock())
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM mobile_project_grants WHERE device_hash=? AND revoked_at IS NULL "
                "AND expires_at>? LIMIT 1", (device_hash, current),
            ).fetchone()
        return row is not None

    def device_can_view(self, device_id: str, *, now_value: str | None = None) -> bool:
        """Whether an active project grant authorizes read-only reconciliation."""

        device_hash = self.device_hash(device_id)
        current = now_value or _timestamp(self._clock())
        with self._lock:
            rows = self.conn.execute(
                "SELECT operations_json FROM mobile_project_grants "
                "WHERE device_hash=? AND revoked_at IS NULL AND expires_at>?",
                (device_hash, current),
            ).fetchall()
        for row in rows:
            try:
                if "view" in json.loads(row["operations_json"]):
                    return True
            except (TypeError, json.JSONDecodeError):
                continue
        return False

    def claim_operation(self, device_hash: str, request_id: str, kind: str,
                        payload_hash: str, timestamp: str) -> dict[str, Any]:
        with self._lock, tx(self.conn):
            row = self.conn.execute(
                "SELECT * FROM mobile_experiment_ops WHERE device_hash=? AND request_id=?",
                (device_hash, request_id),
            ).fetchone()
            if row is not None:
                if row["payload_hash"] != payload_hash or row["kind"] != kind:
                    raise ExperimentError("idempotency_conflict", status=409)
                if row["status"] == "PENDING":
                    raise ExperimentError("operation_in_progress", status=409)
                return {"replay": True, **dict(row)}
            self.conn.execute(
                "INSERT INTO mobile_experiment_ops(device_hash,request_id,kind,payload_hash,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (device_hash, request_id, kind, payload_hash, "PENDING", timestamp, timestamp),
            )
        return {"replay": False}

    def finish_operation(self, device_hash: str, request_id: str, *, status: str,
                         response: Mapping[str, Any] | None = None, error_code: str | None = None,
                         error_status: int | None = None,
                         timestamp: str) -> None:
        if status not in {"DONE", "FAILED"}:
            raise ExperimentError("invalid_operation_state", status=503)
        response_json = canonical_json(response).decode() if response is not None else None
        with self._lock, tx(self.conn):
            self.conn.execute(
                "UPDATE mobile_experiment_ops SET status=?,response_json=?,error_code=?,error_status=?,updated_at=? "
                "WHERE device_hash=? AND request_id=?",
                (status, response_json, error_code, error_status, timestamp, device_hash, request_id),
            )

    def operation(self, device_hash: str, request_id: str) -> sqlite3.Row | None:
        """Return one durable operation for its owning device only."""

        with self._lock:
            return self.conn.execute(
                "SELECT * FROM mobile_experiment_ops WHERE device_hash=? AND request_id=?",
                (device_hash, request_id),
            ).fetchone()

    def bind_queue_operation(self, *, queue_id: str, device_hash: str, request_id: str,
                             updated_at: str) -> int:
        """Remember the last request touching a device-owned queue item."""

        with self._lock, tx(self.conn):
            cursor = self.conn.execute(
                "UPDATE mobile_experiment_queue SET request_id=?,updated_at=? "
                "WHERE queue_id=? AND device_hash=?",
                (request_id, updated_at, queue_id, device_hash),
            )
        return cursor.rowcount

    def update_queue_priority(self, *, queue_id: str, device_hash: str, priority: int,
                              request_id: str, updated_at: str) -> int:
        """Update only the mobile sidecar row belonging to this device."""

        with self._lock, tx(self.conn):
            cursor = self.conn.execute(
                "UPDATE mobile_experiment_queue SET priority=?,request_id=?,updated_at=? "
                "WHERE queue_id=? AND device_hash=?",
                (priority, request_id, updated_at, queue_id, device_hash),
            )
        return cursor.rowcount

    def record_queue(self, *, queue_id: str, device_hash: str, repo_id: str, template_id: str,
                     params: Mapping[str, Any], priority: int, actor: str, fallback_used: bool,
                     retry_of: str | None, resume_of: str | None, created_at: str,
                     request_id: str = "") -> None:
        with self._lock, tx(self.conn):
            self.conn.execute(
                "INSERT INTO mobile_experiment_queue(queue_id,device_hash,repo_id,template_id,params_json,"
                "priority,actor,fallback_used,retry_of,resume_of,request_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (queue_id, device_hash, repo_id, template_id, canonical_json(dict(params)).decode(),
                 priority, actor, int(fallback_used), retry_of, resume_of, request_id, created_at, created_at),
            )

    def queue_meta(self, queue_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute("SELECT * FROM mobile_experiment_queue WHERE queue_id=?", (queue_id,)).fetchone()

    def queue_meta_for_device(self, device_hash: str, *, repo_id: str | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if repo_id is None:
                return self.conn.execute(
                    "SELECT * FROM mobile_experiment_queue WHERE device_hash=? ORDER BY priority DESC,created_at,queue_id",
                    (device_hash,),
                ).fetchall()
            return self.conn.execute(
                "SELECT * FROM mobile_experiment_queue WHERE device_hash=? AND repo_id=? "
                "ORDER BY priority DESC,created_at,queue_id", (device_hash, repo_id),
            ).fetchall()

    def save_evidence(self, *, evidence_id: str, device_hash: str, repo_id: str,
                      queue_id: str | None, result: Mapping[str, Any], created_at: str) -> None:
        with self._lock, tx(self.conn):
            self.conn.execute(
                "INSERT INTO mobile_tuning_evidence(evidence_id,device_hash,repo_id,queue_id,result_json,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (evidence_id, device_hash, repo_id, queue_id, canonical_json(result).decode(), created_at),
            )

    def close(self) -> None:
        with self._lock:
            self.conn.close()


class BackgroundAdapter(Protocol):
    """Host-owned bridge to the guarded background-run lifecycle.

    Implementations should call the approved background helper/MCP.  They
    must not reinterpret mobile fields as a shell command.
    """

    def start(self, queue: Mapping[str, Any], run_dir: str) -> Mapping[str, Any]: ...

    def stop(self, *, run_key: str, run_dir: str, pid: int | None,
             process_started_at: str | None) -> Mapping[str, Any]: ...


class BusinessDBProvider(Protocol):
    """Open an already-initialized business DB for one control operation."""

    def open(self) -> sqlite3.Connection: ...


class ExistingBusinessDB:
    """Thread-safe factory for an existing LabOps DB; never migrates it."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        if not self.path.is_file():
            raise ExperimentError("business_db_unavailable", status=503)

    def open(self) -> sqlite3.Connection:
        if not self.path.is_file():
            raise ExperimentError("business_db_unavailable", status=503)
        return connect(self.path)


class GuardedBackgroundAdapter:
    """Adapter bound to the existing guarded background-run host entrypoints.

    ``start_fn`` and ``stop_fn`` are supplied by the host integration and are
    expected to call the approved ``Start-BackgroundRun.ps1`` /
    ``Stop-BackgroundRun.ps1`` or their MCP equivalents.  They receive only a
    server-derived queue/run identity; this class has no shell, argv, or
    arbitrary command execution path.
    """

    def __init__(self, start_fn: Callable[[Mapping[str, Any], str], Mapping[str, Any]],
                 stop_fn: Callable[..., Mapping[str, Any]], *,
                 pid_alive: Callable[[int | None], bool] | None = None,
                 actor: str = "codex", parameter_transport: str = "none") -> None:
        if (not callable(start_fn) or not callable(stop_fn) or actor not in FALLBACK_ACTORS
                or parameter_transport not in {"none", "queue_context"}):
            raise ExperimentError("invalid_background_adapter")
        self._start_fn = start_fn
        self._stop_fn = stop_fn
        self._pid_alive_fn = pid_alive
        self.actor = actor
        self.parameter_transport = parameter_transport

    def accepts(self, *, actor: str, fallback: bool) -> bool:
        return actor == self.actor

    def start(self, queue: Mapping[str, Any], run_dir: str) -> Mapping[str, Any]:
        return self._start_fn(queue, run_dir)

    def stop(self, *, run_key: str, run_dir: str, pid: int | None,
             process_started_at: str | None) -> Mapping[str, Any]:
        return self._stop_fn(run_key=run_key, run_dir=run_dir, pid=pid,
                             process_started_at=process_started_at)

    def pid_alive(self, pid: int | None) -> bool:
        if self._pid_alive_fn is None:
            return False
        return bool(self._pid_alive_fn(pid))


@dataclass(frozen=True)
class ExperimentHTTPResult:
    status: int
    payload: dict[str, Any]
    headers: dict[str, str] = field(default_factory=lambda: {
        "Content-Type": "application/json", "Cache-Control": "no-store",
    })


class ExperimentService:
    """Grant-checked experiment control over an existing LabOps database."""

    def __init__(self, business_db: sqlite3.Connection | BusinessDBProvider | Callable[[], sqlite3.Connection],
                 registry: TemplateRegistry, grants: GrantStore, background: BackgroundAdapter | None = None, *,
                 host_allow_fallback: bool = False,
                 clock: Callable[[], datetime | str] | None = None) -> None:
        if not isinstance(registry, TemplateRegistry) or not isinstance(grants, GrantStore):
            raise ExperimentError("invalid_experiment_service")
        self.registry = registry
        self.grants = grants
        self._owns_grants = False
        self.background = background
        if not isinstance(host_allow_fallback, bool):
            raise ExperimentError("invalid_fallback")
        self.host_allow_fallback = host_allow_fallback
        self._clock = clock or _utc_now
        self._lock = threading.RLock()
        if isinstance(business_db, (str, Path)):
            # A raw path is intentionally rejected; use ExistingBusinessDB
            # so workers open an existing DB independently without migration.
            raise ExperimentError("business_db_provider_required", status=503)
        if isinstance(business_db, sqlite3.Connection):
            self._business_shared = True
            self._business_source: Any = business_db
        elif callable(getattr(business_db, "open", None)):
            self._business_shared = False
            self._business_source = business_db.open
        elif callable(business_db):
            self._business_shared = False
            self._business_source = business_db
        else:
            # A path would create/migrate a real DB implicitly.  Production
            # callers must pass a configured existing provider so HTTP worker
            # threads can open independent connections.
            raise ExperimentError("business_db_provider_required", status=503)
        if self._business_shared:
            self._business_source.row_factory = sqlite3.Row

    @contextmanager
    def _db(self):
        if self._business_shared:
            yield self._business_source
            return
        try:
            conn = self._business_source()
        except ExperimentError:
            raise
        except Exception as exc:
            raise ExperimentError("business_db_unavailable", status=503) from exc
        if not isinstance(conn, sqlite3.Connection):
            raise ExperimentError("business_db_unavailable", status=503)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        # The caller owns shared/provider connections.  Closing a GrantStore
        # remains explicit so a gateway can share it across route adapters.
        if self._owns_grants:
            self.grants.close()
        return None

    def _now(self) -> str:
        return _timestamp(self._clock())

    def _device_hash(self, device_id: str) -> str:
        return self.grants.device_hash(device_id)

    def _owner(self, grant: ProjectGrant, body: Mapping[str, Any]) -> tuple[str, bool]:
        fallback = body.get("fallback", False)
        if not isinstance(fallback, bool):
            raise ExperimentError("invalid_fallback")
        if fallback:
            if not grant.allow_fallback or not grant.fallback_actor:
                raise ExperimentError("fallback_not_granted", status=403)
            return grant.fallback_actor, True
        return grant.preferred_actor, False

    @staticmethod
    def _body(body: Mapping[str, Any] | None) -> dict[str, Any]:
        if body is None:
            return {}
        if not isinstance(body, Mapping):
            raise ExperimentError("invalid_request")
        forbidden = FORBIDDEN_CONTROL_FIELDS.intersection(body)
        if forbidden:
            raise ExperimentError("control_field_forbidden")
        return dict(body)

    @staticmethod
    def _only(body: Mapping[str, Any], allowed: set[str]) -> None:
        extras = set(body) - allowed
        if extras:
            raise ExperimentError("invalid_request")

    def _grant_for_queue(self, device_id: str, queue_id: str, operation: str) -> tuple[sqlite3.Row, sqlite3.Row, ProjectGrant]:
        queue_meta = self.grants.queue_meta(queue_id)
        if queue_meta is None or queue_meta["device_hash"] != self._device_hash(device_id):
            raise ExperimentError("queue_not_found", status=404)
        grant = self.grants.authorize(device_id, queue_meta["repo_id"], operation)
        with self._db() as conn:
            if "priority" in self._business_queue_columns(conn):
                with tx(conn):
                    row = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                    row = self._migrate_legacy_priority(conn, queue_meta, row)
            else:
                row = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
            if row is not None:
                row = dict(row)
        if row is None or row["repo_id"] != queue_meta["repo_id"]:
            raise ExperimentError("queue_not_found", status=404)
        return queue_meta, row, grant

    def _execute(self, device_id: str, request_id: str, kind: str, payload: Mapping[str, Any],
                 callback: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        request_id = _request_id(request_id)
        device_hash = self._device_hash(device_id)
        claim = self.grants.claim_operation(device_hash, request_id, kind, _digest(payload), self._now())
        if claim.get("replay"):
            if claim.get("status") == "DONE" and claim.get("response_json"):
                try:
                    value = json.loads(claim["response_json"])
                except (TypeError, json.JSONDecodeError) as exc:
                    raise ExperimentError("operation_state_unknown", status=503) from exc
                if isinstance(value, dict):
                    return value
                raise ExperimentError("operation_state_unknown", status=503)
            if claim.get("error_code"):
                error_status = claim.get("error_status")
                if isinstance(error_status, bool) or not isinstance(error_status, int):
                    error_status = 400
                raise ExperimentError(claim["error_code"], status=error_status)
            raise ExperimentError("operation_in_progress", status=409)
        try:
            queue_id = payload.get("queueId")
            if kind in {"cancel", "start", "stop", "retry", "resume"} and isinstance(queue_id, str):
                bound = self.grants.bind_queue_operation(
                    queue_id=queue_id, device_hash=device_hash, request_id=request_id, updated_at=self._now(),
                )
                if bound != 1:
                    raise ExperimentError("operation_state_unknown", status=503)
            result = callback()
        except ExperimentError as exc:
            self.grants.finish_operation(device_hash, request_id, status="FAILED",
                                         error_code=exc.code, error_status=exc.status, timestamp=self._now())
            raise
        except (ValidationError, IllegalTransition) as exc:
            message = str(exc)
            code = message if re.fullmatch(r"[a-z][a-z0-9_]{1,63}", message) else "queue_operation_rejected"
            self.grants.finish_operation(device_hash, request_id, status="FAILED",
                                         error_code=code, error_status=409 if isinstance(exc, IllegalTransition) else 400,
                                         timestamp=self._now())
            raise ExperimentError(code, status=409 if isinstance(exc, IllegalTransition) else 400) from None
        except sqlite3.Error as exc:
            self.grants.finish_operation(device_hash, request_id, status="FAILED",
                                         error_code="business_db_unavailable", error_status=503, timestamp=self._now())
            raise ExperimentError("business_db_unavailable", status=503) from exc
        except Exception as exc:
            self.grants.finish_operation(device_hash, request_id, status="FAILED",
                                         error_code="operation_failed", error_status=503, timestamp=self._now())
            raise ExperimentError("operation_failed", status=503) from exc
        self.grants.finish_operation(device_hash, request_id, status="DONE", response=result, timestamp=self._now())
        return result

    def _entrypoint(self, conn: sqlite3.Connection, template: ExperimentTemplate) -> str:
        repo = repo_row(conn, template.repo_id)
        candidate = Path(repo["path"]) / PurePosixPath(template.entrypoint)
        return str(candidate)

    def _context(self, template: ExperimentTemplate, params: Mapping[str, Any], *,
                 retry_of: str | None = None, resume_of: str | None = None) -> str:
        value: dict[str, Any] = {
            "mobileExperimentApi": EXPERIMENT_API_VERSION,
            "templateId": template.template_id,
            "templateContext": template.context,
            "parameters": dict(params),
        }
        if retry_of:
            value["retryOf"] = retry_of
        if resume_of:
            value["resumeOf"] = resume_of
        encoded = canonical_json(value).decode()
        if len(encoded) > 4000:
            raise ExperimentError("parameters_too_large")
        return encoded

    @staticmethod
    def _priority(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, bool) or not isinstance(value, int) or not MIN_PRIORITY <= value <= MAX_PRIORITY:
            raise ExperimentError("invalid_priority")
        return value

    @staticmethod
    def _business_queue_columns(conn: sqlite3.Connection) -> set[str]:
        """Read queue columns without assuming the v18 migration is present."""

        return {str(row[1]) for row in conn.execute("PRAGMA table_info(gpu_queue)")}

    @staticmethod
    def _row_has_column(row: sqlite3.Row | Mapping[str, Any], name: str) -> bool:
        try:
            return name in row.keys()
        except AttributeError:
            return False

    @classmethod
    def _business_priority(cls, row: sqlite3.Row | Mapping[str, Any]) -> int | None:
        """Read the host scheduler's priority, preserving legacy ``NULL``."""

        if not cls._row_has_column(row, "priority"):
            return None
        value = row["priority"]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not MIN_PRIORITY <= value <= MAX_PRIORITY:
            raise ExperimentError("business_priority_invalid", status=503)
        return value

    @classmethod
    def _effective_priority(cls, meta: sqlite3.Row, row: sqlite3.Row | Mapping[str, Any]) -> int:
        """Use business priority; sidecar priority is only a legacy fallback."""

        business = cls._business_priority(row)
        if business is not None:
            return business
        return cls._priority(meta["priority"])

    def _migrate_legacy_priority(self, conn: sqlite3.Connection, meta: sqlite3.Row,
                                 row: sqlite3.Row | None = None) -> sqlite3.Row | None:
        """Copy sidecar priority only into a still-NULL business row.

        The conditional update prevents stale mobile metadata from replacing a
        later explicit host or mobile priority.
        """

        if "priority" not in self._business_queue_columns(conn):
            return row
        current = row or conn.execute(
            "SELECT * FROM gpu_queue WHERE queue_id=?", (meta["queue_id"],)
        ).fetchone()
        if current is None or current["priority"] is not None:
            return current
        priority = self._priority(meta["priority"])
        conn.execute(
            "UPDATE gpu_queue SET priority=? WHERE queue_id=? AND priority IS NULL",
            (priority, meta["queue_id"]),
        )
        return conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (meta["queue_id"],)).fetchone()

    @staticmethod
    def _priority_sort_key(item: Mapping[str, Any]) -> tuple[int, int, str, str]:
        priority = item.get("priority")
        # Business priority is DESC and legacy NULL is last.  This keeps the
        # sidecar insertion order out of the public scheduler view.
        return (
            1 if priority is None else 0,
            0 if priority is None else -int(priority),
            str(item.get("createdAt") or ""),
            str(item.get("queueId") or ""),
        )

    def _create_queue(self, conn: sqlite3.Connection, *, device_id: str, template: ExperimentTemplate, params: Mapping[str, Any],
                      priority: int, actor: str, fallback_used: bool, retry_of: str | None = None,
                      resume_of: str | None = None, request_id: str = "") -> dict[str, Any]:
        result = gpuq.queue_register(
            conn, repo_id=template.repo_id, title=template.title,
            entrypoint=self._entrypoint(conn, template), context=self._context(template, params, retry_of=retry_of, resume_of=resume_of),
            context_commit=template.context_commit, run_prefix=template.run_prefix,
            created_by=actor, config_paths=list(template.config_paths),
            priority=priority,
            _allow_secretary=(fallback_used and actor == "secretary"),
        )
        row = result["queue_item"]
        try:
            self.grants.record_queue(
                queue_id=row["queue_id"], device_hash=self._device_hash(device_id), repo_id=template.repo_id,
                template_id=template.template_id, params=params, priority=priority, actor=actor,
                fallback_used=fallback_used, retry_of=retry_of, resume_of=resume_of,
                created_at=row["created_at"], request_id=request_id,
            )
        except Exception as exc:
            # The business queue already exists; never repeat registration
            # blindly after a sidecar failure.  The caller gets a reconcile
            # code rather than a second run.
            raise ExperimentError("operation_state_unknown", status=503) from exc
        return row

    def _public_owner(self, actor: str, fallback_used: bool) -> dict[str, Any]:
        return {"actor": actor, "fallbackUsed": fallback_used}

    def _public_queue(self, meta: sqlite3.Row, row: sqlite3.Row) -> dict[str, Any]:
        priority = self._business_priority(row)
        if not self._row_has_column(row, "priority"):
            # Compatibility only for pre-v18 fixtures; production ordering
            # always comes from gpu_queue.priority.
            priority = self._priority(meta["priority"])
        result: dict[str, Any] = {
            "queueId": row["queue_id"], "repoId": meta["repo_id"], "templateId": meta["template_id"],
            "parameters": json.loads(meta["params_json"]), "priority": priority,
            "status": row["status"], "createdAt": row["created_at"], "updatedAt": row["updated_at"],
            "owner": self._public_owner(meta["actor"], bool(meta["fallback_used"])),
        }
        if meta["request_id"]:
            result["requestId"] = meta["request_id"]
        if meta["retry_of"]:
            result["retryOf"] = meta["retry_of"]
        if meta["resume_of"]:
            result["resumeOf"] = meta["resume_of"]
        run_id = _public_run_id(row["launched_run_key"])
        if run_id:
            result["runId"] = run_id
        if row["status"] == "LAUNCH_FAILED":
            result["error"] = "launcher_failed"
        return result

    def _verify_frozen(self, conn: sqlite3.Connection, row: sqlite3.Row | Mapping[str, Any]) -> None:
        try:
            digest = hashlib.sha256(Path(row["entrypoint"]).read_bytes()).hexdigest()
        except (OSError, TypeError):
            raise ExperimentError("entrypoint_changed", status=409) from None
        if digest != row["entrypoint_sha256"]:
            raise ExperimentError("entrypoint_changed", status=409)
        try:
            saved = json.loads(row["register_fingerprint"] or "{}")
            current = gpuq._fingerprint(row["working_dir"], gpuq._queue_config_paths(row))
        except Exception as exc:
            raise ExperimentError("project_fingerprint_unavailable", status=409) from exc
        if not isinstance(saved, Mapping) or not isinstance(current, Mapping):
            raise ExperimentError("project_fingerprint_changed", status=409)
        keys = ("git_head", "git_dirty", "git_diff_sha256", "untracked_count", "configs", "errors")
        if any(saved.get(key) != current.get(key) for key in keys):
            raise ExperimentError("project_fingerprint_changed", status=409)

    def _launcher_ready(self, conn: sqlite3.Connection, *, actor: str, fallback_used: bool,
                        template: ExperimentTemplate | None = None) -> Callable[[sqlite3.Row | dict[str, Any], str], Mapping[str, Any]]:
        if self.background is None or not callable(getattr(self.background, "start", None)):
            raise ExperimentError("background_launcher_required", status=503)
        if fallback_used and not self.host_allow_fallback:
            raise ExperimentError("fallback_host_not_authorized", status=403)
        accepts = getattr(self.background, "accepts", None)
        # The direct host adapter is only the fallback owner.  The preferred
        # Codex path is a relay/hand-off and must not be rejected merely
        # because the local host is owned by secretary.  Once fallback is
        # selected, host permission never substitutes for actor matching.
        if fallback_used and callable(accepts) and not accepts(actor=actor, fallback=True):
            raise ExperimentError("actor_dispatch_unavailable", status=503)
        if template is not None and template.parameters:
            if template.parameter_transport == "codex":
                raise ExperimentError("codex_dispatch_required", status=409)
            if template.parameter_transport == "queue_context":
                transport = getattr(self.background, "parameter_transport", None)
                if transport != "queue_context" and getattr(self.background, "supports_queue_context", False) is not True:
                    raise ExperimentError("parameter_transport_unavailable", status=503)
        mode = gpuq._queue_launch_mode(conn)
        launcher = gpuq._launcher_script(conn)
        if mode != "launcher" or launcher is None or not launcher.is_file():
            raise ExperimentError("launcher_unavailable", status=503)
        return lambda row, run_dir: self.background.start(dict(row), run_dir)

    @staticmethod
    def _launcher_configured(conn: sqlite3.Connection) -> bool:
        launcher = gpuq._launcher_script(conn)
        return gpuq._queue_launch_mode(conn) == "launcher" and launcher is not None and launcher.is_file()

    def _pid_alive(self) -> Callable[[int | None], bool] | None:
        callback = getattr(self.background, "pid_alive", None) if self.background is not None else None
        return callback if callable(callback) else None

    def templates(self, device_id: str, *, repo_id: str | None = None) -> dict[str, Any]:
        if repo_id is not None:
            _identifier(repo_id, field_name="repo_id")
            self.grants.authorize(device_id, repo_id, "view")
            return {"apiVersion": EXPERIMENT_API_VERSION, "templates": self.registry.list(repo_id=repo_id)}
        if not self.grants.device_active(device_id):
            raise ExperimentError("project_grant_required", status=403)
        visible: list[dict[str, Any]] = []
        for template in self.registry.list():
            try:
                self.grants.authorize(device_id, template["repoId"], "view")
            except ExperimentError:
                continue
            visible.append(template)
        return {"apiVersion": EXPERIMENT_API_VERSION, "templates": visible}

    def queue(self, device_id: str, *, repo_id: str | None = None) -> dict[str, Any]:
        if repo_id is not None:
            _identifier(repo_id, field_name="repo_id")
            self.grants.authorize(device_id, repo_id, "view")
        elif not self.grants.device_active(device_id):
            raise ExperimentError("project_grant_required", status=403)
        device_hash = self._device_hash(device_id)
        rows = self.grants.queue_meta_for_device(device_hash, repo_id=repo_id)
        items: list[dict[str, Any]] = []
        with self._db() as conn:
            if "priority" in self._business_queue_columns(conn):
                with tx(conn):
                    for meta in rows:
                        try:
                            if repo_id is None:
                                self.grants.authorize(device_id, meta["repo_id"], "view")
                            row = conn.execute(
                                "SELECT * FROM gpu_queue WHERE queue_id=?", (meta["queue_id"],)
                            ).fetchone()
                            row = self._migrate_legacy_priority(conn, meta, row)
                            if row is not None:
                                items.append(self._public_queue(meta, row))
                        except ExperimentError:
                            continue
            else:
                for meta in rows:
                    try:
                        if repo_id is None:
                            self.grants.authorize(device_id, meta["repo_id"], "view")
                        row = conn.execute(
                            "SELECT * FROM gpu_queue WHERE queue_id=?", (meta["queue_id"],)
                        ).fetchone()
                        if row is not None:
                            items.append(self._public_queue(meta, row))
                    except ExperimentError:
                        continue
        items.sort(key=self._priority_sort_key)
        return {"apiVersion": EXPERIMENT_API_VERSION, "items": items, "count": len(items)}

    def operation_status(self, device_id: str, *, request_id: str) -> dict[str, Any]:
        """Read one persisted mobile operation; never infer state from a queue row.

        The operation ledger is keyed by the hashed device and request ID.  A
        device can therefore reconcile its own ambiguous action after a
        reconnect without learning another device's request history.
        """

        request_id = _request_id(request_id)
        if not self.grants.device_can_view(device_id):
            raise ExperimentError("project_grant_required", status=403)
        row = self.grants.operation(self._device_hash(device_id), request_id)
        if row is None:
            raise ExperimentError("operation_not_found", status=404)
        status = row["status"]
        if status not in {"PENDING", "DONE", "FAILED"}:
            raise ExperimentError("operation_state_unknown", status=503)
        result: dict[str, Any] = {
            "apiVersion": EXPERIMENT_API_VERSION,
            "requestId": request_id,
            "operation": row["kind"],
            "status": status,
            "state": "UNKNOWN",
            "observed": "durable",
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
        if status == "DONE":
            try:
                response = json.loads(row["response_json"] or "")
            except (TypeError, json.JSONDecodeError) as exc:
                raise ExperimentError("operation_state_unknown", status=503) from exc
            if not isinstance(response, dict):
                raise ExperimentError("operation_state_unknown", status=503)
            # Responses are created by the service itself.  Still project only
            # documented public fields so a future internal field cannot become
            # a side channel through this reconciliation route.
            safe_fields = {
                "state", "queueId", "runId", "repoId", "templateId", "parameters", "priority",
                "owner", "result", "canFallback", "identity", "reconciliation", "dispatch",
                "dispatchAccepted", "retryOf", "resumeOf", "evidenceId",
            }
            for key in safe_fields:
                if key in response:
                    result[key] = response[key]
            if not isinstance(result.get("state"), str) or not result["state"]:
                raise ExperimentError("operation_state_unknown", status=503)
        elif status == "FAILED":
            result["error"] = row["error_code"] or "operation_failed"
            if isinstance(row["error_status"], int) and not isinstance(row["error_status"], bool):
                result["errorStatus"] = row["error_status"]
        return result

    def start_context(self, device_id: str, *, queue_id: str) -> dict[str, Any]:
        """Read-only, non-confidential handoff context for Codex orchestration.

        This does not enqueue, start, or tick anything.  A DS/relay caller can
        use it to hand the stable object identity to the preferred Codex
        session.  Direct fallback is advertised only when both the project
        grant and host configuration explicitly allow it.
        """
        queue_id = _identifier(queue_id, field_name="queue_id")
        meta, row, grant = self._grant_for_queue(device_id, queue_id, "start")
        template = self.registry.get(meta["template_id"])
        with self._db() as conn:
            repo = repo_row(conn, meta["repo_id"])
            if int(repo["confidential"] or 0):
                raise ExperimentError("project_handoff_not_allowed", status=403)
            startable = row["status"] in {"QUEUED", "ASKED", "WAIT_MANUAL", "WAIT_AUTO"}
            parameter_ready = not template.parameters or (
                template.parameter_transport == "queue_context"
                and (
                    getattr(self.background, "parameter_transport", None) == "queue_context"
                    or getattr(self.background, "supports_queue_context", False) is True
                )
            )
            accepts_fallback = True
            accepts = getattr(self.background, "accepts", None)
            if callable(accepts) and grant.fallback_actor:
                accepts_fallback = bool(accepts(actor=grant.fallback_actor, fallback=True))
            can_fallback = bool(
                startable and grant.allow_fallback and self.host_allow_fallback
                and self.background is not None
                and callable(getattr(self.background, "start", None))
                and parameter_ready
                and accepts_fallback
                and self._launcher_configured(conn)
            )
        return {
            "apiVersion": EXPERIMENT_API_VERSION,
            "queueId": queue_id,
            "repoId": meta["repo_id"],
            "templateId": meta["template_id"],
            "status": row["status"],
            "canFallback": can_fallback,
        }

    def enqueue(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "templateId", "parameters", "priority", "fallback"})
        request_id = _request_id(body.get("requestId"))
        template = self.registry.get(_identifier(body.get("templateId"), field_name="template_id"))
        grant = self.grants.authorize(device_id, template.repo_id, "enqueue")
        actor, fallback_used = self._owner(grant, body)
        params = template.normalise_params(body.get("parameters", {}))
        priority = self._priority(body.get("priority"))
        payload = {"templateId": template.template_id, "parameters": params, "priority": priority,
                   "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                row = self._create_queue(conn, device_id=device_id, template=template, params=params,
                                         priority=priority, actor=actor, fallback_used=fallback_used,
                                         request_id=request_id)
            return {
                "apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id, "operation": "enqueue",
                "state": row["status"], "queueId": row["queue_id"], "repoId": template.repo_id,
                "templateId": template.template_id, "parameters": params,
                "priority": self._business_priority(row) if self._row_has_column(row, "priority") else priority,
                "owner": self._public_owner(actor, fallback_used),
            }
        return self._execute(device_id, request_id, "enqueue", payload, operation)

    def cancel(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "queueId", "fallback"})
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, grant = self._grant_for_queue(device_id, queue_id, "cancel")
        actor, fallback_used = self._owner(grant, body)
        payload = {"queueId": queue_id, "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                current = conn.execute("SELECT status FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if current is None or current["status"] not in {"DRAFT", "QUEUED", "ASKED", "WAIT_MANUAL", "WAIT_AUTO"}:
                    raise ExperimentError("queue_not_waiting", status=409)
                result = gpuq.queue_cancel(conn, queue_id=queue_id,
                                           reason="mobile_wait_cancel", actor=actor,
                                           _allow_secretary=(fallback_used and actor == "secretary"))
            state = result["queue_item"]["status"]
            return {"apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                    "operation": "cancel", "queueId": queue_id, "state": state,
                    "owner": self._public_owner(actor, fallback_used)}
        return self._execute(device_id, request_id, "cancel", payload, operation)

    def start(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "queueId", "fallback"})
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, grant = self._grant_for_queue(device_id, queue_id, "start")
        template = self.registry.get(meta["template_id"])
        actor, fallback_used = self._owner(grant, body)
        payload = {"queueId": queue_id, "fallback": fallback_used}
        pid_alive = self._pid_alive()

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                launcher = self._launcher_ready(conn, actor=actor, fallback_used=fallback_used, template=template)
                launch_observation: dict[str, Any] = {}

                def guarded_launcher(queue_row: sqlite3.Row | dict[str, Any], run_dir: str) -> Mapping[str, Any]:
                    result = self.background.start(dict(queue_row), run_dir)  # type: ignore[union-attr]
                    if isinstance(result, Mapping):
                        for key in ("runKey", "identityVerified", "acceptedActor"):
                            if key in result:
                                launch_observation[key] = result[key]
                        if result.get("ok") is False:
                            return result
                        if result.get("ok") is True:
                            return {"ok": True}
                    # A guarded helper that accepted the request but has not
                    # returned its durable run identity is not a failure.  Let
                    # gpuq retain LAUNCHING and make reconciliation explicit.
                    launch_observation["identityPending"] = True
                    return {"ok": True}

                current = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if current is None:
                    raise ExperimentError("queue_not_found", status=404)
                if current["status"] not in {"QUEUED", "ASKED", "WAIT_MANUAL", "WAIT_AUTO"}:
                    raise ExperimentError("queue_not_startable", status=409)
                self._verify_frozen(conn, current)
                if current["status"] == "QUEUED":
                    gpuq.queue_ask(conn, queue_id=queue_id, actor=actor, pid_alive=pid_alive, now_ts=self._now())
                current = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if current["status"] in {"ASKED", "WAIT_MANUAL", "WAIT_AUTO"}:
                    gpuq.queue_choose(conn, queue_id=queue_id, choice="now", actor=actor,
                                      pid_alive=pid_alive, now_ts=self._now())
                gpuq.queue_tick(conn, now_ts=self._now(), pid_alive=pid_alive, launcher=guarded_launcher,
                                queue_id=queue_id)
                latest = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if latest is None:
                    raise ExperimentError("queue_not_found", status=404)
                state = latest["status"]
                response = {"apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                            "operation": "start", "queueId": queue_id, "state": state,
                            "owner": self._public_owner(actor, fallback_used),
                            "dispatch": "guarded_background",
                            "dispatchAccepted": launch_observation.get("acceptedActor") == actor}
                run_key = latest["launched_run_key"] or launch_observation.get("runKey")
                run_id = _public_run_id(run_key)
                if run_id:
                    response["runId"] = run_id
                    response["identity"] = "verified" if latest["launched_run_key"] or launch_observation.get("identityVerified") is True else "pending"
                elif state == "LAUNCHING":
                    response["reconciliation"] = "pending"
                return response
        return self._execute(device_id, request_id, "start", payload, operation)

    def stop(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "queueId", "fallback"})
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, grant = self._grant_for_queue(device_id, queue_id, "stop")
        actor, fallback_used = self._owner(grant, body)
        payload = {"queueId": queue_id, "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                current = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if current is None or current["status"] != "LAUNCHED" or not current["launched_run_key"]:
                    raise ExperimentError("run_identity_unknown", status=409)
                run = conn.execute(
                    "SELECT run_key,repo_id,run_dir,pid,process_started_at,status FROM bg_runs WHERE run_key=?",
                    (current["launched_run_key"],),
                ).fetchone()
                if run is None or run["repo_id"] != meta["repo_id"] or run["status"] not in {"running", "launch_incomplete"}:
                    raise ExperimentError("run_not_active", status=409)
                if (isinstance(run["pid"], bool) or not isinstance(run["pid"], int)
                        or run["pid"] <= 0 or not isinstance(run["process_started_at"], str)
                        or not run["process_started_at"]):
                    raise ExperimentError("run_identity_unknown", status=409)
                if self.background is None or not callable(getattr(self.background, "stop", None)):
                    raise ExperimentError("background_stop_required", status=503)
                result = self.background.stop(
                    run_key=run["run_key"], run_dir=run["run_dir"], pid=run["pid"],
                    process_started_at=run["process_started_at"],
                )
                if not isinstance(result, Mapping) or not result.get("ok") or result.get("identityVerified") is not True:
                    raise ExperimentError("background_identity_mismatch", status=409)
                run_id = _public_run_id(run["run_key"])
                if run_id is None:
                    raise ExperimentError("run_identity_unknown", status=409)
                return {"apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                        "operation": "stop", "queueId": queue_id, "runId": run_id,
                        "state": "STOP_REQUESTED", "owner": self._public_owner(actor, fallback_used)}
        return self._execute(device_id, request_id, "stop", payload, operation)

    def priority(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """Change only the priority of a still-waiting queue item.

        The business DB is the sole scheduler authority.  The mobile sidecar
        records the successful request for ownership/idempotency, but does not
        mirror the business priority value, so ordering and the returned
        receipt cannot diverge.
        """

        body = self._body(body)
        self._only(body, {"requestId", "queueId", "priority", "fallback"})
        if "priority" not in body or isinstance(body.get("priority"), bool) or not isinstance(body.get("priority"), int):
            raise ExperimentError("invalid_priority")
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, grant = self._grant_for_queue(device_id, queue_id, "priority")
        actor, fallback_used = self._owner(grant, body)
        priority = self._priority(body.get("priority"))
        payload = {"queueId": queue_id, "priority": priority, "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    current = conn.execute(
                        "SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)
                    ).fetchone()
                    if current is None or current["status"] not in WAITING_QUEUE_STATES:
                        raise ExperimentError("queue_not_waiting", status=409)
                    timestamp = self._now()
                    if "priority" not in self._business_queue_columns(conn):
                        # v17 fixtures have no host priority column; retain
                        # their old behaviour only for compatibility.  A
                        # production v18 database always takes the branch
                        # below and never commits a sidecar priority update.
                        raise ExperimentError("business_priority_unavailable", status=503)
                    touched = conn.execute(
                        "UPDATE gpu_queue SET priority=?,updated_at=? "
                        "WHERE queue_id=? AND status IN (?,?,?,?,?)",
                        (priority, timestamp, queue_id, *sorted(WAITING_QUEUE_STATES)),
                    )
                    if touched.rowcount != 1:
                        raise ExperimentError("queue_not_waiting", status=409)
                    latest = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            bound = self.grants.bind_queue_operation(
                queue_id=queue_id, device_hash=self._device_hash(device_id),
                request_id=request_id, updated_at=timestamp,
            )
            if bound != 1:
                raise ExperimentError("operation_state_unknown", status=503)
            return {
                "apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                "operation": "priority", "queueId": queue_id, "state": latest["status"],
                "priority": self._business_priority(latest),
                "owner": self._public_owner(actor, fallback_used),
            }
        return self._execute(device_id, request_id, "priority", payload, operation)

    def _retry_source(self, device_id: str, queue_id: str, operation: str) -> tuple[sqlite3.Row, sqlite3.Row, ExperimentTemplate, ProjectGrant]:
        meta, row, grant = self._grant_for_queue(device_id, queue_id, operation)
        template = self.registry.get(meta["template_id"])
        if template.repo_id != meta["repo_id"]:
            raise ExperimentError("template_repo_mismatch", status=409)
        return meta, row, template, grant

    def retry(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "queueId", "priority", "fallback"})
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, template, grant = self._retry_source(device_id, queue_id, "retry")
        actor, fallback_used = self._owner(grant, body)
        priority = self._priority(body["priority"]) if "priority" in body else self._effective_priority(meta, row)
        params = json.loads(meta["params_json"])
        payload = {"queueId": queue_id, "priority": priority, "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                self._launcher_ready(conn, actor=actor, fallback_used=fallback_used, template=template)
                current = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if current is None or (current["status"] != "LAUNCH_FAILED" and current["status"] != "LAUNCHED"):
                    raise ExperimentError("queue_not_retryable", status=409)
                if current["status"] == "LAUNCHED":
                    run = conn.execute("SELECT status FROM bg_runs WHERE run_key=?", (current["launched_run_key"],)).fetchone()
                    if run is None or run["status"] not in {"failed", "stopped", "launch_incomplete", "completed"}:
                        raise ExperimentError("run_not_terminal", status=409)
                new_row = self._create_queue(conn, device_id=device_id, template=template, params=params,
                                             priority=priority, actor=actor, fallback_used=fallback_used,
                                             retry_of=queue_id, request_id=request_id)
                return {"apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                        "operation": "retry", "queueId": new_row["queue_id"], "retryOf": queue_id,
                        "state": new_row["status"], "templateId": template.template_id,
                        "parameters": params,
                        "priority": self._business_priority(new_row)
                        if self._row_has_column(new_row, "priority") else priority,
                        "owner": self._public_owner(actor, fallback_used)}
        return self._execute(device_id, request_id, "retry", payload, operation)

    def resume(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "queueId", "checkpoint", "priority", "fallback"})
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, template, grant = self._retry_source(device_id, queue_id, "resume")
        actor, fallback_used = self._owner(grant, body)
        checkpoint = body.get("checkpoint")
        if not isinstance(checkpoint, str) or not CHECKPOINT_RE.fullmatch(checkpoint):
            raise ExperimentError("invalid_checkpoint")
        priority = self._priority(body["priority"]) if "priority" in body else self._effective_priority(meta, row)
        payload = {"queueId": queue_id, "checkpoint": checkpoint, "priority": priority,
                   "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            with self._db() as conn:
                self._launcher_ready(conn, actor=actor, fallback_used=fallback_used, template=template)
                current = conn.execute("SELECT * FROM gpu_queue WHERE queue_id=?", (queue_id,)).fetchone()
                if current is None or (current["status"] != "LAUNCH_FAILED" and current["status"] != "LAUNCHED"):
                    raise ExperimentError("queue_not_retryable", status=409)
                if current["status"] == "LAUNCHED":
                    run = conn.execute("SELECT status FROM bg_runs WHERE run_key=?", (current["launched_run_key"],)).fetchone()
                    if run is None or run["status"] not in {"failed", "stopped", "launch_incomplete", "completed"}:
                        raise ExperimentError("run_not_terminal", status=409)
                if not template.supports_resume or not template.resume_parameter:
                    raise ExperimentError("resume_not_supported", status=409)
                params = json.loads(meta["params_json"])
                params[template.resume_parameter] = checkpoint
                params = template.normalise_params(params)
                new_row = self._create_queue(conn, device_id=device_id, template=template, params=params,
                                             priority=priority, actor=actor, fallback_used=fallback_used,
                                             resume_of=queue_id, request_id=request_id)
                return {"apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                        "operation": "resume", "queueId": new_row["queue_id"], "resumeOf": queue_id,
                        "state": new_row["status"], "templateId": template.template_id,
                        "parameters": params,
                        "priority": self._business_priority(new_row)
                        if self._row_has_column(new_row, "priority") else priority,
                        "owner": self._public_owner(actor, fallback_used)}
        return self._execute(device_id, request_id, "resume", payload, operation)

    def speedup_evidence(self, device_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        body = self._body(body)
        self._only(body, {"requestId", "queueId", "before", "after", "minSamples", "fallback"})
        request_id = _request_id(body.get("requestId"))
        queue_id = _identifier(body.get("queueId"), field_name="queue_id")
        meta, row, grant = self._grant_for_queue(device_id, queue_id, "evidence")
        actor, fallback_used = self._owner(grant, body)
        before, after = body.get("before"), body.get("after")
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            raise ExperimentError("invalid_evidence")
        min_samples = body.get("minSamples", 3)
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or not 1 <= min_samples <= 64:
            raise ExperimentError("invalid_evidence")
        try:
            if len(canonical_json({"before": dict(before), "after": dict(after)})) > 8192:
                raise ExperimentError("invalid_evidence")
        except (TypeError, ValueError):
            raise ExperimentError("invalid_evidence") from None
        # The monitor helper only consumes bounded numeric fields; arbitrary
        # incoming fields are never persisted or reflected in the response.
        payload = {"queueId": queue_id, "before": dict(before), "after": dict(after),
                   "minSamples": min_samples, "fallback": fallback_used}

        def operation() -> dict[str, Any]:
            comparison = compare_short_control(before, after, min_samples=min_samples)
            evidence_id = "ev_" + secrets.token_hex(10)
            result = {
                **comparison, "apiVersion": EXPERIMENT_API_VERSION, "source": "labops_mobile_monitor",
                "queueId": queue_id, "readOnly": True,
            }
            self.grants.save_evidence(evidence_id=evidence_id, device_hash=self._device_hash(device_id),
                                      repo_id=meta["repo_id"], queue_id=queue_id, result=result,
                                      created_at=self._now())
            return {"apiVersion": EXPERIMENT_API_VERSION, "requestId": request_id,
                    "operation": "speedup-evidence", "evidenceId": evidence_id,
                    "queueId": queue_id, "result": result,
                    "owner": self._public_owner(actor, fallback_used)}
        return self._execute(device_id, request_id, "evidence", payload, operation)


def experiment_http_contract() -> dict[str, Any]:
    """Stable route/field contract for an authenticated HTTP mount."""

    return {
        "apiVersion": EXPERIMENT_API_VERSION,
        "basePath": EXPERIMENT_PATH,
        "auth": "mobile_bearer_and_assistant_pairing_plus_project_grant",
        "serverOwnedTemplate": True,
        "parameterTransport": {
            "none": "direct fallback is allowed only for templates with no parameters",
            "codex": "parameterized template requires Codex orchestration; no silent fixed-entrypoint defaults",
            "queue_context": "guarded adapter must read this queue's frozen context only",
        },
        "fallback": {
            "auditActor": "secretary",
            "requiresHostAllowFallback": True,
            "requiresAdapterActorMatch": True,
        },
        "forbiddenClientFields": sorted(FORBIDDEN_CONTROL_FIELDS),
        "routes": {
            "GET /templates": {"grant": "view", "query": ["repoId"]},
            "GET /queue": {
                "grant": "view", "query": ["repoId"],
                # Keep the legacy order label for clients while making the
                # authoritative source explicit: mobile metadata is only a
                # migration fallback for an old NULL business value.
                "order": "priority_desc_created_asc",
                "prioritySource": "gpu_queue.priority",
            },
            "GET /operations": {"grant": "view", "query": ["requestId"], "readOnly": True,
                                 "response": ["requestId", "operation", "status", "state", "observed"]},
            "GET /start-context": {"grant": "start", "query": ["queueId"], "readOnly": True,
                                   "response": ["queueId", "repoId", "templateId", "status", "canFallback"]},
            "POST /enqueue": {"grant": "enqueue", "request": ["requestId", "templateId", "parameters", "priority", "fallback"]},
            "POST /cancel": {"grant": "cancel", "request": ["requestId", "queueId", "fallback"]},
            "POST /start": {"grant": "start", "request": ["requestId", "queueId", "fallback"]},
            "POST /stop": {"grant": "stop", "request": ["requestId", "queueId", "fallback"]},
            "POST /priority": {"grant": "priority", "request": ["requestId", "queueId", "priority", "fallback"]},
            "POST /retry": {"grant": "retry", "request": ["requestId", "queueId", "priority", "fallback"]},
            "POST /resume": {"grant": "resume", "request": ["requestId", "queueId", "checkpoint", "priority", "fallback"]},
            "POST /speedup-evidence": {"grant": "evidence", "request": ["requestId", "queueId", "before", "after", "minSamples", "fallback"]},
        },
        "safeResponseFields": ["apiVersion", "requestId", "operation", "status", "state", "observed",
                               "createdAt", "updatedAt", "error", "errorStatus", "queueId", "runId",
                               "repoId", "templateId", "parameters", "priority", "owner", "result", "canFallback",
                               "identity", "reconciliation", "dispatch", "dispatchAccepted"],
        "errorCodes": [
            "unauthorized", "project_grant_required", "operation_not_granted", "idempotency_conflict",
            "template_not_found", "invalid_parameter_value", "queue_not_found", "queue_not_waiting",
            "queue_not_startable", "launcher_unavailable", "background_launcher_required",
            "background_stop_required", "run_identity_unknown", "project_fingerprint_changed",
            "resume_not_supported", "operation_state_unknown", "codex_dispatch_required",
            "parameter_transport_unavailable", "fallback_host_not_authorized",
            "actor_dispatch_unavailable", "project_handoff_not_allowed",
            "business_db_provider_required", "business_priority_unavailable",
            "business_priority_invalid", "operation_not_found",
        ],
    }


def create_experiment_service(*, business_db: sqlite3.Connection | BusinessDBProvider | Callable[[], sqlite3.Connection],
                              grant_db: str | Path, templates: Sequence[ExperimentTemplate],
                              background: BackgroundAdapter, host_allow_fallback: bool = False,
                              clock: Callable[[], datetime | str] | None = None) -> ExperimentService:
    """Production factory for the mobile control plane.

    ``business_db`` must be an existing connection or a provider that opens a
    fresh connection per call (``ExistingBusinessDB(path)`` is the standard
    local choice).  No implicit ``initialize``/migration occurs.  ``templates``
    are trusted server registrations and ``background`` must be bound to the
    existing guarded background-run entrypoints; the HTTP boundary cannot
    construct either from request data.
    """
    # Protocol runtime checks are intentionally avoided; validate the two
    # actual methods so a host adapter can remain a small independent type.
    if background is None or not callable(getattr(background, "start", None)) or not callable(getattr(background, "stop", None)):
        raise ExperimentError("invalid_background_adapter")
    if isinstance(business_db, (str, Path)):
        raise ExperimentError("business_db_provider_required", status=503)
    grants = GrantStore(grant_db, clock=clock)
    registry = TemplateRegistry(templates)
    service = ExperimentService(
        business_db, registry, grants, background,
        host_allow_fallback=host_allow_fallback, clock=clock,
    )
    service._owns_grants = True
    return service


class ExperimentHTTP:
    """Small HTTP adapter; it never owns authentication or process control."""

    def __init__(self, service: ExperimentService):
        self.service = service

    def handle(self, device_id: str, method: str, path: str, params: Mapping[str, str] | None = None,
               body: Mapping[str, Any] | None = None) -> ExperimentHTTPResult:
        try:
            if not isinstance(method, str) or not isinstance(path, str):
                raise ExperimentError("invalid_request")
            parsed = urlsplit(path)
            if parsed.fragment:
                raise ExperimentError("invalid_request")
            route = parsed.path
            if route == EXPERIMENT_PATH:
                route = ""
            elif route.startswith(EXPERIMENT_PATH + "/"):
                route = route[len(EXPERIMENT_PATH):]
            else:
                raise ExperimentError("not_found", status=404)
            pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)
            query = dict(pairs)
            if len(query) != len(pairs):
                raise ExperimentError("invalid_query")
            if params:
                if query:
                    raise ExperimentError("invalid_query")
                query = dict(params)
            method = method.upper()
            if method == "GET" and route in {"/templates", "/queue", "/start-context", "/operations"}:
                if route == "/start-context":
                    allowed = {"queueId"}
                elif route == "/operations":
                    allowed = {"requestId"}
                else:
                    allowed = {"repoId"}
                if set(query) - allowed:
                    raise ExperimentError("invalid_query")
                if route == "/start-context":
                    queue_id = query.get("queueId")
                    if not queue_id:
                        raise ExperimentError("invalid_query")
                    payload = self.service.start_context(device_id, queue_id=queue_id)
                elif route == "/operations":
                    request_id = query.get("requestId")
                    if not request_id:
                        raise ExperimentError("invalid_query")
                    payload = self.service.operation_status(device_id, request_id=request_id)
                else:
                    repo_id = query.get("repoId")
                    payload = self.service.templates(device_id, repo_id=repo_id) if route == "/templates" else self.service.queue(device_id, repo_id=repo_id)
                return ExperimentHTTPResult(200, payload)
            if method == "POST":
                routes = {
                    "/enqueue": self.service.enqueue,
                    "/cancel": self.service.cancel,
                    "/start": self.service.start,
                    "/stop": self.service.stop,
                    "/priority": self.service.priority,
                    "/retry": self.service.retry,
                    "/resume": self.service.resume,
                    "/speedup-evidence": self.service.speedup_evidence,
                }
                callback = routes.get(route)
                if callback is None:
                    raise ExperimentError("not_found", status=404)
                if query:
                    raise ExperimentError("invalid_query")
                return ExperimentHTTPResult(200, callback(device_id, body or {}))
            raise ExperimentError("method_not_allowed", status=405)
        except ExperimentError as exc:
            return ExperimentHTTPResult(exc.status, {"error": exc.code})
        except sqlite3.Error:
            return ExperimentHTTPResult(503, {"error": "business_db_unavailable"})
        except (ValueError, TypeError):
            return ExperimentHTTPResult(400, {"error": "invalid_request"})


def handle_experiment_http(service: ExperimentService, *, device_id: str, method: str,
                           path: str, params: Mapping[str, str] | None = None,
                           body: Mapping[str, Any] | None = None) -> ExperimentHTTPResult:
    return ExperimentHTTP(service).handle(device_id, method, path, params, body)


__all__ = [
    "BackgroundAdapter", "BusinessDBProvider", "ExistingBusinessDB", "GuardedBackgroundAdapter",
    "ExperimentError", "ExperimentHTTP", "ExperimentHTTPResult", "ExperimentService",
    "ExperimentTemplate", "GrantStore", "ParameterSpec", "ProjectGrant", "TemplateRegistry",
    "EXPERIMENT_API_VERSION", "EXPERIMENT_PATH", "EXPERIMENT_ACTORS", "FALLBACK_ACTORS",
    "create_experiment_service",
    "experiment_http_contract", "handle_experiment_http",
]
