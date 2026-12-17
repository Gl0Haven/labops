"""Read-only training telemetry and ETA service for the mobile gateway.

This module is deliberately independent from :mod:`labops.mobile`.
``MobileMonitor`` owns no launcher, queue transition, or process-control
operation: its public surface can only read a query-only SQLite connection,
call registered metric adapters, and collect host telemetry.  The HTTP
contract at the end of the file is therefore safe to mount behind the
existing mobile authentication boundary without giving a phone a control
path.

The implementation has three small boundaries:

* :class:`MetricRegistry` accepts structured, numeric progress from a
  project-specific adapter.  Arbitrary adapter text is never returned.
* :class:`BoundedHistory` keeps a bounded in-memory trajectory and filters
  samples newer than the observation time, so ETA replay cannot use future
  data.
* :class:`MobileMonitor` joins public LabOps rows with the host/GPU snapshot,
  computes stage/experiment/queue estimates, and emits an allow-listed JSON
  object suitable for HTTP.

The code uses only read operations.  In particular, it does not import the
queue launcher, does not open a writable LabOps connection, and does not
create a metrics file or database table.
"""

from __future__ import annotations

import csv
import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence
from urllib.parse import parse_qs, urlsplit


MONITOR_API_VERSION = "2.0"
MONITOR_PATH = "/mobile/v2/monitor"
MONITOR_HISTORY_PATH = "/mobile/v2/monitor/history"
DEFAULT_HISTORY_SECONDS = 6 * 60 * 60
DEFAULT_HISTORY_SAMPLES = 240
MAX_HISTORY_SECONDS = 7 * 24 * 60 * 60
MAX_HISTORY_SAMPLES = 2000
MAX_RUNS = 100
MAX_QUEUE_ITEMS = 100
DEFAULT_METRICS_FILE_MAX_BYTES = 512 * 1024
DEFAULT_METRICS_FILE_MAX_LINES = 2048
DEFAULT_METRICS_FILE_MAX_SAMPLES = 240
MAX_METRICS_FILE_MAX_BYTES = 8 * 1024 * 1024
MAX_METRICS_FILE_MAX_LINES = 10000
MAX_METRICS_FILE_MAX_SAMPLES = 2000

_UTC = timezone.utc
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_METRIC_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
_GPU_UUID_RE = re.compile(r"^GPU-[A-Za-z0-9_-]{4,128}$")
_SENSITIVE_TEXT_RE = re.compile(
    r"(?ix)"
    r"(?:\b(?:api[ _-]*key|access[ _-]*token|authorization|bearer|password|passwd|"
    r"private[ _-]*key|credential|secret|token)\b|"
    r"(?:[A-Za-z]:[\\/]|\\\\|https?://|\.env\b|\.pem\b|\.key\b|"
    r"(?:^|\s)--[A-Za-z0-9_-]+|(?:^|\s)(?:python|pwsh|powershell|cmd|bash|sh)"
    r"(?:\.exe)?(?:\s|$)))"
)

_RUN_STATES = frozenset({
    "running", "completed", "failed", "stopped", "launch_incomplete",
    "orphaned", "unknown", "exited",
})
_QUEUE_STATES = frozenset({
    "DRAFT", "QUEUED", "ASKED", "WAIT_MANUAL", "WAIT_AUTO", "LAUNCHING",
    "LAUNCHED", "LAUNCH_FAILED", "CANCELLED",
})
_SOURCE_VALUES = frozenset({"background_run", "adopted", "labops", "unknown"})
_PHASE_WAIT_VALUES = frozenset({
    "manual", "manual_wait", "waiting", "wait", "queued", "pause", "paused",
    "human_wait", "approval", "awaiting_approval",
})
_PHASE_TERMINAL_VALUES = frozenset({"completed", "complete", "done", "failed", "stopped"})


class MonitorError(Exception):
    """Safe error for the monitor boundary.

    ``detail`` is intentionally not serialized by the HTTP helper.  It is
    useful to a local caller while preventing a database/path/adapter error
    from becoming a mobile information leak.
    """

    def __init__(self, code: str, *, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _utc_now() -> datetime:
    return datetime.now(_UTC)


def _as_utc(value: datetime | str | None, *, default: datetime | None = None) -> datetime:
    if value is None:
        return default or _utc_now()
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise MonitorError("invalid_timestamp") from exc
    else:
        raise MonitorError("invalid_timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_UTC)
    return parsed.astimezone(_UTC)


def _timestamp(value: datetime | str | None = None) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, (str, datetime)) or not value:
        return None
    try:
        return _as_utc(value)
    except MonitorError:
        return None


def _sample_time(sample: Mapping[str, Any]) -> datetime:
    return _parse_timestamp(sample.get("timestamp")) or datetime.min.replace(tzinfo=_UTC)


def _finite_number(value: Any, *, minimum: float | None = None,
                   maximum: float | None = None) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = value.strip()
            if not value:
                return None
            number = float(value)
        except (TypeError, ValueError):
            return None
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        return None
    if not math.isfinite(number):
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def _finite_integer(value: Any, *, minimum: int | None = None,
                    maximum: int | None = None) -> int | None:
    number = _finite_number(value)
    if number is None or int(number) != number:
        return None
    result = int(number)
    if minimum is not None and result < minimum:
        return None
    if maximum is not None and result > maximum:
        return None
    return result


def _safe_text(value: Any, *, limit: int = 80, fallback: str | None = None) -> str | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return fallback
    compact = re.sub(r"\s+", " ", value.replace("\r", " ").replace("\n", " ")).strip()
    if not compact or _SENSITIVE_TEXT_RE.search(compact):
        return fallback
    if len(compact) > limit:
        compact = compact[: limit - 1] + "…"
    return compact


def _safe_identifier(value: Any, *, limit: int = 128) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit or not _ID_RE.fullmatch(value):
        return None
    return value


def _short_identifier(value: Any, *, length: int = 12) -> str | None:
    identifier = _safe_identifier(value)
    if identifier is None or len(identifier) <= length:
        return identifier
    digest = hashlib.sha256(identifier.encode("ascii")).hexdigest()[:16]
    return f"{identifier[:length]}.{digest}"


def matching_run_ids(public_ids: Iterable[str], selector: str, *, allow_prefix: bool = False) -> list[str]:
    """Resolve a public ID, a full host key, or a legacy 12-character label."""
    ids = set(public_ids)
    if selector in ids:
        return [selector]
    public = _short_identifier(selector)
    if public in ids:
        return [public]
    if allow_prefix or len(selector) == 12:
        return sorted(key for key in ids if key.startswith(selector))
    return []


def filter_history_samples(history, *, selected=None, at=None, seconds=None) -> None:
    """Keep the published sample count and coverage aligned with the visible window."""
    cutoff = at - timedelta(seconds=seconds) if at is not None and seconds is not None else None
    samples = []
    for row in history.get("samples", []):
        if selected is not None and row.get("runId") not in selected:
            continue
        if cutoff is not None:
            timestamp = _parse_timestamp(row.get("timestamp"))
            if timestamp is None or not cutoff <= timestamp <= at:
                continue
        samples.append(row)
    progress = sum(any(key in row for key in ("step", "epoch", "throughput")) for row in samples)
    history.update(samples=samples, sampleCount=len(samples), coverage=round(progress / len(samples), 4) if samples else 0.0)
    if seconds is not None:
        history["windowSeconds"] = seconds
    if selected is not None:
        # Evaluation rows in the published cache carry no individual run identity.
        history.update(evaluationCount=0, intervalHitRate=None, medianAbsoluteRelativeError=None)


def _safe_metric_key(value: Any) -> str | None:
    if not isinstance(value, str) or not _METRIC_KEY_RE.fullmatch(value):
        return None
    if _SENSITIVE_TEXT_RE.search(value):
        return None
    return value[:64]


def _safe_status(value: Any, allowed: frozenset[str], fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    if value in allowed:
        return value
    lowered = value.lower()
    if lowered in allowed:
        return lowered
    upper = value.upper()
    if upper in allowed:
        return upper
    return fallback


def _jsonable_number(value: float | int | None) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
        ).fetchone() is not None
    except sqlite3.Error as exc:
        raise MonitorError("business_db_unavailable") from exc


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(conn, name):
        return set()
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({name})").fetchall()}
    except sqlite3.Error as exc:
        raise MonitorError("business_db_unavailable") from exc


def open_monitor_db(path: str | Path) -> sqlite3.Connection:
    """Open a business DB in strict SQLite read-only mode.

    No parent directory is created and no migration is attempted.  A missing
    or invalid path is represented by the safe ``business_db_unavailable``
    error rather than by returning filesystem details.
    """

    candidate = Path(path).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise MonitorError("business_db_unavailable") from exc
    if not resolved.is_file():
        raise MonitorError("business_db_unavailable")
    try:
        conn = sqlite3.connect(
            resolved.as_uri() + "?mode=ro", uri=True, timeout=5.0, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        if conn.execute("PRAGMA query_only").fetchone()[0] != 1:
            conn.close()
            raise MonitorError("business_db_unavailable")
        return conn
    except MonitorError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise MonitorError("business_db_unavailable") from exc


class MetricAdapter(Protocol):
    """Adapter contract used by :class:`MetricRegistry`.

    A callable adapter may accept ``(run, now)`` or ``(run)``.  ``run`` is a
    local row mapping for a non-confidential run.  The returned mapping must
    contain structured values such as ``step``, ``throughput``, ``loss`` and
    ``quality``; arbitrary text is discarded at the output boundary.
    """

    def collect(self, run: Mapping[str, Any], now: datetime) -> Mapping[str, Any] | None:
        ...


def _adapter_call(adapter: Any, run: Mapping[str, Any], now: datetime) -> Any:
    method = getattr(adapter, "collect", None)
    if method is None:
        method = adapter
    if not callable(method):
        raise TypeError("adapter_not_callable")
    try:
        return method(run, now)
    except TypeError:
        # Supporting the one-argument form keeps adapters easy to register and
        # avoids requiring introspection of user code.  The exception text is
        # never returned to the mobile client.
        return method(run)


def _first(mapping: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def _normalise_gpu(value: Any) -> list[dict[str, Any]]:
    values: list[Any]
    if isinstance(value, Mapping):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        return []
    result: list[dict[str, Any]] = []
    for raw in values[:16]:
        if not isinstance(raw, Mapping):
            continue
        item: dict[str, Any] = {}
        uuid = raw.get("uuid", raw.get("gpu_uuid", raw.get("gpuUuid")))
        if isinstance(uuid, str) and _GPU_UUID_RE.fullmatch(uuid):
            item["uuid"] = uuid
        pairs = (
            ("utilizationPct", ("utilizationPct", "utilization", "utilization_gpu"), 0, 100),
            ("memoryUsedMiB", ("memoryUsedMiB", "memory_used_mib", "memoryUsed"), 0, None),
            ("memoryTotalMiB", ("memoryTotalMiB", "memory_total_mib", "memoryTotal"), 0, None),
            ("temperatureC", ("temperatureC", "temperature_c", "temperature"), -50, 150),
            ("powerW", ("powerW", "power_w", "power"), 0, None),
        )
        for output, names, minimum, maximum in pairs:
            number = _finite_number(_first(raw, *names), minimum=minimum, maximum=maximum)
            if number is not None:
                item[output] = _jsonable_number(number)
        occupancy = _safe_status(raw.get("occupancy"), frozenset({"managed", "external", "unknown"}), "unknown")
        item["occupancy"] = occupancy
        # Keep an explicit unknown occupancy record even when WDDM or a
        # compute-process query provides no usable numeric field.  This lets
        # callers distinguish "GPU exists but ownership is unknown" from an
        # empty/failed host probe without inventing an idle/managed owner.
        if len(item) > 1 or item.get("uuid"):
            result.append(item)
    return result


def _normalise_quality(value: Any) -> dict[str, float | int]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, float | int] = {}
    for raw_key, raw_value in list(value.items())[:64]:
        key = _safe_metric_key(raw_key)
        number = _finite_number(raw_value)
        if key is not None and number is not None:
            result[key] = _jsonable_number(number)  # type: ignore[assignment]
    return result


def normalise_metrics(raw: Mapping[str, Any] | None, *, source: str,
                      default_timestamp: datetime, private_trial_scope: bool = False) -> dict[str, Any]:
    """Convert an adapter result to the fixed public metric vocabulary."""

    if not isinstance(raw, Mapping):
        return {"source": source, "timestamp": _timestamp(default_timestamp), "quality": {}, "gpu": []}
    nested = raw.get("metrics")
    merged: dict[str, Any] = dict(nested) if isinstance(nested, Mapping) else {}
    merged.update({key: value for key, value in raw.items() if key != "metrics"})

    result: dict[str, Any] = {
        "source": _safe_metric_key(source) or "adapter",
        "timestamp": _timestamp(_parse_timestamp(_first(merged, "timestamp", "updated_at", "updatedAt")) or default_timestamp),
        "quality": _normalise_quality(_first(merged, "quality", "quality_metrics", "qualityMetrics")),
        "gpu": _normalise_gpu(_first(merged, "gpu", "gpus", "gpu_metrics", "gpuMetrics")),
    }
    numeric_aliases = (
        ("step", ("step", "global_step", "globalStep"), 0, None),
        ("totalSteps", ("totalSteps", "total_steps", "steps_total"), 0, None),
        ("epoch", ("epoch", "current_epoch"), 0, None),
        ("totalEpochs", ("totalEpochs", "total_epochs", "epochs_total"), 0, None),
        ("throughput", ("throughput", "steps_per_second", "stepsPerSecond", "samples_per_second", "samplesPerSecond"), 0, None),
        ("loss", ("loss", "train_loss", "training_loss"), None, None),
        ("etaSeconds", ("etaSeconds", "eta_seconds"), 0, None),
        ("phaseCompleted", ("phaseCompleted", "phase_completed", "phase_completed_steps"), 0, None),
        ("phaseTotal", ("phaseTotal", "phase_total", "phase_total_steps"), 0, None),
        ("warmupSeconds", ("warmupSeconds", "warmup_seconds"), 0, None),
    )
    for output, names, minimum, maximum in numeric_aliases:
        number = _finite_number(_first(merged, *names), minimum=minimum, maximum=maximum)
        if number is not None:
            result[output] = _jsonable_number(number)
    phase = _safe_text(_first(merged, "phase", "stage"), limit=48)
    if phase:
        result["phase"] = phase
    scope = _first(merged,"progressScope","progress_scope")
    if scope in ("stage","experiment") or (private_trial_scope and scope == "trial"):
        result["progressScope"] = scope
    unit = _safe_text(_first(merged, "throughputUnit", "throughput_unit", "unit"), limit=32)
    if not unit and merged.get("throughput") is None:
        if _first(merged, "steps_per_second", "stepsPerSecond") is not None:
            unit = "steps/s"
        elif _first(merged, "samples_per_second", "samplesPerSecond") is not None:
            unit = "samples/s"
    if unit and re.fullmatch(r"[A-Za-z0-9/_ .-]+", unit):
        result["throughputUnit"] = unit
    started = _parse_timestamp(_first(merged, "phaseStartedAt", "phase_started_at"))
    if started:
        result["phaseStartedAt"] = _timestamp(started)
    status = _safe_status(merged.get("status"), _RUN_STATES, "unknown")
    if status != "unknown":
        result["status"] = status

    phases: list[dict[str, Any]] = []
    raw_phases = _first(merged, "phases", "stages", "phasePlan")
    if isinstance(raw_phases, (list, tuple)):
        for raw_phase in list(raw_phases)[:32]:
            if not isinstance(raw_phase, Mapping):
                continue
            name = _safe_text(_first(raw_phase, "name", "phase", "stage"), limit=48)
            if not name:
                continue
            item: dict[str, Any] = {"name": name}
            for output, names in (
                ("totalSteps", ("totalSteps", "total_steps")),
                ("completedSteps", ("completedSteps", "completed_steps", "step")),
                ("durationSeconds", ("durationSeconds", "duration_seconds")),
            ):
                number = _finite_number(_first(raw_phase, *names), minimum=0)
                if number is not None:
                    item[output] = _jsonable_number(number)
            phase_status = _safe_text(raw_phase.get("status"), limit=24)
            if phase_status:
                item["status"] = phase_status.lower()
            phases.append(item)
    if phases:
        result["phases"] = phases
    return result


def _metrics_path_is_reparse(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(os.path, "isjunction", lambda _value: False)(str(path)))
    except OSError:
        return True


def _metrics_contains_reparse(path: Path) -> bool:
    current = Path(os.path.abspath(str(path)))
    while True:
        if _metrics_path_is_reparse(current):
            return True
        if current.parent == current:
            return False
        current = current.parent


def _metrics_path_within(path: Path, root: Path) -> bool:
    try:
        Path(os.path.abspath(str(path))).relative_to(Path(os.path.abspath(str(root))))
        return True
    except (OSError, ValueError):
        return False


class RunFileMetricsAdapter:
    """Read fixed progress files from a trusted, recorded run directory.

    The adapter never walks a repository or follows an untrusted directory.
    A public ``bg_runs.run_dir`` is accepted only below ``<repo>/runs`` (or an
    explicitly supplied managed root), and only the two fixed filenames are
    read.  The returned ``samples`` list is an internal hand-off to
    :class:`MobileMonitor`; it is bounded and is not exposed as arbitrary file
    content.
    """

    FILE_NAMES = ("progress.json", "metrics.jsonl")

    def __init__(self, managed_roots: Sequence[str | Path] | None = None, *,
                 run_subdir: str = "runs",
                 max_file_bytes: int = DEFAULT_METRICS_FILE_MAX_BYTES,
                 max_lines: int = DEFAULT_METRICS_FILE_MAX_LINES,
                 max_samples: int = DEFAULT_METRICS_FILE_MAX_SAMPLES) -> None:
        if not isinstance(run_subdir, str) or not run_subdir or Path(run_subdir).is_absolute() \
                or ".." in Path(run_subdir).parts:
            raise MonitorError("invalid_metrics_root")
        if (isinstance(max_file_bytes, bool) or not 1 <= max_file_bytes <= MAX_METRICS_FILE_MAX_BYTES
                or isinstance(max_lines, bool) or not 1 <= max_lines <= MAX_METRICS_FILE_MAX_LINES
                or isinstance(max_samples, bool) or not 1 <= max_samples <= MAX_METRICS_FILE_MAX_SAMPLES):
            raise MonitorError("invalid_metrics_limit")
        roots: list[Path] = []
        for raw_root in managed_roots or ():
            candidate_root = Path(raw_root).expanduser()
            if not candidate_root.is_absolute() or _metrics_contains_reparse(candidate_root):
                raise MonitorError("invalid_metrics_root")
            try:
                root = candidate_root.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise MonitorError("invalid_metrics_root") from exc
            if not root.is_dir() or _metrics_path_is_reparse(root):
                raise MonitorError("invalid_metrics_root")
            roots.append(root)
        self.managed_roots = tuple(roots)
        self.run_subdir = run_subdir
        self.max_file_bytes = max_file_bytes
        self.max_lines = max_lines
        self.max_samples = max_samples

    @staticmethod
    def _safe_root(raw_path: Any) -> Path:
        if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
            raise MonitorError("run_context_unavailable")
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            raise MonitorError("run_context_unavailable")
        if _metrics_contains_reparse(candidate):
            raise MonitorError("metrics_reparse_blocked")
        try:
            root = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise MonitorError("run_context_unavailable") from exc
        if not root.is_dir():
            raise MonitorError("run_context_unavailable")
        return root

    def _run_directory(self, run: Mapping[str, Any]) -> Path:
        if bool(run.get("confidential")) or bool(run.get("_repo_confidential")):
            raise MonitorError("private_repo_blocked")
        repo_path = run.get("_repo_path") or run.get("repo_path")
        run_dir = run.get("run_dir") or run.get("runDirectory")
        repo_root = self._safe_root(repo_path)
        candidate = self._safe_root(run_dir)
        allowed_roots = self.managed_roots or (repo_root / self.run_subdir,)
        for raw_root in allowed_roots:
            try:
                root = raw_root.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if not root.is_dir() or _metrics_path_is_reparse(root):
                continue
            if _metrics_path_within(candidate, root) and not _metrics_path_is_reparse(candidate):
                return candidate
        raise MonitorError("metrics_root_blocked")

    def _read_file(self, run_dir: Path, filename: str) -> bytes | None:
        candidate = run_dir / filename
        if _metrics_path_is_reparse(candidate):
            raise MonitorError("metrics_reparse_blocked")
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            return None
        except (OSError, RuntimeError) as exc:
            raise MonitorError("metrics_read_error") from exc
        if not _metrics_path_within(resolved, run_dir) or _metrics_path_is_reparse(resolved):
            raise MonitorError("metrics_reparse_blocked")
        try:
            if not resolved.is_file():
                return None
            with resolved.open("rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                start = max(0, size - self.max_file_bytes)
                if start and filename != "metrics.jsonl":
                    raise MonitorError("metrics_file_too_large")
                handle.seek(max(0, start - 1))
                boundary = handle.read(1) if start else b"\n"
                data = handle.read(size - start)
                if boundary != b"\n":
                    # The retained tail may begin in a multibyte character or an
                    # arbitrary JSON value. Parse only after the line boundary.
                    _, separator, data = data.partition(b"\n")
                    if not separator:
                        raise MonitorError("metrics_sample_too_large")
        except MonitorError:
            raise
        except OSError as exc:
            raise MonitorError("metrics_read_error") from exc
        return data

    def _sample(self, raw: Any, *, now: datetime) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise MonitorError("metrics_invalid")
        timestamp = _parse_timestamp(_first(raw, "timestamp", "updated_at", "updatedAt"))
        if timestamp is None:
            raise MonitorError("metrics_invalid")
        return normalise_metrics(raw, source="run_file", default_timestamp=now)

    def _jsonl(self, data: bytes, *, now: datetime) -> list[dict[str, Any]]:
        lines = data.splitlines(keepends=True)[-self.max_lines:]
        samples: list[dict[str, Any]] = []
        for line in lines:
            if not line.strip():
                continue
            if len(line) > 64 * 1024:
                raise MonitorError("metrics_sample_too_large")
            try:
                raw = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if not line.endswith((b"\r", b"\n")):
                    # A producer can be between writes; revisit this last row
                    # when its remaining bytes arrive on the next sample.
                    continue
                raise MonitorError("metrics_invalid") from exc
            sample = self._sample(raw, now=now)
            sample_at = _parse_timestamp(sample.get("timestamp"))
            if sample_at is not None and sample_at <= now:
                samples.append(sample)
        return samples

    def _progress(self, data: bytes, *, now: datetime) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        try:
            raw = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, TypeError, json.JSONDecodeError) as exc:
            raise MonitorError("metrics_invalid") from exc
        if isinstance(raw, list):
            raw_samples = raw
            current_raw = None
        elif isinstance(raw, Mapping):
            raw_samples = raw.get("samples") or raw.get("history") or []
            current_raw = raw if _parse_timestamp(_first(raw, "timestamp", "updated_at", "updatedAt")) else None
        else:
            raise MonitorError("metrics_invalid")
        if not isinstance(raw_samples, list) or len(raw_samples) > self.max_samples:
            raise MonitorError("metrics_sample_limit")
        samples: list[dict[str, Any]] = []
        for item in raw_samples:
            sample = self._sample(item, now=now)
            sample_at = _parse_timestamp(sample.get("timestamp"))
            if sample_at is not None and sample_at <= now:
                samples.append(sample)
        current = self._sample(current_raw, now=now) if current_raw is not None else None
        if current is not None:
            current_at = _parse_timestamp(current.get("timestamp"))
            if current_at is None or current_at > now:
                current = None
        return current, samples

    @staticmethod
    def _dedupe(samples: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        timestamps: set[str] = set()
        for sample in sorted(samples, key=_sample_time):
            timestamp = str(sample.get("timestamp", ""))
            if not timestamp or timestamp in timestamps:
                continue
            timestamps.add(timestamp)
            result.append(dict(sample))
        return result

    def collect(self, run: Mapping[str, Any], now: datetime) -> Mapping[str, Any] | None:
        run_dir = self._run_directory(run)
        current: dict[str, Any] | None = None
        samples: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        found = False
        for filename in self.FILE_NAMES:
            try:
                data = self._read_file(run_dir, filename)
                if data is None:
                    continue
                found = True
                if filename == "progress.json":
                    current, history = self._progress(data, now=now)
                else:
                    history = self._jsonl(data, now=now)
                samples.extend(history)
            except MonitorError as exc:
                if exc.code == "metrics_reparse_blocked":
                    raise
                errors.append({"file": filename, "code": exc.code})
        if not current and not samples and errors:
            raise MonitorError(errors[0]["code"])
        if not found:
            raise MonitorError("metrics_file_missing")
        samples = self._dedupe(samples)
        # A snapshot may describe the plan once while JSONL carries only the
        # measurements that changed. Carry context forward, never an old metric.
        if current is not None:
            same_time = next((r for r in samples if r["timestamp"] == current["timestamp"]), None)
            if same_time is None:
                samples.append(current)
                samples.sort(key=_sample_time)
            else:
                for key, value in current.items():
                    if key not in same_time or same_time[key] in ({}, []):
                        same_time[key] = value
        context: dict[str, Any] = {}
        for row in samples:
            if row.get("phase") and context.get("phase") and row["phase"] != context["phase"]:
                context = {key: context[key] for key in ("phases",) if key in context}
            for key in ("phases", "phase", "phaseStartedAt", "phaseTotal", "progressScope", "totalSteps", "totalEpochs"):
                if key in row:
                    context[key] = row[key]
            for key, value in context.items():
                row.setdefault(key, value)
        if not samples:
            return None
        result = dict(samples[-1])
        result["samples"] = samples[-self.max_samples:]
        if errors:
            result["_fileErrors"] = errors
        return result


class MetricRegistry:
    """Thread-safe registry for project-specific structured metric adapters."""

    def __init__(self) -> None:
        self._adapters: dict[str, Any] = {}
        self._lock = threading.RLock()

    def register(self, name: str, adapter: MetricAdapter | Callable[..., Any]) -> None:
        safe_name = _safe_metric_key(name)
        if not safe_name:
            raise MonitorError("invalid_metric_adapter")
        if not callable(getattr(adapter, "collect", adapter)):
            raise MonitorError("invalid_metric_adapter")
        with self._lock:
            self._adapters[safe_name] = adapter

    def unregister(self, name: str) -> bool:
        with self._lock:
            return self._adapters.pop(name, None) is not None

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._adapters))

    def collect(self, run: Mapping[str, Any], now: datetime) -> tuple[dict[str, Any], list[dict[str, str]]]:
        merged: dict[str, Any] = {"quality": {}, "gpu": []}
        errors: list[dict[str, str]] = []
        with self._lock:
            adapters = tuple(self._adapters.items())
        for name, adapter in adapters:
            try:
                raw = _adapter_call(adapter, run, now)
                if not raw:
                    continue
                normalised = normalise_metrics(raw, source=name, default_timestamp=now)
            except MonitorError as exc:
                errors.append({"adapter": name, "code": exc.code})
                continue
            except Exception:
                errors.append({"adapter": name, "code": "adapter_failed"})
                continue
            raw_samples = raw.get("samples") if isinstance(raw, Mapping) else None
            if isinstance(adapter, RunFileMetricsAdapter):
                errors.extend({"adapter": name, **error} for error in raw.get("_fileErrors", ()))
            if isinstance(raw_samples, (list, tuple)):
                history_samples = merged.setdefault("_historySamples", [])
                for sample in list(raw_samples)[:MAX_METRICS_FILE_MAX_SAMPLES]:
                    if isinstance(sample, Mapping):
                        history_samples.append(dict(sample))
            for key, value in normalised.items():
                if key == "quality":
                    merged["quality"].update(value)
                elif key == "gpu":
                    if value:
                        merged["gpu"] = value
                elif key == "source":
                    # The source list is emitted separately and is restricted
                    # to registered names, never arbitrary adapter text.
                    continue
                elif key == "samples":
                    continue
                elif value is not None:
                    merged[key] = value
            merged.setdefault("sources", []).append(name)
            merged["source"] = "adapter"
        return merged, errors


_DEFAULT_REGISTRY = MetricRegistry()
_DEFAULT_REGISTRY.register("run_files", RunFileMetricsAdapter())


def register_metric_adapter(name: str, adapter: MetricAdapter | Callable[..., Any]) -> None:
    """Register an adapter in the process-local default registry."""

    _DEFAULT_REGISTRY.register(name, adapter)


def unregister_metric_adapter(name: str) -> bool:
    return _DEFAULT_REGISTRY.unregister(name)


@dataclass(frozen=True)
class HistoryConfig:
    max_samples: int = DEFAULT_HISTORY_SAMPLES
    max_age_seconds: int = DEFAULT_HISTORY_SECONDS

    def __post_init__(self) -> None:
        if isinstance(self.max_samples, bool) or not 1 <= self.max_samples <= MAX_HISTORY_SAMPLES:
            raise MonitorError("invalid_history_limit")
        if isinstance(self.max_age_seconds, bool) or not 1 <= self.max_age_seconds <= MAX_HISTORY_SECONDS:
            raise MonitorError("invalid_history_window")


class BoundedHistory:
    """Bounded, non-persistent trajectory history for ETA and evidence."""

    def __init__(self, *, max_samples: int = DEFAULT_HISTORY_SAMPLES,
                 max_age_seconds: int = DEFAULT_HISTORY_SECONDS) -> None:
        self.config = HistoryConfig(max_samples, max_age_seconds)
        self._samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._evaluations: dict[str, list[dict[str, float | bool]]] = defaultdict(list)
        self._lock = threading.RLock()

    @staticmethod
    def _copy_sample(sample: Mapping[str, Any], observed_at: datetime) -> dict[str, Any]:
        allowed = {
            "timestamp", "step", "totalSteps", "epoch", "totalEpochs", "phase",
            "throughput", "etaSeconds", "phaseCompleted", "phaseTotal", "status",
            "throughputUnit", "loss", "quality",
        }
        item = {key: sample[key] for key in allowed if key in sample}
        timestamp = _parse_timestamp(item.get("timestamp")) or observed_at
        item["timestamp"] = _timestamp(timestamp)
        for key in ("step", "totalSteps", "epoch", "totalEpochs", "throughput", "etaSeconds",
                    "phaseCompleted", "phaseTotal", "loss"):
            if key in item:
                number = _finite_number(item[key], minimum=None if key == "loss" else 0)
                if number is None:
                    item.pop(key, None)
                else:
                    item[key] = _jsonable_number(number)
        if "quality" in item:
            item["quality"] = _normalise_quality(item["quality"])
        if "throughputUnit" in item:
            item["throughputUnit"] = _safe_text(item["throughputUnit"], limit=32) or ""
        if "phase" in item:
            item["phase"] = _safe_text(item["phase"], limit=48) or "unknown"
        if "status" in item:
            item["status"] = _safe_status(item["status"], _RUN_STATES, "unknown")
        return item

    def append(self, run_id: str, sample: Mapping[str, Any], *, observed_at: datetime | str | None = None) -> bool:
        identifier = _safe_identifier(run_id)
        if not identifier or not isinstance(sample, Mapping):
            return False
        now = _as_utc(observed_at)
        item = self._copy_sample(sample, now)
        sample_at = _parse_timestamp(item["timestamp"]) or now
        # A future sample is retained nowhere.  This is the key invariant for
        # historical replay and ETA backtesting.
        if sample_at > now:
            return False
        with self._lock:
            bucket = self._samples[identifier]
            if any(value.get("timestamp") == item["timestamp"] for value in bucket):
                return False
            bucket.append(item)
            bucket.sort(key=_sample_time)
            cutoff = now - timedelta(seconds=self.config.max_age_seconds)
            bucket[:] = [
                value for value in bucket
                if (_parse_timestamp(value.get("timestamp")) or now) >= cutoff
            ][-self.config.max_samples:]
        return True

    def replay(self, run_id: str, *, until: datetime | str | None = None) -> list[dict[str, Any]]:
        identifier = _safe_identifier(run_id)
        if not identifier:
            return []
        limit = _as_utc(until) if until is not None else _utc_now()
        with self._lock:
            return [
                dict(sample)
                for sample in self._samples.get(identifier, ())
                if (_parse_timestamp(sample.get("timestamp")) or limit) <= limit
            ]

    def record_evaluation(self, run_id: str, *, hit: bool, relative_error: float | None) -> None:
        identifier = _safe_identifier(run_id)
        error = _finite_number(relative_error, minimum=0) if relative_error is not None else None
        if not identifier or error is None and relative_error is not None:
            return
        with self._lock:
            values = self._evaluations[identifier]
            values.append({"hit": bool(hit), "relativeError": error or 0.0})
            values[:] = values[-self.config.max_samples:]

    def report(self, run_id: str | None = None, *, now: datetime | str | None = None,
               window_seconds: int | None = None) -> dict[str, Any]:
        at = _as_utc(now)
        if window_seconds is not None and (
            isinstance(window_seconds, bool) or not 1 <= window_seconds <= MAX_HISTORY_SECONDS
        ):
            raise MonitorError("invalid_history_window")
        window = min(self.config.max_age_seconds, window_seconds or self.config.max_age_seconds)
        cutoff = at - timedelta(seconds=window)
        if run_id is None:
            with self._lock:
                samples = [
                    {**sample, "runId": _short_identifier(identifier) or "unknown"}
                    for identifier, bucket in self._samples.items()
                    for sample in bucket
                    if cutoff <= (_parse_timestamp(sample.get("timestamp")) or at) <= at
                ]
                evaluations = [item for bucket in self._evaluations.values() for item in bucket]
        else:
            samples = [sample for sample in self.replay(run_id, until=at)
                       if cutoff <= (_parse_timestamp(sample.get("timestamp")) or at)]
            with self._lock:
                evaluations = list(self._evaluations.get(run_id, ()))
        samples = sorted(samples, key=_sample_time)[-self.config.max_samples:]
        with_progress = sum(1 for sample in samples if any(key in sample for key in ("step", "epoch", "throughput")))
        coverage = with_progress / len(samples) if samples else 0.0
        series = [dict(sample) for sample in samples]
        return {
            "windowSeconds": window,
            "maxSamples": self.config.max_samples,
            "sampleCount": len(samples),
            "coverage": round(coverage, 4),
            "samples": series,
            "intervalHitRate": round(sum(bool(item["hit"]) for item in evaluations) / len(evaluations), 4)
            if evaluations else None,
            "medianAbsoluteRelativeError": round(statistics.median(
                [float(item["relativeError"]) for item in evaluations]
            ), 4) if evaluations else None,
            "evaluationCount": len(evaluations),
        }


def _sample_progress(sample: Mapping[str, Any]) -> float | None:
    for key in ("phaseCompleted", "step", "epoch"):
        number = _finite_number(sample.get(key), minimum=0)
        if number is not None:
            return number
    return None


def _throughput_unit(unit: Any) -> tuple[str, float]:
    """Return a comparable quantity and the number of seconds in its denominator."""
    name = str(unit or "").strip().lower().replace(" ", "")
    match = re.fullmatch(r"([a-z]+?)(?:/|per)(s|sec|second|min|minute|h|hr|hour)s?", name)
    if not match:
        return name, 1.0
    quantity, period = match.groups()
    seconds = 3600.0 if period in {"h", "hr", "hour"} else 60.0 if period in {"min", "minute"} else 1.0
    return quantity.removesuffix("s") + "/s", seconds


def _same_phase(sample: Mapping[str, Any], phase: str | None) -> bool:
    if not phase:
        return True
    sample_phase = _safe_text(sample.get("phase"), limit=48)
    # Older progress records often have no phase label.  They remain usable
    # for a labelled current phase; an explicitly different phase is the only
    # value that must be excluded from its rate calculation.
    return sample_phase in (None, "unknown", phase)


def _rates(samples: Sequence[Mapping[str, Any]], *, phase: str | None = None,
           counter: str = "step") -> list[float]:
    """Measure progress per second using one counter throughout the series."""
    selected = [sample for sample in samples if _same_phase(sample, phase)]
    selected.sort(key=_sample_time)
    values: list[float] = []
    previous_time = None
    previous_progress: float | None = None
    for sample in selected:
        progress = _finite_number(sample.get(counter), minimum=0)
        when = _parse_timestamp(sample.get("timestamp"))
        if progress is None or when is None or progress == previous_progress:
            continue
        if previous_progress is not None and previous_time is not None:
            elapsed = (when - previous_time).total_seconds()
            if progress < previous_progress:
                values.clear()
            elif elapsed > 0:
                values.append((progress - previous_progress) / elapsed)
        previous_progress, previous_time = progress, when
    return values


def _reported_rates(samples: Sequence[Mapping[str, Any]]) -> list[float]:
    """Keep the latest contiguous throughput series in comparable units."""
    values: list[float] = []
    previous_unit = None
    previous_progress = None
    for sample in samples:
        number = _finite_number(sample.get("throughput"), minimum=0)
        if number is None:
            continue
        unit, seconds = _throughput_unit(sample.get("throughputUnit"))
        progress = _sample_progress(sample)
        if unit != previous_unit or (progress is not None and previous_progress is not None and progress < previous_progress):
            values.clear()
            previous_progress = None
        previous_unit = unit
        if number > 0 and (progress is None or progress != previous_progress):
            values.append(number / seconds)
        previous_progress = progress
    return values


def _rate_change(rates: Sequence[float], *, min_samples: int,
                 decline_threshold: float) -> dict[str, Any] | None:
    """Find a sustained downward change using only the observed prefix.

    The split is deliberately selected from the earliest prefix that has a
    sufficiently long, consistently slower suffix.  A short sliding median
    would react to noise, while a median over the whole history would hide a
    real step-down until the run was nearly over.  The returned values are
    evidence for the choice made by the same estimator; callers never need to
    replay samples after the observation time.
    """

    values = [value for value in rates if math.isfinite(value) and value > 0]
    baseline_segment = max(3, int(min_samples))
    recent_segment = max(2, int(min_samples) - 1)
    if len(values) < baseline_segment + recent_segment:
        return None
    for split in range(baseline_segment, len(values) - recent_segment + 1):
        baseline_values = values[:split]
        recent_values = values[split:]
        baseline = statistics.median(baseline_values)
        recent = statistics.median(recent_values)
        if baseline <= 0 or recent <= 0:
            continue
        decline = 1.0 - recent / baseline
        # Require most of the suffix to remain below the baseline.  The
        # half-threshold margin avoids treating ordinary jitter around the
        # baseline as a change point.
        limit = baseline * (1.0 - decline_threshold / 2.0)
        sustained = sum(value <= limit for value in recent_values)
        required = max(recent_segment, int(math.ceil(len(recent_values) * 0.75)))
        if decline >= decline_threshold and sustained >= required:
            return {
                "detected": True,
                "changePointIndex": split,
                "baselinePerSecond": round(baseline, 6),
                "recentPerSecond": round(recent, 6),
                "declinePct": round(decline * 100.0, 2),
                "baselineSampleCount": len(baseline_values),
                "recentSampleCount": len(recent_values),
                "selection": "recent_contiguous",
            }
    return None


def _eta_record(seconds: float | None, *, status: str, confidence: float,
                samples: int, coverage: float, basis: Iterable[str], reason: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": status,
        "etaSeconds": None,
        "rangeSeconds": None,
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
        "sampleCount": int(samples),
        "coverage": round(max(0.0, min(1.0, coverage)), 4),
        "basis": sorted({str(value) for value in basis if value}),
    }
    if reason:
        result["reason"] = reason
    if seconds is not None and math.isfinite(seconds) and seconds >= 0:
        median_seconds = max(0, int(round(seconds)))
        low = max(0, int(math.floor(seconds * (0.78 if confidence >= 0.7 else 0.6))))
        high = max(low, int(math.ceil(seconds * (1.28 if confidence >= 0.7 else 1.7))))
        result["etaSeconds"] = median_seconds
        result["rangeSeconds"] = {"low": low, "high": high}
    # An alias keeps the contract convenient for a small client while the
    # structured range remains the authoritative field.
    result["etaRangeSeconds"] = result["rangeSeconds"]
    return result


class ETAEstimator:
    """Robust stage/experiment ETA and slowdown evidence calculator."""

    def __init__(self, *, warmup_samples: int = 1, min_samples: int = 3,
                 stall_after_seconds: int = 5 * 60, decline_threshold: float = 0.20) -> None:
        if not 0 <= warmup_samples <= 32 or not 1 <= min_samples <= 64:
            raise MonitorError("invalid_eta_parameters")
        if not 1 <= stall_after_seconds <= 7 * 24 * 60 * 60:
            raise MonitorError("invalid_eta_parameters")
        if not 0 < decline_threshold < 1:
            raise MonitorError("invalid_eta_parameters")
        self.warmup_samples = warmup_samples
        self.min_samples = min_samples
        self.stall_after_seconds = stall_after_seconds
        self.decline_threshold = decline_threshold

    def _phase_target(self, current: Mapping[str, Any]) -> tuple[str, float | None, float | None]:
        for counter, alias, total_key, total_alias in (
            ("phaseCompleted", "phase_completed", "phaseTotal", "phase_total"),
            ("step", "step", "totalSteps", "total_steps"),
            ("epoch", "epoch", "totalEpochs", "total_epochs"),
        ):
            total = _finite_number(_first(current, total_key, total_alias), minimum=0)
            if total is not None:
                return counter, _finite_number(_first(current, counter, alias), minimum=0), total
        return "step", None, None

    def _stalling(self, current: Mapping[str, Any], samples: Sequence[Mapping[str, Any]], now: datetime,
                  phase: str | None) -> bool:
        selected = [sample for sample in samples if _same_phase(sample, phase)]
        selected.sort(key=_sample_time)
        if not selected:
            return False
        latest = selected[-1]
        latest_at = _parse_timestamp(latest.get("timestamp"))
        latest_progress = _sample_progress(latest)
        if latest_at is None or latest_progress is None:
            return False
        current_progress = _sample_progress(current)
        if current_progress is not None and current_progress != latest_progress:
            return False
        for sample in reversed(selected[:-1]):
            progress = _sample_progress(sample)
            if progress is None:
                continue
            if progress != latest_progress:
                return (now - latest_at).total_seconds() >= self.stall_after_seconds
            latest_at = _parse_timestamp(sample.get("timestamp")) or latest_at
        return len(selected) >= 2 and (now - latest_at).total_seconds() >= self.stall_after_seconds

    def estimate(self, current: Mapping[str, Any], samples: Sequence[Mapping[str, Any]], *,
                 now: datetime | str | None = None) -> dict[str, Any]:
        at = _as_utc(now)
        usable = [sample for sample in samples
                  if (_parse_timestamp(sample.get("timestamp")) or at) <= at]
        usable.sort(key=_sample_time)
        phase = _safe_text(_first(current, "phase", "stage"), limit=48)
        phase_samples = [sample for sample in usable if _same_phase(sample, phase)]
        counter, completed, total = self._phase_target(current)
        rates = _rates(phase_samples, phase=phase, counter=counter)
        if self.warmup_samples and len(rates) > self.warmup_samples:
            rates = rates[self.warmup_samples:]
        rate_change = _rate_change(
            rates, min_samples=self.min_samples, decline_threshold=self.decline_threshold
        )
        rate = None
        if rates:
            rate = rate_change["recentPerSecond"] if rate_change else statistics.median(rates)
        else:
            quantity, seconds = _throughput_unit(current.get("throughputUnit"))
            reported = _finite_number(current.get("throughput"), minimum=0)
            if reported is not None and quantity == f"{counter}/s":
                rate = reported / seconds
        sample_count = len(phase_samples)
        coverage = sample_count / len(usable) if usable else 0.0
        status = _safe_status(current.get("status"), _RUN_STATES, "running")
        phase_key = (phase or "").lower()
        if status in {"failed", "stopped", "launch_incomplete", "orphaned", "exited"} or phase_key in {"failed", "stopped"}:
            reason = "exit_status_unknown" if status in {"orphaned", "exited"} else "run_ended_early"
            stage = _eta_record(None, status="unavailable", confidence=0.0, samples=sample_count,
                                coverage=coverage, basis=("terminal_state",), reason=reason)
            return {"stage": stage, "experiment": dict(stage)}
        if phase_key in _PHASE_WAIT_VALUES:
            stage = _eta_record(None, status="waiting", confidence=0.2, samples=sample_count,
                                coverage=coverage, basis=("phase",), reason="manual_wait")
        elif status == "completed" or phase_key in _PHASE_TERMINAL_VALUES:
            stage = _eta_record(0, status="complete", confidence=1.0, samples=sample_count,
                                coverage=coverage, basis=("terminal_state",))
        elif completed is not None and total is not None and completed >= total:
            stage = _eta_record(0, status="complete", confidence=0.95, samples=sample_count,
                                coverage=coverage, basis=("phase_progress",))
        elif (last_update := _parse_timestamp(current.get("timestamp"))) is not None and (
                at - last_update).total_seconds() >= self.stall_after_seconds:
            stage = _eta_record(None, status="stale", confidence=0.0, samples=sample_count,
                                coverage=coverage, basis=("history",), reason="telemetry_stale")
        elif self._stalling(current, usable, at, phase):
            stage = _eta_record(None, status="stalled", confidence=0.0, samples=sample_count,
                                coverage=coverage, basis=("history",), reason="no_progress")
        elif completed is None or total is None or rate is None or rate <= 0:
            stage = _eta_record(None, status="unavailable", confidence=0.1, samples=sample_count,
                                coverage=coverage, basis=("history",), reason="insufficient_progress")
        else:
            remaining = max(0.0, total - completed)
            confidence = min(0.95, 0.35 + min(0.45, len(rates) * 0.08) + (0.1 if phase else 0))
            if rate_change:
                # A detected change is useful evidence, but the post-change
                # rate has had less time to prove itself than the old rate.
                # Confidence recovers only with more observed slow samples;
                # _eta_record consequently widens the interval at the change.
                confidence = min(
                    confidence,
                    0.45 + min(0.35, rate_change["recentSampleCount"] * 0.04),
                )
            stage = _eta_record(remaining / rate, status="estimated", confidence=confidence,
                                samples=sample_count, coverage=coverage,
                                basis=("history" if rates else "throughput", "phase_progress"))
            if rate_change:
                stage["rateEvidence"] = rate_change
        experiment = self._experiment(current, usable, stage, at)
        return {"stage": stage, "experiment": experiment}

    def _experiment(self, current: Mapping[str, Any], samples: Sequence[Mapping[str, Any]],
                    stage: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        phases = current.get("phases")
        if current.get("status") == "completed":
            return _eta_record(0,status="complete",confidence=1,samples=len(samples),coverage=1,basis=("terminal_state",))
        if not isinstance(phases, (list, tuple)) or not phases:
            if current.get("progressScope") == "experiment" and current.get("phaseTotal") is None:
                return dict(stage)
            if stage["status"] in ("stale", "stalled", "waiting"):
                return dict(stage)
            return _eta_record(None,status="unknown",
                               confidence=0,samples=len(samples),coverage=0,basis=("stage_progress",),
                               reason="experiment_plan_missing")
        phase = _safe_text(_first(current, "phase", "stage"), limit=48)
        names = [_safe_text(item.get("name"), limit=48) for item in phases if isinstance(item, Mapping)]
        try:
            index = next(index for index, name in enumerate(names) if name and name == phase)
        except StopIteration:
            return _eta_record(None,status="unknown",confidence=0,samples=len(samples),coverage=0,
                               basis=("phase_plan",),reason="phase_not_in_plan")
        total_seconds = 0.0
        basis: list[str] = []
        confidence = float(stage.get("confidence", 0.0))
        if stage.get("etaSeconds") is None:
            return _eta_record(None, status=str(stage.get("status", "unavailable")), confidence=confidence,
                               samples=len(samples), coverage=0.0, basis=("phase_plan",),
                               reason=stage.get("reason"))
        total_seconds += float(stage["etaSeconds"])
        basis.extend(stage.get("basis", ()))
        for raw_phase in list(phases)[index + 1:]:
            if not isinstance(raw_phase, Mapping):
                continue
            name = _safe_text(raw_phase.get("name"), limit=48)
            if not name:
                continue
            raw_status = str(raw_phase.get("status", "")).lower()
            if raw_status in _PHASE_WAIT_VALUES:
                return _eta_record(None, status="waiting", confidence=0.2, samples=len(samples), coverage=0.0,
                                   basis=(*basis, "phase_plan"), reason="manual_wait")
            duration = _finite_number(_first(raw_phase, "durationSeconds", "duration_seconds"), minimum=0)
            done = _finite_number(_first(raw_phase, "completedSteps", "completed_steps"), minimum=0) or 0.0
            target = _finite_number(_first(raw_phase, "totalSteps", "total_steps"), minimum=0)
            phase_rates = _rates([sample for sample in samples if sample.get("phase") == name])
            if duration is None and target is not None and phase_rates:
                duration = max(0.0, target - done) / statistics.median(phase_rates)
                basis.append("phase_history")
                confidence = min(confidence, 0.72)
            if duration is None:
                return _eta_record(None, status="unavailable", confidence=min(confidence, 0.35),
                                   samples=len(samples), coverage=0.0, basis=(*basis, "phase_plan"),
                                   reason="future_phase_unknown")
            total_seconds += duration
            basis.append("phase_plan")
        return _eta_record(total_seconds, status="estimated", confidence=min(confidence, 0.9),
                           samples=len(samples), coverage=1.0 if samples else 0.0, basis=basis)

    def throughput_evidence(self, run_id: str, samples: Sequence[Mapping[str, Any]], *,
                            now: datetime | str | None = None,
                            external_gpu: bool | None = None) -> dict[str, Any]:
        at = _as_utc(now)
        usable = [sample for sample in samples
                  if (_parse_timestamp(sample.get("timestamp")) or at) <= at]
        usable.sort(key=_sample_time)
        phase = _safe_text(usable[-1].get("phase"), limit=48) if usable else None
        phase_samples = [sample for sample in usable if _same_phase(sample, phase)]
        rates = _reported_rates(phase_samples)
        if not rates:
            counter = next((key for key in ("step", "phaseCompleted", "epoch")
                            if phase_samples and phase_samples[-1].get(key) is not None), "step")
            rates = _rates(phase_samples, phase=phase, counter=counter)
        evidence: list[dict[str, Any]] = []
        reasons: list[str] = []
        rate_change = _rate_change(
            rates, min_samples=self.min_samples, decline_threshold=self.decline_threshold
        )
        if rate_change:
            reasons.append("throughput_decline")
            evidence.append({
                "kind": "throughput_decline",
                "phase": phase or "unknown",
                **rate_change,
                "sampleCount": len(rates),
                "sustainedSamples": rate_change["recentSampleCount"],
                "triggered": True,
            })
        eta_values = [_finite_number(sample.get("etaSeconds"), minimum=0) for sample in phase_samples]
        eta_values = [value for value in eta_values if value is not None]
        if len(eta_values) >= 3:
            previous = statistics.median(eta_values[:-1])
            latest = eta_values[-1]
            drift = (latest - previous) / previous if previous > 0 else 0.0
            if drift >= self.decline_threshold:
                reasons.append("eta_drift")
                evidence.append({
                    "kind": "eta_drift",
                    "previousSeconds": int(round(previous)),
                    "latestSeconds": int(round(latest)),
                    "driftPct": round(drift * 100, 2),
                    "sampleCount": len(eta_values),
                    "triggered": True,
                })
        # External occupancy is context, never a trigger on its own.  This
        # keeps one low-memory sample from causing a control action.
        if external_gpu is True:
            evidence.append({"kind": "external_gpu_occupancy", "triggered": False})
        return {
            "runId": _short_identifier(run_id),
            "triggered": bool(reasons),
            "reasons": sorted(set(reasons)),
            "evidence": evidence,
            "action": "observe_only",
            "canStart": False,
            "canStop": False,
        }


def compare_short_control(before: Mapping[str, Any], after: Mapping[str, Any], *, min_samples: int = 3) -> dict[str, Any]:
    """Compare two already-collected windows without launching a control run."""

    def value(source: Mapping[str, Any], *names: str) -> float | None:
        return _finite_number(_first(source, *names), minimum=0)

    before_samples = _finite_integer(_first(before, "sampleCount", "samples"), minimum=0) or 0
    after_samples = _finite_integer(_first(after, "sampleCount", "samples"), minimum=0) or 0
    result: dict[str, Any] = {
        "sampleCount": {"before": before_samples, "after": after_samples},
        "metrics": {},
        "triggered": False,
        "action": "observe_only",
        "canStart": False,
        "canStop": False,
    }
    for output, names in (
        ("throughput", ("throughput", "throughputPerSecond")),
        ("quality", ("quality", "qualityMetric")),
        ("memoryUsedMiB", ("memoryUsedMiB", "memory_used_mib")),
        ("etaSeconds", ("etaSeconds", "eta_seconds")),
    ):
        left = value(before, *names)
        right = value(after, *names)
        if left is None or right is None:
            continue
        result["metrics"][output] = {
            "before": _jsonable_number(left),
            "after": _jsonable_number(right),
            "delta": _jsonable_number(right - left),
            "relativeChangePct": round((right - left) / left * 100, 2) if left else None,
        }
    throughput = result["metrics"].get("throughput")
    if before_samples >= min_samples and after_samples >= min_samples and throughput:
        result["triggered"] = bool(throughput["after"] <= throughput["before"] * 0.8)
    return result


class HostMetricsCollector:
    """Collect Windows/portable host metrics using read-only OS APIs."""

    def __init__(self, *, disk_path: str | Path | None = None,
                 nvidia_smi: str = "nvidia-smi",
                 runner: Callable[..., Any] | None = None,
                 clock: Callable[[], datetime | str] | None = None) -> None:
        self.disk_path = Path(disk_path) if disk_path is not None else Path.cwd()
        self.nvidia_smi = nvidia_smi
        self._runner = runner or self._default_runner
        self._clock = clock or _utc_now
        self._last_network: tuple[datetime, int, int] | None = None
        self._last_system_times: tuple[datetime, int, int] | None = None

    @staticmethod
    def _default_runner(argv: Sequence[str], **kwargs: Any) -> Any:
        return subprocess.run(
            list(argv), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            shell=False, check=False, **kwargs,
        )

    @staticmethod
    def _result_text(result: Any) -> tuple[int, str]:
        code = _finite_integer(getattr(result, "returncode", 0)) or 0
        output = getattr(result, "stdout", "")
        return code, output if isinstance(output, str) else ""

    def _gpu(self, managed_pids: set[int] | None) -> tuple[list[dict[str, Any]], list[str]]:
        missing: list[str] = []
        query = [self.nvidia_smi,
                 "--query-gpu=gpu_uuid,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                 "--format=csv,noheader,nounits"]
        try:
            raw = self._runner(query, text=True, encoding="utf-8", errors="replace", timeout=3)
        except (OSError, subprocess.SubprocessError, TypeError):
            return [{"occupancy": "unknown"}], ["gpu", "gpu_occupancy"]
        returncode, output = self._result_text(raw)
        if returncode != 0:
            return [{"occupancy": "unknown"}], ["gpu", "gpu_occupancy"]
        rows: list[dict[str, Any]] = []
        for fields in csv.reader(output.splitlines(), skipinitialspace=True):
            if len(fields) < 6:
                continue
            item = _normalise_gpu({
                "gpu_uuid": fields[0].strip(),
                "utilization": fields[1].strip().replace("N/A", ""),
                "memoryUsedMiB": fields[2].strip().replace("N/A", ""),
                "memoryTotalMiB": fields[3].strip().replace("N/A", ""),
                "temperatureC": fields[4].strip().replace("N/A", ""),
                "powerW": fields[5].strip().replace("N/A", ""),
            })
            if item:
                rows.extend(item)
        if not rows:
            missing.append("gpu")
            return [{"occupancy": "unknown"}], [*missing, "gpu_occupancy"]

        # Query compute applications even when LabOps has no managed PID.  A
        # falsey managed set is not evidence that the GPU is idle: without
        # this query an unrelated process would be silently attributed to no
        # owner.  A failed/unsupported WDDM query remains explicitly unknown.
        app_query = [self.nvidia_smi, "--query-compute-apps=pid,gpu_uuid", "--format=csv,noheader,nounits"]
        try:
            app_result = self._runner(app_query, text=True, encoding="utf-8", errors="replace", timeout=3)
            app_code, app_output = self._result_text(app_result)
        except (OSError, subprocess.SubprocessError, TypeError):
            app_code, app_output = 1, ""
        if app_code != 0:
            missing.append("gpu_occupancy")
            for item in rows:
                item["occupancy"] = "unknown"
        else:
            by_uuid: dict[str, list[int]] = defaultdict(list)
            for fields in csv.reader(app_output.splitlines(), skipinitialspace=True):
                if len(fields) < 2:
                    continue
                pid = _finite_integer(fields[0].strip(), minimum=1)
                uuid = fields[1].strip()
                if pid is not None and _GPU_UUID_RE.fullmatch(uuid):
                    by_uuid[uuid].append(pid)
            managed = managed_pids or set()
            for item in rows:
                uuid = item.get("uuid")
                pids = by_uuid.get(uuid, [])
                if not pids:
                    item["occupancy"] = "unknown"
                elif managed and all(pid in managed for pid in pids):
                    item["occupancy"] = "managed"
                else:
                    # With no managed PID proof, every observed compute owner
                    # is external to the monitored LabOps set.
                    item["occupancy"] = "external"
        return rows, missing

    def _psutil_metrics(self, at: datetime) -> tuple[dict[str, Any], list[str]] | None:
        try:
            import psutil  # type: ignore
        except ImportError:
            return None
        missing: list[str] = []
        metrics: dict[str, Any] = {}
        try:
            cpu = _finite_number(psutil.cpu_percent(interval=None), minimum=0, maximum=100)
            if cpu is not None:
                metrics["cpu"] = {"utilizationPct": _jsonable_number(cpu)}
            else:
                missing.append("cpu")
            memory = psutil.virtual_memory()
            total = _finite_number(getattr(memory, "total", None), minimum=0)
            available = _finite_number(getattr(memory, "available", None), minimum=0)
            if total is not None and available is not None and total > 0:
                used = max(0.0, total - available)
                metrics["memory"] = {
                    "usedMiB": int(round(used / 1024 / 1024)),
                    "totalMiB": int(round(total / 1024 / 1024)),
                    "utilizationPct": round(used / total * 100, 2),
                }
            else:
                missing.append("memory")
            net = psutil.net_io_counters()
            sent = _finite_number(getattr(net, "bytes_sent", None), minimum=0)
            received = _finite_number(getattr(net, "bytes_recv", None), minimum=0)
            if sent is not None and received is not None:
                metrics["network"] = self._network_sample(at,int(sent),int(received))
            else:
                missing.append("network")
            return metrics, missing
        except Exception:
            return None

    def _network_sample(self, at, sent, received):
        view = {"bytesSent":sent,"bytesReceived":received}
        if self._last_network is not None:
            previous, old_sent, old_received = self._last_network
            dt = (at-previous).total_seconds()
            if dt > 0 and sent >= old_sent and received >= old_received:
                view["sentBytesPerSec"] = round((sent-old_sent)/dt,2)
                view["receivedBytesPerSec"] = round((received-old_received)/dt,2)
        self._last_network = (at,sent,received)
        return view

    def _windows_network(self, at):
        if os.name != "nt" or not (pwsh := shutil.which("pwsh")):
            return None
        # .NET exposes 64-bit counters. Only totals leave the subprocess.
        script = """$ErrorActionPreference='Stop'
[long]$sent=0
[long]$received=0
foreach ($adapter in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
    if ($adapter.OperationalStatus -eq 'Up' -and $adapter.NetworkInterfaceType -ne 'Loopback') {
        $counters=$adapter.GetIPStatistics()
        $sent+=$counters.BytesSent
        $received+=$counters.BytesReceived
    }
}
Write-Output "$sent,$received" """
        try:
            result = self._runner([pwsh,"-NoProfile","-NonInteractive","-Command",script],
                                  timeout=4,text=True,encoding="utf-8",errors="replace")
            code, raw = self._result_text(result)
            match = re.fullmatch(r"(\d+),(\d+)",raw.strip())
            if not code and match:
                return self._network_sample(at,int(match[1]),int(match[2]))
        except (OSError,subprocess.SubprocessError):
            pass
        return None

    @staticmethod
    def _windows_memory() -> dict[str, Any] | None:
        if os.name != "nt":
            return None
        try:
            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            total = int(status.ullTotalPhys / 1024 / 1024)
            available = int(status.ullAvailPhys / 1024 / 1024)
            return {"usedMiB": max(0, total - available), "totalMiB": total,
                    "utilizationPct": int(status.dwMemoryLoad)}
        except Exception:
            return None

    def _windows_cpu(self, at: datetime) -> dict[str, Any] | None:
        """Read aggregate CPU time without spawning a command shell."""

        if os.name != "nt":
            return None
        try:
            class FileTime(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

            idle = FileTime()
            kernel = FileTime()
            user = FileTime()
            if not ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None

            def as_ticks(value: FileTime) -> int:
                return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)

            idle_ticks = as_ticks(idle)
            total_ticks = as_ticks(kernel) + as_ticks(user)
            previous = self._last_system_times
            self._last_system_times = (at, idle_ticks, total_ticks)
            if previous is None:
                return {"utilizationPct": None}
            _, previous_idle, previous_total = previous
            total_delta = total_ticks - previous_total
            idle_delta = idle_ticks - previous_idle
            if total_delta <= 0:
                return {"utilizationPct": None}
            return {"utilizationPct": round(max(0.0, min(100.0,
                (1.0 - idle_delta / total_delta) * 100.0)), 2)}
        except Exception:
            return None

    def collect(self, *, managed_pids: Iterable[int] | None = None,
                now: datetime | str | None = None) -> dict[str, Any]:
        at = _as_utc(now if now is not None else self._clock())
        missing: list[str] = []
        metrics: dict[str, Any] = {}
        psutil_result = self._psutil_metrics(at)
        if psutil_result is not None:
            metrics.update(psutil_result[0])
            missing.extend(psutil_result[1])
        else:
            cpu = self._windows_cpu(at)
            if cpu is not None:
                metrics["cpu"] = cpu
            memory = self._windows_memory()
            if memory is not None:
                metrics["memory"] = memory
            else:
                missing.append("memory")
            network = self._windows_network(at)
            if network is None:
                missing.append("network")
            else:
                metrics["network"] = network
            if cpu is None:
                missing.append("cpu")
        try:
            usage = shutil.disk_usage(self.disk_path)
            total = int(usage.total / 1024 / 1024)
            free = int(usage.free / 1024 / 1024)
            metrics["disk"] = {"freeMiB": max(0, free), "totalMiB": max(0, total),
                                "usedMiB": max(0, total - free),
                                "utilizationPct": round((total - free) / total * 100, 2) if total else None}
        except OSError:
            missing.append("disk")
        gpu, gpu_missing = self._gpu(set(managed_pids or ()))
        metrics["gpu"] = gpu
        missing.extend(gpu_missing)
        source = "windows" if os.name == "nt" else "portable"
        unique_missing = sorted(set(missing))
        return {
            "collectedAt": _timestamp(at),
            "source": source,
            "status": "ok" if not unique_missing else ("partial" if metrics else "unavailable"),
            "missing": unique_missing,
            **metrics,
        }


def _parse_progress_hint(value: Any, *, now: datetime, private_trial_scope: bool = False) -> dict[str, Any]:
    if not isinstance(value, str) or not value or len(value) > 4096:
        return {}
    parsed: Any = None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, Mapping):
        return normalise_metrics(parsed, source="run_progress", default_timestamp=now,
                                 private_trial_scope=private_trial_scope)
    # Only parse numeric key/value hints.  No original hint text is returned.
    result: dict[str, Any] = {}
    patterns = {
        "step": r"(?:^|\s)(?:step|global_step)\s*[:=]\s*(\d+(?:\.\d+)?)",
        "totalSteps": r"(?:^|\s)(?:total_steps|steps_total)\s*[:=]\s*(\d+(?:\.\d+)?)",
        "epoch": r"(?:^|\s)epoch\s*[:=]\s*(\d+(?:\.\d+)?)",
        "totalEpochs": r"(?:^|\s)(?:total_epochs|epochs_total)\s*[:=]\s*(\d+)",
        "throughput": r"(?:^|\s)throughput\s*[:=]\s*(\d+(?:\.\d+)?)",
        "steps_per_second": r"(?:^|\s)steps_per_second\s*[:=]\s*(\d+(?:\.\d+)?)",
        "samples_per_second": r"(?:^|\s)samples_per_second\s*[:=]\s*(\d+(?:\.\d+)?)",
        "fps": r"(?:^|\s)fps\s*[:=]\s*(\d+(?:\.\d+)?)",
        "loss": r"(?:^|\s)loss\s*[:=]\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, value, re.IGNORECASE)
        if match:
            result[key] = float(match.group(1))
    for match in re.finditer(
        r"\b(global_step|step|batch|iter(?:ation)?|epoch|eval|validation)\s*[:=]?\s*\[?\s*"
        r"(\d{1,15})\s*/\s*(\d{1,15})\b", value, re.IGNORECASE,
    ):
        label = match.group(1).lower()
        count, total = int(match.group(2)), int(match.group(3))
        if total <= 0 or count > total:
            continue
        if label == "epoch":
            result.update(epoch=count, totalEpochs=total)
        elif label in {"eval", "validation"}:
            result.update(phase=label, phaseCompleted=count, phaseTotal=total)
        else:
            result.update(step=count, totalSteps=total)
    # tqdm provides an iteration count with an explicit progress bar. An
    # unrelated fraction (date, file path, memory ratio) is not progress.
    bar = re.search(r"\d{1,3}%\|[^|\r\n]{0,160}\|\s*(\d{1,15})/(\d{1,15})\s*\[", value)
    if bar and "totalSteps" not in result:
        count, total = map(int, bar.groups())
        if 0 <= count <= total and total > 0:
            result.update(step=count, totalSteps=total)
            rate = re.search(r",\s*(\d+(?:\.\d+)?)\s*(it/s|s/it)\s*[,\]]", value[bar.end():])
            if rate and float(rate.group(1)) > 0:
                speed = float(rate.group(1))
                result["steps_per_second"] = speed if rate.group(2) == "it/s" else 1 / speed
    if "fps" in result and not any(key in result for key in ("throughput", "samples_per_second", "steps_per_second")):
        result["throughput"] = result["fps"]
        result["throughputUnit"] = "frames/s"
    phase = re.search(r"(?:^|\s)(?:phase|stage)\s*[:=]\s*([A-Za-z0-9_.:-]{1,48})", value, re.IGNORECASE)
    if phase:
        result["phase"] = phase.group(1)
    return normalise_metrics(result, source="run_progress", default_timestamp=now) if result else {}


def _public_run_row(row: Mapping[str, Any], *, now: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    from .mobile_run_label import run_label
    run_key = _safe_identifier(row.get("run_key"))
    title = _safe_text(row.get("title"), limit=80, fallback="来源未知") or "来源未知"
    name, summary = run_label(title, None)
    public: dict[str, Any] = {
        "runId": _short_identifier(run_key) or "unknown",
        "status": _safe_status(row.get("status"), _RUN_STATES, "unknown"),
        "source": _safe_status(row.get("source"), _SOURCE_VALUES, "unknown"),
        "title": title,
        "experimentName": name,
        "summary": summary,
    }
    project = _safe_identifier(row.get("repo_id"), limit=80)
    if project is not None:
        public["project"] = project
    for output, input_key in (("startedAt", "started_at"), ("finishedAt", "finished_at"), ("updatedAt", "updated_at")):
        parsed = _parse_timestamp(row.get(input_key))
        if parsed:
            public[output] = _timestamp(parsed)
    internal = dict(row)
    internal["_run_id"] = run_key or "unknown"
    return public, internal


def _public_queue_row(row: Mapping[str, Any], *, position: int, now: datetime) -> dict[str, Any]:
    created = _parse_timestamp(row.get("created_at"))
    updated = _parse_timestamp(row.get("updated_at"))
    result: dict[str, Any] = {
        "queueId": _short_identifier(row.get("queue_id")) or "unknown",
        "status": _safe_status(row.get("status"), _QUEUE_STATES, "unknown"),
        "title": _safe_text(row.get("title"), limit=80, fallback="来源未知") or "来源未知",
        "position": position,
    }
    if created:
        result["createdAt"] = _timestamp(created)
        result["waitingSeconds"] = max(0, int((now - created).total_seconds()))
    if updated:
        result["updatedAt"] = _timestamp(updated)
    return result


def _query_public_rows(conn: sqlite3.Connection, table: str, fields: Sequence[str], *, limit: int,
                       order: str) -> list[sqlite3.Row]:
    columns = _table_columns(conn, table)
    repo_columns = _table_columns(conn, "repos")
    # Confidentiality is a positive proof requirement.  A legacy/custom DB
    # without the marker is not treated as public by this endpoint.
    if not columns or "confidential" not in repo_columns:
        return []
    selected = [f"item.{field}" if field in columns else f"NULL AS {field}" for field in fields]
    if table == "bg_runs" and "path" in repo_columns:
        # Kept only inside the worker/adapter boundary.  _public_run_row does
        # not serialize this path, but the fixed run-file adapter needs the
        # public repository root to prove that run_dir is managed.
        selected.append("repo.path AS _repo_path")
    order_sql = order
    for field in ("status", "started_at", "created_at", "queue_id", "run_key"):
        if field not in columns:
            order_sql = order_sql.replace(f"item.{field}", "NULL")
    pending_filter = ""
    if table == "gpu_queue" and "status" in columns:
        pending_filter = "WHERE item.status NOT IN ('LAUNCHED','LAUNCH_FAILED','CANCELLED') "
    sql = (
        f"SELECT {', '.join(selected)} FROM {table} AS item "
        "INNER JOIN repos AS repo ON repo.repo_id=item.repo_id AND repo.confidential=0 "
        f"{pending_filter}ORDER BY {order_sql} LIMIT ?"
    )
    try:
        return conn.execute(sql, (limit,)).fetchall()
    except sqlite3.Error as exc:
        raise MonitorError("business_db_unavailable") from exc


def _queue_eta(queue_item: Mapping[str, Any], *, position: int,
               active_eta: Sequence[float], completed_durations: Sequence[float],
               active_run_count: int = 0, external_gpu: bool = False,
               preceding_blocked: bool = False) -> dict[str, Any]:
    """Estimate when a queue item can start without filling unknown gaps.

    A queue ETA is only ``ready`` when there is no running predecessor, no
    external GPU owner and no manual/unknown queue predecessor.  In
    particular, a running job without an ETA is a hard unknown: completed
    history may not be used to turn that unknown wait into ``0`` seconds.
    ``preceding_blocked`` is carried forward by the caller so later queue
    items cannot be presented as ready while an earlier item is unresolved.
    """
    status = _safe_status(queue_item.get("status"), _QUEUE_STATES, "unknown")
    if preceding_blocked:
        return _eta_record(None, status="unknown", confidence=0.0,
                           samples=0, coverage=0.0, basis=("queue",),
                           reason="preceding_queue_eta_unavailable")
    if external_gpu:
        return _eta_record(None, status="waiting", confidence=0.0,
                           samples=0, coverage=0.0, basis=("queue", "host"),
                           reason="external_gpu_busy")
    if active_run_count > len(active_eta):
        return _eta_record(None, status="unknown", confidence=0.0,
                           samples=0, coverage=0.0, basis=("queue", "active_run"),
                           reason="active_run_eta_unavailable")
    if status in {"WAIT_MANUAL", "ASKED"}:
        return _eta_record(None, status="waiting", confidence=0.0,
                           samples=0, coverage=0.0, basis=("queue",),
                           reason="manual_approval_required")
    if status in {"WAIT_AUTO", "LAUNCHING"}:
        return _eta_record(None, status="waiting", confidence=0.0,
                           samples=0, coverage=0.0, basis=("queue",),
                           reason="queue_action_pending")
    if status == "DRAFT":
        return _eta_record(None, status="waiting", confidence=0.0,
                           samples=0, coverage=0.0, basis=("queue",),
                           reason="queue_registration_pending")
    if status not in {"QUEUED"}:
        return _eta_record(None, status="unavailable", confidence=0.1,
                           samples=0, coverage=0.0, basis=("queue",),
                           reason="queue_state_not_actionable")
    duration = statistics.median(completed_durations) if completed_durations else None
    # The host gate waits for every currently running job. Their remaining
    # times overlap; jobs that are still in the queue wait sequentially.
    remaining_active = max(active_eta, default=0.0)
    if position == 0 and not active_eta:
        return _eta_record(0, status="ready", confidence=0.9, samples=len(completed_durations),
                           coverage=1.0 if completed_durations else 0.0, basis=("queue",))
    if position > 0 and duration is None:
        return _eta_record(None, status="unavailable", confidence=0.1, samples=0, coverage=0,
                           basis=("queue",), reason="insufficient_queue_history")
    seconds = remaining_active + (duration or 0.0) * position
    basis = ["queue"]
    if active_eta:
        basis.append("active_run_eta")
    if duration is not None:
        basis.append("completed_run_history")
    return _eta_record(seconds, status="estimated", confidence=0.45 if duration is None else 0.7,
                       samples=len(completed_durations), coverage=1.0 if duration else 0.0, basis=basis)


class MobileMonitor:
    """Read-only monitor facade used by the future HTTP route."""

    def __init__(self, business_db: str | Path | sqlite3.Connection, *,
                 registry: MetricRegistry | None = None,
                 host: HostMetricsCollector | None = None,
                 history: BoundedHistory | None = None,
                 estimator: ETAEstimator | None = None,
                 clock: Callable[[], datetime | str] | None = None,
                 max_runs: int = MAX_RUNS, max_queue: int = MAX_QUEUE_ITEMS) -> None:
        if isinstance(max_runs, bool) or not 1 <= max_runs <= MAX_RUNS:
            raise MonitorError("invalid_monitor_limit")
        if isinstance(max_queue, bool) or not 1 <= max_queue <= MAX_QUEUE_ITEMS:
            raise MonitorError("invalid_monitor_limit")
        self.business_db = business_db
        self.registry = registry or _DEFAULT_REGISTRY
        self.host = host or HostMetricsCollector(clock=clock)
        self.history = history or BoundedHistory()
        self.estimator = estimator or ETAEstimator()
        self.clock = clock or _utc_now
        self.max_runs = max_runs
        self.max_queue = max_queue

    def _connection(self) -> tuple[sqlite3.Connection, bool]:
        if isinstance(self.business_db, sqlite3.Connection):
            try:
                self.business_db.execute("PRAGMA query_only=ON")
                if self.business_db.execute("PRAGMA query_only").fetchone()[0] != 1:
                    raise MonitorError("business_db_unavailable")
            except (sqlite3.Error, TypeError) as exc:
                raise MonitorError("business_db_unavailable") from exc
            return self.business_db, False
        return open_monitor_db(self.business_db), True

    def active_process_ids(self) -> set[int]:
        """Return managed public-run PIDs for host occupancy classification.

        The IDs stay inside the worker and are never serialized.  The query is
        intentionally separate from the mobile payload so a host collector can
        distinguish external GPU users without exposing process identity.
        """

        conn, owned = self._connection()
        try:
            if not _table_exists(conn, "bg_runs") or "confidential" not in _table_columns(conn, "repos"):
                return set()
            rows = conn.execute(
                "SELECT item.pid FROM bg_runs AS item "
                "INNER JOIN repos AS repo ON repo.repo_id=item.repo_id AND repo.confidential=0 "
                "WHERE item.status='running' AND item.pid IS NOT NULL"
            ).fetchall()
            return {
                pid for pid in (_finite_integer(row[0], minimum=1) for row in rows)
                if pid is not None
            }
        except sqlite3.Error as exc:
            raise MonitorError("business_db_unavailable") from exc
        finally:
            if owned:
                conn.close()

    def observe(self, *, run_id: str | None = None,
                history_seconds: int | None = None) -> dict[str, Any]:
        now = _as_utc(self.clock())
        if history_seconds is not None:
            if isinstance(history_seconds, bool) or not 1 <= history_seconds <= MAX_HISTORY_SECONDS:
                raise MonitorError("invalid_history_window")
        selector = _safe_identifier(run_id) if run_id is not None else None
        if run_id is not None and not selector:
            raise MonitorError("invalid_run_id")
        conn, owned = self._connection()
        try:
            run_rows = _query_public_rows(
                conn, "bg_runs",
                ("run_key", "repo_id", "status", "source", "title", "started_at", "finished_at",
                 "run_dir", "progress_hint", "progress_at", "updated_at", "pid"),
                limit=self.max_runs, order="CASE WHEN item.status='running' THEN 0 ELSE 1 END, item.started_at DESC, item.run_key",
            )
            queue_rows = _query_public_rows(
                conn, "gpu_queue",
                ("queue_id", "repo_id", "status", "title", "created_at", "updated_at"),
                limit=self.max_queue, order="item.created_at, item.queue_id",
            )
        finally:
            if owned:
                conn.close()

        public_runs: list[dict[str, Any]] = []
        eta_by_run: dict[str, Any] = {}
        active_run_ids: set[str] = set()
        evidence: list[dict[str, Any]] = []
        active_pids: set[int] = set()
        completed_durations: list[float] = []
        selected_history_id: str | None = None
        visible_ids = [_short_identifier(row["run_key"]) for row in run_rows]
        matches = set(matching_run_ids(filter(None, visible_ids), selector, allow_prefix=True)) if selector else None
        for row in run_rows:
            row_mapping = dict(row)
            public, internal = _public_run_row(row_mapping, now=now)
            full_id = internal.get("_run_id")
            selected = matches is None or public["runId"] in matches
            if selector and selected and full_id and selected_history_id is None:
                selected_history_id = full_id
            pid = _finite_integer(row["pid"], minimum=1) if "pid" in row.keys() else None
            if pid and public["status"] == "running":
                active_pids.add(pid)
            if public["status"] == "running":
                active_run_ids.add(public["runId"])
            hint_at = _parse_timestamp(row["progress_at"]) or _parse_timestamp(row["updated_at"]) or now
            parsed_hint = _parse_progress_hint(row["progress_hint"], now=hint_at) if "progress_hint" in row.keys() else {}
            adapter_metrics, adapter_errors = self.registry.collect(internal, now)
            file_samples = adapter_metrics.pop("_historySamples", [])
            if full_id and isinstance(file_samples, list):
                for file_sample in file_samples[:MAX_METRICS_FILE_MAX_SAMPLES]:
                    if isinstance(file_sample, Mapping):
                        self.history.append(full_id, file_sample, observed_at=now)
            metrics = dict(parsed_hint)
            metrics.update({key: value for key, value in adapter_metrics.items() if value not in (None, {}, [])})
            metrics.setdefault("timestamp", _timestamp(hint_at))
            if public["status"] not in {"running", "unknown"}:
                metrics["status"] = public["status"]
            else:
                metrics.setdefault("status", public["status"])
            metrics.setdefault("phase", "unknown")
            sample = {key: metrics[key] for key in (
                "timestamp", "step", "totalSteps", "epoch", "totalEpochs", "phase", "throughput",
                "throughputUnit", "etaSeconds", "phaseCompleted", "phaseTotal", "status", "loss", "quality",
            ) if key in metrics}
            if full_id:
                self.history.append(full_id, sample, observed_at=now)
            trajectory = self.history.replay(full_id or "unknown", until=now) if full_id else []
            eta = self.estimator.estimate(metrics, trajectory, now=now)
            run_evidence = self.estimator.throughput_evidence(
                full_id or "unknown", trajectory, now=now,
                external_gpu=any(item.get("occupancy") == "external" for item in metrics.get("gpu", [])),
            )
            for evidence_item in run_evidence.get("evidence", []):
                if selected and isinstance(evidence_item, Mapping):
                    # The public short run identifier is the join key used by
                    # inbox/UI consumers; do not make them infer ownership
                    # from a global evidence list.
                    evidence.append({**dict(evidence_item), "runId": public["runId"]})
            eta_by_run[public["runId"]] = eta
            start = _parse_timestamp(row["started_at"]) if "started_at" in row.keys() else None
            finish = _parse_timestamp(row["finished_at"]) if "finished_at" in row.keys() else None
            if public["status"] == "completed" and start and finish and finish > start:
                completed_durations.append((finish - start).total_seconds())
            if not selected:
                continue
            progress = {key: metrics[key] for key in (
                "step", "totalSteps", "epoch", "totalEpochs", "phase", "phaseCompleted", "phaseTotal",
            ) if key in metrics}
            metric_view = {key: metrics[key] for key in (
                "throughput", "throughputUnit", "loss", "quality", "gpu", "source",
            ) if key in metrics and metrics[key] not in ({}, [])}
            public["progress"] = progress
            public["metrics"] = metric_view
            public["eta"] = eta
            public["history"] = (
                self.history.report(full_id, now=now, window_seconds=history_seconds)
                if full_id else self.history.report(now=now, window_seconds=history_seconds)
            )
            if adapter_errors:
                public["errors"] = adapter_errors
            public_runs.append(public)

        queue_items: list[dict[str, Any]] = []
        active_eta: list[float] = []
        for run_id in active_run_ids:
            eta = eta_by_run.get(run_id)
            if isinstance(eta, Mapping) and isinstance(eta.get("experiment"), Mapping):
                seconds = _finite_number(eta["experiment"].get("etaSeconds"), minimum=0)
                if seconds is not None:
                    active_eta.append(seconds)

        # Collect host occupancy before deriving queue ETA.  An external GPU
        # owner is a real predecessor even when no LabOps run has an ETA.
        host = self.host.collect(managed_pids=active_pids, now=now)
        external_gpu = any(
            isinstance(gpu, Mapping) and gpu.get("occupancy") == "external"
            for gpu in host.get("gpu", [])
        ) if isinstance(host, Mapping) else False
        active_unknown = len(active_run_ids) > len(active_eta)
        queue_eta: dict[str, Any] = {}
        preceding_blocked = False
        for position, row in enumerate(queue_rows):
            item = _public_queue_row(dict(row), position=position, now=now)
            queue_items.append(item)
            eta = _queue_eta(
                item, position=position, active_eta=active_eta,
                completed_durations=completed_durations,
                active_run_count=len(active_run_ids), external_gpu=external_gpu,
                preceding_blocked=preceding_blocked,
            )
            queue_eta[item["queueId"]] = eta
            # An unresolved item blocks every later item; do not use later
            # completed history to hide the prefix uncertainty.
            if eta.get("etaSeconds") is None or active_unknown:
                preceding_blocked = True

        if matches is not None and len(matches) == 1 and selected_history_id:
            history_report = self.history.report(
                selected_history_id, now=now, window_seconds=history_seconds
            )
        else:
            history_report = self.history.report(now=now, window_seconds=history_seconds)
            if matches is not None:
                filter_history_samples(history_report, selected=matches)
        return {
            "schemaVersion": MONITOR_API_VERSION,
            "generatedAt": _timestamp(now),
            "source": {
                "name": "labops_mobile_monitor",
                "version": MONITOR_API_VERSION,
                "host": host.get("source", "unknown"),
                "readOnly": True,
            },
            "observation": {
                "readOnly": True,
                "canStart": False,
                "canStop": False,
                "canQueue": False,
            },
            "host": host,
            "runs": public_runs,
            "queue": {"count": len(queue_items), "items": queue_items},
            "eta": {"runs": {key: value for key, value in eta_by_run.items() if matches is None or key in matches},
                    "queueStart": queue_eta},
            "history": history_report,
            "evidence": evidence[:128],
        }

    # Alias used by callers that prefer a noun over the observation verb.
    snapshot = observe


@dataclass(frozen=True)
class MonitorHTTPResult:
    status: int
    payload: dict[str, Any]
    headers: dict[str, str]


def monitor_http_contract() -> dict[str, Any]:
    """Return the stable route contract for mounting after bearer auth."""

    return {
        "apiVersion": MONITOR_API_VERSION,
        "method": "GET",
        "path": MONITOR_PATH,
        "auth": "mobile_bearer_required",
        "readOnly": True,
        "handler": "labops.mobile_monitor.handle_http_request",
        "query": {
            "runId": "optional opaque run id or prefix",
            "historySeconds": f"optional integer 1..{MAX_HISTORY_SECONDS}",
        },
        "response": {
            "runs[].history.samples[]": "allowlisted timestamp/progress/throughput/loss/quality sample",
            "history.samples[]": "bounded aggregate allowlisted sample series with public runId",
            "history.maxSamples": "server-side sample cap",
        },
        "errors": ["method_not_allowed", "not_found", "invalid_run_id", "invalid_history_window",
                   "business_db_unavailable", "host_metrics_unavailable"],
    }


HTTP_CONTRACT = monitor_http_contract()


def _http_error(status: int, code: str) -> MonitorHTTPResult:
    return MonitorHTTPResult(status, {"error": code}, {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Content-Type": "application/json; charset=utf-8",
    })


def handle_http_request(monitor: MobileMonitor, *, method: str, path: str,
                        query: Mapping[str, Any] | str | None = None) -> MonitorHTTPResult:
    """Small adapter contract for ``mobile.py``'s authenticated handler.

    Authentication is intentionally not repeated here: the caller must
    validate the mobile bearer token first.  This function only accepts GET,
    never mutates state, and never returns exception details.
    """

    if method.upper() != "GET":
        return _http_error(405, "method_not_allowed")
    split = urlsplit(path)
    if split.path != MONITOR_PATH:
        return _http_error(404, "not_found")
    if query is None:
        values: Mapping[str, Any] = parse_qs(split.query)
    elif isinstance(query, str):
        values = parse_qs(query)
    else:
        values = query
    allowed = {"runId", "historySeconds"}
    if any(key not in allowed for key in values):
        return _http_error(400, "invalid_query")
    run_id = values.get("runId")
    if isinstance(run_id, (list, tuple)):
        run_id = run_id[0] if len(run_id) == 1 else None
    seconds = values.get("historySeconds")
    if isinstance(seconds, (list, tuple)):
        seconds = seconds[0] if len(seconds) == 1 else None
    history_seconds: int | None = None
    if seconds is not None:
        try:
            history_seconds = int(seconds)
        except (TypeError, ValueError):
            return _http_error(400, "invalid_history_window")
    try:
        payload = monitor.observe(run_id=run_id if isinstance(run_id, str) else None,
                                  history_seconds=history_seconds)
    except MonitorError as exc:
        code = exc.code if exc.code in {"invalid_run_id", "invalid_history_window", "business_db_unavailable"} else "monitor_unavailable"
        return _http_error(503 if code == "monitor_unavailable" else 400, code)
    except Exception:
        return _http_error(503, "monitor_unavailable")
    return MonitorHTTPResult(200, payload, {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Content-Type": "application/json; charset=utf-8",
    })


def collect_monitor_snapshot(business_db: str | Path | sqlite3.Connection, **kwargs: Any) -> dict[str, Any]:
    """Convenience entry point for a one-shot read-only snapshot."""

    return MobileMonitor(business_db, **kwargs).observe()


__all__ = [
    "MONITOR_API_VERSION", "MONITOR_PATH", "MONITOR_HISTORY_PATH", "HTTP_CONTRACT",
    "MonitorError", "MetricAdapter", "MetricRegistry", "RunFileMetricsAdapter", "register_metric_adapter",
    "unregister_metric_adapter", "normalise_metrics", "BoundedHistory", "HistoryConfig",
    "ETAEstimator", "compare_short_control", "HostMetricsCollector", "MobileMonitor",
    "MonitorHTTPResult", "monitor_http_contract", "handle_http_request",
    "open_monitor_db", "collect_monitor_snapshot",
]
