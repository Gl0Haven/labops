"""Bounded progress reads for a verified private run shown to its phone."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .mobile_monitor import ETAEstimator, _finite_number, _metrics_contains_reparse, _parse_timestamp, normalise_metrics
from .mobile_run_eta import Forecast


_MAX_BYTES = 64 * 1024
_PUBLIC_FIELDS = ("phase", "step", "totalSteps", "epoch", "totalEpochs", "phaseCompleted",
                  "phaseTotal", "etaSeconds", "progressScope", "throughput", "throughputUnit")
_HISTORY_LIMIT = 24
_TOTALS = {"phaseCompleted": "phaseTotal", "step": "totalSteps", "epoch": "totalEpochs"}


def _structured_sample(raw: dict, observed: datetime) -> dict:
    sample = normalise_metrics(raw, source="run_progress", default_timestamp=observed, private_trial_scope=True)
    counters = [key for key in _TOTALS if key in sample]
    total = _finite_number(raw.get("total"), minimum=0)
    if total is not None and len(counters) == 1:
        sample.setdefault(_TOTALS[counters[0]], total)
    return {key: sample[key] for key in ("timestamp", *_PUBLIC_FIELDS) if key in sample}


def _structured_observation(history: list[dict], previous: list[dict], now: datetime) -> tuple[dict, datetime] | None:
    if not history:
        return None
    # On-disk samples supersede a cached sample at the same timestamp. If
    # the producer rewinds its timestamps, begin again with its new history.
    latest = max(row["timestamp"] for row in history)
    rows = {row["timestamp"]: row for row in previous} if previous and previous[-1]["timestamp"] <= latest else {}
    rows.update({row["timestamp"]: row for row in history})
    ordered = [rows[key] for key in sorted(rows)[-_HISTORY_LIMIT:]]
    current = ordered[-1]
    observed = datetime.fromisoformat(current["timestamp"].replace("Z", "+00:00"))
    estimator = ETAEstimator()
    counter, completed, total = estimator._phase_target(current)
    if total is None:
        counter = next((key for key in _TOTALS if key in current), "step")
        next_count = current.get(counter)
        for older in reversed(ordered[:-1]):
            value = older.get(counter)
            if (value is None or next_count is None or value > next_count or older.get("phase") != current.get("phase")
                    or older.get("progressScope") != current.get("progressScope")):
                break
            if _TOTALS[counter] in older:
                current = {**current, _TOTALS[counter]: older[_TOTALS[counter]]}
                counter, completed, total = estimator._phase_target(current)
                break
            next_count = value
    sample = {key: current[key] for key in _PUBLIC_FIELDS if key in current}
    if not sample:
        return None
    if completed is None or total is None:
        return sample, observed
    contiguous = []
    next_count = completed
    for row in reversed(ordered):
        value = row.get(counter)
        row_counter, _, row_total = estimator._phase_target(row)
        if (row.get("phase") != current.get("phase") or row.get("progressScope") != current.get("progressScope")
                or (row_total is not None and (row_counter != counter or row_total != total))
                or (value is not None and value > next_count)):
            break
        if value is not None:
            contiguous.append({key: row[key] for key in ("timestamp", *_PUBLIC_FIELDS) if key in row})
            next_count = value
    contiguous.reverse()
    sample["_history"] = contiguous
    if "etaSeconds" in current or (current.get("throughputUnit") == "steps/s" and current.get("throughput")):
        return sample, observed
    scope = current.get("progressScope", "stage")
    if counter == "phaseCompleted" and scope == "experiment":
        scope = "stage"
    result = estimator.estimate(current, contiguous, now=now)["stage"]
    seconds = result.get("etaSeconds")
    if (len({row[counter] for row in contiguous}) >= 3 and result["status"] == "estimated"
            and seconds is not None and 0 < seconds <= 365 * 86400):
        forecast = Forecast(basis="progress_history", anchor=observed.timestamp(), seconds=seconds,
                            samples=result["sampleCount"], confidence=result["confidence"])
    else:
        forecast = Forecast(result.get("reason") or "insufficient_progress")
    sample["_forecasts"] = {scope: forecast}
    if scope == "trial":
        sample["_forecasts"]["stage"] = Forecast("stage_plan_missing")
    if scope != "experiment":
        sample["_forecasts"]["experiment"] = Forecast("experiment_plan_missing")
    return sample, observed


def observed_progress(repo_root: str, run_dir: str, script_path: str,
                      started: datetime, now: datetime, previous: list[dict] | None = None) -> tuple[dict, datetime] | None:
    """Read bounded structured progress evidence inside the registered repo."""
    directory = Path(run_dir)
    allowed = Path(repo_root) / "runs"
    if not directory.is_absolute() or not allowed.is_absolute() or _metrics_contains_reparse(directory):
        return None
    try:
        relative = directory.resolve(strict=True).relative_to(allowed.resolve(strict=True))
        if not relative.parts:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    names = ["metrics.jsonl", "progress.json"]
    structured = []
    for name in names:
        path = directory / name
        if _metrics_contains_reparse(path) or not path.is_file():
            continue
        try:
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                observed = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                if not started <= observed <= now:
                    continue
                offset = max(0, stat.st_size - _MAX_BYTES)
                if offset and name == "progress.json":
                    continue
                stream.seek(offset)
                data = stream.read(_MAX_BYTES)
            if name == "metrics.jsonl":
                if offset:
                    data = data.partition(b"\n")[2]
                for line in data.splitlines(keepends=True)[-_HISTORY_LIMIT:]:
                    if not line.endswith((b"\n", b"\r")) or not line.strip():
                        continue
                    raw = json.loads(line)
                    if not isinstance(raw, dict):
                        continue
                    at = _parse_timestamp(raw.get("timestamp") or raw.get("updatedAt") or raw.get("updated_at"))
                    if at is not None and started <= at <= now:
                        row = _structured_sample(raw, at)
                        if any(k in row for k in _TOTALS):
                            structured.append(row)
                continue
            if name == "progress.json":
                raw = json.loads(data)
                if not isinstance(raw, dict):
                    continue
                sample = _structured_sample(raw, observed)
                observed = datetime.fromisoformat(sample["timestamp"].replace("Z", "+00:00"))
                if started <= observed <= now and any(k in sample for k in _PUBLIC_FIELDS):
                    structured.append(sample)
        except (OSError, ValueError, UnicodeError, RecursionError, OverflowError):
            continue
    return _structured_observation(structured, previous or [], now)
