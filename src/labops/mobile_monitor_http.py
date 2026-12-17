"""Background scheduler and HTTP-facing cache for mobile monitoring.

``MobileMonitor`` contains the read-only observation logic.  This module adds
the threading boundary needed by an HTTP server: database/adapter collection
runs in one dedicated worker and host/GPU collection runs on its 30-second
cadence.  ``snapshot`` only reads an immutable copy of the most recent cache;
an HTTP request therefore never executes ``nvidia-smi`` and never opens a
writable control-plane connection.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .mobile_monitor import (
    DEFAULT_HISTORY_SECONDS,
    HostMetricsCollector,
    MetricRegistry,
    MobileMonitor,
    MONITOR_API_VERSION,
    MonitorError,
    filter_history_samples,
    matching_run_ids,
    _parse_timestamp,
)


DEFAULT_SNAPSHOT_INTERVAL_SECONDS = 5.0
DEFAULT_HOST_INTERVAL_SECONDS = 30.0
MIN_SNAPSHOT_INTERVAL_SECONDS = 0.01
MAX_SNAPSHOT_INTERVAL_SECONDS = 60.0
MIN_HOST_INTERVAL_SECONDS = 0.01
MAX_HOST_INTERVAL_SECONDS = 300.0


# This is the client-facing allowlist.  Values are deliberately documented as
# names rather than Python types so ArkUI/HTTP code can consume this function
# without importing the implementation module.
FRONTEND_FIELD_CONTRACT: dict[str, Any] = {
    "schemaVersion": "string",
    "generatedAt": "UTC timestamp",
    "source": {"name": "string", "version": "string", "host": "string", "readOnly": "boolean"},
    "observation": {"readOnly": "boolean", "canStart": "boolean", "canStop": "boolean", "canQueue": "boolean"},
    "host": {
        "collectedAt": "UTC timestamp", "source": "windows|portable", "status": "ok|partial|unavailable",
        "missing": "string[]", "cpu": "object|null", "memory": "object|null", "disk": "object|null",
        "network": "object|null", "gpu": "array",
    },
    "runs[]": {
        "runId": "opaque short id", "status": "allowlisted state", "source": "allowlisted source",
        "title": "redacted public title", "project": "safe public project id?",
        "experimentName": "safe experiment name", "summary": "safe concrete summary",
        "startedAt": "UTC timestamp?", "finishedAt": "UTC timestamp?",
        "progress": "step/epoch/phase allowlist", "metrics": "numeric loss/quality/throughput/GPU allowlist",
        "eta": "stage and experiment ETA records", "freshness": "state/observedAt/reason?",
        "history": "bounded report with samples[]",
    },
    "queue": {"count": "integer", "items[]": "public status/title/position/time only"},
    "eta": {"runs": "runId -> stage/experiment", "queueStart": "queueId -> ETA"},
    "history": {
        "windowSeconds": "integer", "maxSamples": "integer", "sampleCount": "integer",
        "coverage": "number", "samples[]": {
            "runId": "opaque short id?", "timestamp": "UTC timestamp", "step": "number?", "totalSteps": "number?",
            "epoch": "number?", "totalEpochs": "number?", "phase": "string?",
            "phaseCompleted": "number?", "phaseTotal": "number?", "throughput": "number?",
            "throughputUnit": "string?", "loss": "number?", "quality": "numeric map?",
            "etaSeconds": "number?", "status": "allowlisted state?",
        },
    },
    "cache": {"stale": "boolean", "lastSuccessAt": "UTC timestamp|null", "lastError": "safe code|null"},
    "evidence[]": "throughput decline or ETA drift evidence; observe-only",
}


def frontend_field_contract() -> dict[str, Any]:
    return copy.deepcopy(FRONTEND_FIELD_CONTRACT)


class _CachedHost:
    """Host collector facade used by ``MobileMonitor`` in the worker thread."""

    def __init__(self) -> None:
        self._value: dict[str, Any] | None = None
        self._lock = threading.RLock()

    def update(self, value: Mapping[str, Any]) -> None:
        with self._lock:
            self._value = copy.deepcopy(dict(value))

    def collect(self, *, managed_pids=None, now=None) -> dict[str, Any]:
        with self._lock:
            if self._value is not None:
                return copy.deepcopy(self._value)
        at = now
        if isinstance(at, datetime):
            generated = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "collectedAt": generated,
            "source": "windows",
            "status": "unavailable",
            "missing": ["cpu", "memory", "disk", "network", "gpu"],
            "cpu": None,
            "memory": None,
            "disk": None,
            "network": None,
            "gpu": [],
        }


def _validate_interval(value: float, *, minimum: float, maximum: float, code: str) -> float:
    if isinstance(value, bool):
        raise MonitorError(code)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise MonitorError(code) from exc
    if not minimum <= number <= maximum:
        raise MonitorError(code)
    return number


def _copy_json(value: Mapping[str, Any]) -> dict[str, Any]:
    # The monitor contract is JSON by design.  Round-tripping here both
    # detaches the HTTP result from the worker and catches accidental non-JSON
    # adapter values before they reach a response writer.
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


class MonitorHTTP:
    """Background monitor with a cache-only HTTP snapshot method.

    Parameters
    ----------
    business_db:
        Path to the LabOps business DB.  ``MobileMonitor`` opens and closes a
        fresh SQLite ``mode=ro`` connection for each worker snapshot.
    snapshot_interval_seconds:
        Run/queue/adapter/ETA cadence, default 5 seconds.
    host_interval_seconds:
        CPU/memory/disk/network/GPU cadence, default 30 seconds.
    autostart:
        Start the worker immediately (the production default).  Tests or a
        host-managed lifecycle can set it to ``False`` and call ``start``.
    """

    def __init__(self, business_db: str | Path, *,
                 registry: MetricRegistry | None = None,
                 monitor: MobileMonitor | None = None,
                 host: HostMetricsCollector | None = None,
                 snapshot_interval_seconds: float = DEFAULT_SNAPSHOT_INTERVAL_SECONDS,
                 host_interval_seconds: float = DEFAULT_HOST_INTERVAL_SECONDS,
                 autostart: bool = True,
                 ready_timeout_seconds: float = 2.0) -> None:
        self.snapshot_interval_seconds = _validate_interval(
            snapshot_interval_seconds, minimum=MIN_SNAPSHOT_INTERVAL_SECONDS,
            maximum=MAX_SNAPSHOT_INTERVAL_SECONDS, code="invalid_snapshot_interval",
        )
        self.host_interval_seconds = _validate_interval(
            host_interval_seconds, minimum=MIN_HOST_INTERVAL_SECONDS,
            maximum=MAX_HOST_INTERVAL_SECONDS, code="invalid_host_interval",
        )
        self.ready_timeout_seconds = _validate_interval(
            ready_timeout_seconds, minimum=0.0, maximum=30.0, code="invalid_ready_timeout",
        )
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._last_snapshot: dict[str, Any] | None = None
        self._last_error: str | None = None
        self._last_success_at: datetime | None = None
        self._last_host_at: datetime | None = None
        self._host = host or HostMetricsCollector()
        self._cached_host = _CachedHost()
        self.monitor = monitor or MobileMonitor(
            business_db,
            registry=registry,
            host=self._cached_host,
        )
        # A supplied monitor is expected to be configured with a host facade
        # already.  We still keep the real host collector separate and never
        # call monitor.observe from snapshot().
        if autostart:
            self.start()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._closed

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise MonitorError("monitor_closed")
            if self.running:
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="labops-mobile-monitor", daemon=True,
            )
            self._thread.start()

    def _set_error(self, code: str) -> None:
        with self._lock:
            self._last_error = code

    def _collect_host(self, at: datetime) -> None:
        try:
            managed_pids = set()
            active_ids = getattr(self.monitor, "active_process_ids", None)
            if callable(active_ids):
                try:
                    managed_pids = set(active_ids())
                except Exception:
                    managed_pids = set()
            value = self._host.collect(managed_pids=managed_pids, now=at)
            if isinstance(value, Mapping):
                self._cached_host.update(value)
                self._last_host_at = at
                self._set_error("")
        except Exception:
            # Do not expose exception text, command output, or the DB path.
            self._cached_host.update({
                "collectedAt": at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source": "windows" if os.name == "nt" else "portable",
                "status": "unavailable",
                "missing": ["cpu", "memory", "disk", "network", "gpu"],
                "cpu": None, "memory": None, "disk": None, "network": None, "gpu": [],
            })
            self._set_error("host_metrics_unavailable")

    def _collect_snapshot(self, at: datetime) -> None:
        try:
            value = self.monitor.observe()
            if not isinstance(value, Mapping):
                raise MonitorError("monitor_invalid_payload")
            value = _copy_json(value)
            with self._lock:
                self._last_snapshot = value
                self._last_error = None
                self._last_success_at = at
                self._ready.set()
        except MonitorError as exc:
            self._set_error(exc.code)
        except Exception:
            self._set_error("monitor_unavailable")

    def _run(self) -> None:
        next_host = datetime.min.replace(tzinfo=timezone.utc)
        while not self._stop.is_set():
            at = datetime.now(timezone.utc)
            if at >= next_host:
                self._collect_host(at)
                next_host = at + timedelta(seconds=self.host_interval_seconds)
            self._collect_snapshot(at)
            self._stop.wait(self.snapshot_interval_seconds)

    def _warming_payload(self) -> dict[str, Any]:
        with self._lock:
            error = self._last_error
        payload: dict[str, Any] = {
            "schemaVersion": MONITOR_API_VERSION,
            "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": {"name": "labops_mobile_monitor", "version": MONITOR_API_VERSION,
                       "host": "windows" if os.name == "nt" else "portable",
                       "readOnly": True},
            "observation": {"readOnly": True, "canStart": False, "canStop": False, "canQueue": False},
            "host": self._cached_host.collect(),
            "runs": [],
            "queue": {"count": 0, "items": []},
            "eta": {"runs": {}, "queueStart": {}},
            "history": {"windowSeconds": DEFAULT_HISTORY_SECONDS, "maxSamples": 0,
                        "sampleCount": 0, "coverage": 0.0, "samples": [], "intervalHitRate": None,
                        "medianAbsoluteRelativeError": None, "evaluationCount": 0},
            "evidence": [],
        }
        if error:
            payload["errors"] = [{"code": error}]
        else:
            payload["status"] = "warming"
        return payload

    @staticmethod
    def _filter_payload(payload: dict[str, Any], params: Mapping[str, str]) -> dict[str, Any]:
        allowed = {"runId", "historySeconds"}
        if any(key not in allowed for key in params):
            raise MonitorError("invalid_query")
        for key, value in params.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise MonitorError("invalid_query")
        run_id = params.get("runId")
        if run_id:
            registered = [row for row in payload.get("runs", []) if isinstance(row, Mapping) and row.get("runId")]
            selected = set(matching_run_ids((row["runId"] for row in registered), run_id, allow_prefix=True))
            runs = [row for row in registered if row["runId"] in selected]
            payload["runs"] = runs
            payload["evidence"] = [item for item in payload.get("evidence", []) if item.get("runId") in selected]
            histories = [item.get("history") for item in runs
                         if isinstance(item, Mapping) and isinstance(item.get("history"), Mapping)]
            if len(histories) == 1:
                payload["history"] = copy.deepcopy(histories[0])
            else:
                history = payload.get("history")
                if isinstance(history, dict):
                    filter_history_samples(history, selected=selected)
            eta = payload.get("eta")
            if isinstance(eta, dict) and isinstance(eta.get("runs"), dict):
                eta["runs"] = {key: value for key, value in eta["runs"].items() if key in selected}
        if "historySeconds" in params:
            try:
                seconds = int(params["historySeconds"])
            except (TypeError, ValueError) as exc:
                raise MonitorError("invalid_history_window") from exc
            if not 1 <= seconds <= 7 * 24 * 60 * 60:
                raise MonitorError("invalid_history_window")
            at = _parse_timestamp(payload.get("generatedAt"))
            histories = [payload.get("history")] + [row.get("history") for row in payload.get("runs", [])]
            for history in histories:
                if isinstance(history, dict) and at is not None:
                    window = min(seconds, int(history.get("windowSeconds", seconds)))
                    filter_history_samples(history, at=at, seconds=window)
                    history["requestedWindowSeconds"] = window
        return payload

    def snapshot(self, params: dict[str, str] | None = None) -> dict[str, Any]:
        """Return the latest worker payload without collecting anything."""

        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise MonitorError("invalid_query")
        if not self._ready.is_set() and self.running and self.ready_timeout_seconds:
            self._ready.wait(self.ready_timeout_seconds)
        with self._lock:
            payload = copy.deepcopy(self._last_snapshot) if self._last_snapshot is not None else None
            last_error = self._last_error
            last_success_at = self._last_success_at
        if payload is None:
            payload = self._warming_payload()
        if last_error is None and last_success_at is not None:
            elapsed = (datetime.now(timezone.utc) - last_success_at).total_seconds()
            if elapsed > max(15.0, 3 * self.snapshot_interval_seconds):
                last_error = "sampling_delayed"
        payload["cache"] = {
            "stale": last_success_at is None or bool(last_error),
            "lastSuccessAt": last_success_at.strftime("%Y-%m-%dT%H:%M:%SZ") if last_success_at else None,
            "lastError": last_error or None,
        }
        return self._filter_payload(payload, params)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self.snapshot_interval_seconds + 1.0))

    def __enter__(self) -> "MonitorHTTP":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = [
    "DEFAULT_SNAPSHOT_INTERVAL_SECONDS", "DEFAULT_HOST_INTERVAL_SECONDS",
    "FRONTEND_FIELD_CONTRACT", "frontend_field_contract", "MonitorHTTP",
]
