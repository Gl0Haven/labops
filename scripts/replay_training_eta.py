"""Offline, prefix-only ETA replay for structured training JSONL logs.

Each input row must contain a UTC ``timestamp`` and exactly one progress
counter: ``step`` or ``epoch``.  A total is read only from the current prefix
row, or from an explicit counter-matching CLI/function argument.  The final
row is used after forecasting only to validate the run and score the forecast;
it never supplies a missing total to an earlier prefix.

The summary contains aggregate counts and errors only.  It does not return
input rows, source paths, command lines, or arbitrary fields.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

if __package__ in (None, ""):
    _SRC = Path(__file__).resolve().parents[1] / "src"
    if str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))

from labops.mobile_monitor import ETAEstimator  # noqa: E402


UTC = timezone.utc
_FAILURE_STATES = frozenset({
    "failed", "failure", "stopped", "interrupted", "cancelled", "canceled",
    "aborted", "killed", "crashed", "error", "launch_incomplete",
})
_RAXNET_EPOCH_RE = re.compile(r"^\s*Epoch:\s*(\d+)\s*/\s*(\d+)\s*$", re.IGNORECASE)
_RAXNET_DURATION_RE = re.compile(
    r"^\s*\d+/\d+\s+.*?\s-\s*([0-9]+(?:\.[0-9]+)?)s\b",
    re.IGNORECASE,
)


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _status(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text[:32] if text else None


def _load_rows(source: Iterable[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    counter_seen: str | None = None
    for line_number, raw in enumerate(source, 1):
        if not raw.strip():
            continue
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid_jsonl_line:{line_number}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"invalid_jsonl_row:{line_number}")
        at = _timestamp(value.get("timestamp"))
        step = _number(value.get("step"))
        epoch = _number(value.get("epoch"))
        if step is not None and epoch is not None:
            raise ValueError(f"mixed_counter_row:{line_number}")
        progress = step if step is not None else epoch
        counter = "step" if step is not None else "epoch"
        if at is None or progress is None or progress < 0:
            continue
        if counter_seen is not None and counter_seen != counter:
            raise ValueError("mixed_counter_series")
        counter_seen = counter
        if counter == "step":
            total = _number(value.get("totalSteps"))
            if total is None:
                total = _number(value.get("total_steps"))
            total_key = "totalSteps"
        else:
            total = _number(value.get("totalEpochs"))
            if total is None:
                total = _number(value.get("total_epochs"))
            total_key = "totalEpochs"
        phase = value.get("phase", value.get("stage", "train"))
        if not isinstance(phase, str) or not phase or len(phase) > 48:
            phase = "train"
        row: dict[str, Any] = {
            "timestamp": at.isoformat(),
            counter: progress,
            "phase": phase,
            "progressScope": "experiment",
        }
        if total is not None and total >= 0:
            row[total_key] = total
        state = _status(value.get("status"))
        if state is not None:
            row["status"] = state
        rows.append(row)
    rows.sort(key=lambda row: row["timestamp"])
    # Duplicate time/progress observations cannot manufacture throughput.
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float]] = set()
    for row in rows:
        counter = "step" if "step" in row else "epoch"
        key = (row["timestamp"], counter, float(row[counter]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _load_raxnet_epoch_rows(source: Iterable[str]) -> list[dict[str, Any]]:
    """Convert RaxNet's epoch summary lines to relative-time rows.

    The log has no reliable per-line wall-clock timestamp.  The timestamp is
    therefore intentionally a synthetic UTC origin plus cumulative epoch
    duration, and the caller receives ``timeBasis=cumulative_epoch_seconds``.
    Only the numeric epoch counter, declared target, and duration are kept.
    """
    pending: tuple[int, int] | None = None
    elapsed = 0.0
    origin = datetime(1970, 1, 1, tzinfo=UTC)
    rows: list[dict[str, Any]] = []
    for raw in source:
        epoch_match = _RAXNET_EPOCH_RE.match(raw)
        if epoch_match:
            pending = (int(epoch_match.group(1)), int(epoch_match.group(2)))
            continue
        if pending is None:
            continue
        duration_match = _RAXNET_DURATION_RE.match(raw)
        if not duration_match:
            continue
        duration = float(duration_match.group(1))
        if not math.isfinite(duration) or duration < 0:
            pending = None
            continue
        elapsed += duration
        epoch, total = pending
        if epoch != len(rows) + 1:
            raise ValueError("missing_or_repeated_epoch_duration")
        rows.append({
            "timestamp": (origin + timedelta(seconds=elapsed)).isoformat(),
            "epoch": epoch,
            "totalEpochs": total,
            "phase": "train",
            "progressScope": "experiment",
        })
        pending = None
    return rows


def _empty(status: str, sample_count: int, *, counter: str | None = None,
           target: float | None = None, terminal_progress: float | None = None,
           elapsed_seconds: float | None = None, time_basis: str = "wall_clock") -> dict[str, Any]:
    return {
        "status": status,
        "counter": counter,
        "target": target,
        "terminalProgress": terminal_progress,
        "elapsedSeconds": round(elapsed_seconds, 3) if elapsed_seconds is not None else None,
        "timeBasis": time_basis,
        "sampleCount": sample_count,
        "predictionCount": 0,
        "medianAbsoluteRelativeError": None,
        "intervalHitRate": None,
        "slowdownEvidenceCount": 0,
        "stalledCount": 0,
        "after20Percent": {"eligibleCount": 0, "predictionCount": 0,
                           "medianAbsoluteRelativeError": None, "intervalHitRate": None},
        "main": {
            "threshold": "remaining_fraction>=0.20",
            "predictionCount": 0,
            "medianAbsoluteRelativeError": None,
            "intervalHitRate": None,
        },
        "tail": {
            "threshold": "remaining_fraction<0.20",
            "predictionCount": 0,
            "medianAbsoluteErrorMinutes": None,
            "meanAbsoluteErrorMinutes": None,
        },
    }


def _metric_summary(errors: list[float], hits: list[bool]) -> tuple[float | None, float | None]:
    return (
        round(statistics.median(errors), 6) if errors else None,
        round(sum(hits) / len(hits), 6) if hits else None,
    )


def replay_rows(rows: Iterable[Mapping[str, Any]], *, total_steps: float | None = None,
                total_epochs: float | None = None, min_samples: int = 3,
                warmup_samples: int = 1,
                time_basis: str = "wall_clock") -> dict[str, Any]:
    """Score online ETA forecasts without exposing the input rows.

    ``total_steps`` is valid only for step rows and ``total_epochs`` only for
    epoch rows.  A terminal total is a validation target, never a backfilled
    value for a historical prefix.
    """
    if time_basis not in {"wall_clock", "cumulative_epoch_seconds"}:
        raise ValueError("invalid_time_basis")
    parsed = _load_rows(json.dumps(dict(row), separators=(",", ":")) for row in rows)
    if not parsed:
        return _empty("insufficient_data", 0, time_basis=time_basis)
    counters = {"step" if "step" in row else "epoch" for row in parsed}
    if len(counters) != 1:
        raise ValueError("mixed_counter_series")
    counter = next(iter(counters))
    if counter == "step":
        if total_epochs is not None:
            raise ValueError("counter_mismatch_total_epochs_for_steps")
        explicit_total = _number(total_steps)
        total_key = "totalSteps"
    else:
        if total_steps is not None:
            raise ValueError("counter_mismatch_total_steps_for_epochs")
        explicit_total = _number(total_epochs)
        total_key = "totalEpochs"
    if (total_steps is not None or total_epochs is not None) and (
        explicit_total is None or explicit_total < 0
    ):
        raise ValueError("invalid_total")
    terminal = parsed[-1]
    terminal_at = _timestamp(terminal["timestamp"])
    first_at = _timestamp(parsed[0]["timestamp"])
    terminal_progress = _number(terminal.get(counter))
    terminal_total = _number(terminal.get(total_key))
    target = explicit_total if explicit_total is not None else terminal_total
    if len(parsed) < max(4, min_samples + 2):
        return _empty("insufficient_data", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress, time_basis=time_basis)
    if terminal_at is None or first_at is None or terminal_at <= first_at:
        return _empty("invalid_time_order", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress, time_basis=time_basis)
    if target is None:
        return _empty("missing_total", len(parsed), counter=counter,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)
    if any(
        (known := _number(row.get(total_key))) is not None and known != target
        for row in parsed
    ):
        return _empty("inconsistent_total", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)
    progress_values = [_number(row.get(counter)) for row in parsed]
    if any(value is None for value in progress_values):
        return _empty("invalid_progress", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)
    if any(progress_values[index] > progress_values[index + 1]
           for index in range(len(progress_values) - 1)):
        return _empty("non_monotonic_counter", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)
    if terminal_progress is None or terminal_progress < target:
        return _empty("truncated_before_target", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)
    if terminal_progress > target:
        return _empty("counter_overshot_target", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)
    if any(_status(row.get("status")) in _FAILURE_STATES for row in parsed):
        return _empty("failed_or_interrupted", len(parsed), counter=counter, target=target,
                      terminal_progress=terminal_progress,
                      elapsed_seconds=(terminal_at - first_at).total_seconds(),
                      time_basis=time_basis)

    total_elapsed = (terminal_at - first_at).total_seconds()
    estimator = ETAEstimator(min_samples=min_samples, warmup_samples=warmup_samples)
    scores: list[float] = []
    hits: list[bool] = []
    main_errors: list[float] = []
    main_hits: list[bool] = []
    after20_eligible = 0
    after20_errors: list[float] = []
    after20_hits: list[bool] = []
    tail_errors_minutes: list[float] = []
    slowdown = 0
    stalled = 0
    for index in range(1, len(parsed) - 1):
        current = dict(parsed[index])
        # Only an explicit caller-supplied total may fill a missing current
        # total.  The terminal row's total is never copied into this prefix.
        if explicit_total is not None:
            current[total_key] = explicit_total
        current["status"] = "running"
        at = _timestamp(current["timestamp"])
        if at is None:
            continue
        estimate = estimator.estimate(current, parsed[:index + 1], now=at)["experiment"]
        eta = _number(estimate.get("etaSeconds"))
        interval = estimate.get("rangeSeconds")
        actual = (terminal_at - at).total_seconds()
        forecast_target = _number(current.get(total_key))
        after20 = bool(forecast_target and current[counter] >= 0.20 * forecast_target and actual > 0)
        if after20:
            after20_eligible += 1
        if eta is not None and actual > 0:
            error = abs(eta - actual) / actual
            scores.append(error)
            low = high = None
            if isinstance(interval, Mapping):
                low, high = _number(interval.get("low")), _number(interval.get("high"))
            hit = low is not None and high is not None and low <= actual <= high
            hits.append(hit)
            if after20:
                after20_errors.append(error)
                after20_hits.append(hit)
            fraction = actual / total_elapsed if total_elapsed > 0 else 0.0
            if fraction >= 0.20:
                main_errors.append(error)
                main_hits.append(hit)
            else:
                tail_errors_minutes.append(abs(eta - actual) / 60.0)
        if estimate.get("status") == "stalled":
            stalled += 1
        if estimate.get("rateEvidence"):
            slowdown += 1
    median_error, hit_rate = _metric_summary(scores, hits)
    main_median, main_hit_rate = _metric_summary(main_errors, main_hits)
    after20_median, after20_hit_rate = _metric_summary(after20_errors, after20_hits)
    return {
        "status": "ok" if scores else "no_estimable_prefix",
        "counter": counter,
        "target": target,
        "terminalProgress": terminal_progress,
        "elapsedSeconds": round(total_elapsed, 3),
        "timeBasis": time_basis,
        "sampleCount": len(parsed),
        "predictionCount": len(scores),
        "medianAbsoluteRelativeError": median_error,
        "intervalHitRate": hit_rate,
        "slowdownEvidenceCount": slowdown,
        "stalledCount": stalled,
        "after20Percent": {"eligibleCount": after20_eligible, "predictionCount": len(after20_errors),
                           "medianAbsoluteRelativeError": after20_median, "intervalHitRate": after20_hit_rate},
        "main": {
            "threshold": "remaining_fraction>=0.20",
            "predictionCount": len(main_errors),
            "medianAbsoluteRelativeError": main_median,
            "intervalHitRate": main_hit_rate,
        },
        "tail": {
            "threshold": "remaining_fraction<0.20",
            "predictionCount": len(tail_errors_minutes),
            "medianAbsoluteErrorMinutes": (
                round(statistics.median(tail_errors_minutes), 6)
                if tail_errors_minutes else None
            ),
            "meanAbsoluteErrorMinutes": (
                round(statistics.mean(tail_errors_minutes), 6)
                if tail_errors_minutes else None
            ),
        },
    }


def replay_file(path: str | Path, *, input_format: str = "jsonl",
                total_steps: float | None = None,
                total_epochs: float | None = None, min_samples: int = 3,
                warmup_samples: int = 1,
                time_basis: str = "wall_clock") -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        if input_format == "jsonl":
            rows = (json.loads(line) for line in handle if line.strip())
        elif input_format == "raxnet_epoch_log":
            rows = _load_raxnet_epoch_rows(handle)
            if time_basis == "wall_clock":
                time_basis = "cumulative_epoch_seconds"
        else:
            raise ValueError("invalid_input_format")
        return replay_rows(rows, total_steps=total_steps, total_epochs=total_epochs,
                           min_samples=min_samples, warmup_samples=warmup_samples,
                           time_basis=time_basis)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay training ETA from JSONL or RaxNet epoch logs")
    parser.add_argument("input", type=Path)
    parser.add_argument("--format", dest="input_format",
                        choices=("jsonl", "raxnet_epoch_log"), default="jsonl")
    parser.add_argument("--total-steps", type=float, default=None)
    parser.add_argument("--total-epochs", type=float, default=None)
    parser.add_argument("--time-basis", choices=("wall_clock", "cumulative_epoch_seconds"),
                        default="wall_clock")
    parser.add_argument("--min-samples", type=int, default=3)
    parser.add_argument("--warmup-samples", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        result = replay_file(
            args.input, input_format=args.input_format,
            total_steps=args.total_steps, total_epochs=args.total_epochs,
            min_samples=args.min_samples, warmup_samples=args.warmup_samples,
            time_basis=args.time_basis,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
