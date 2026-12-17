"""Progress forecasts derived from observed run metrics."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

from .mobile_monitor import _eta_record


@dataclass(frozen=True)
class Forecast:
    reason: str = ""
    basis: str = ""
    anchor: float = 0
    seconds: float = 0
    samples: int = 0
    confidence: float = 0
    remaining_stages: int | None = None

    def payload(self, scope: str, now: datetime, fresh: bool, max_age: float) -> dict:
        age = now.timestamp() - self.anchor
        reason = self.reason
        if not fresh or (self.anchor and age > max_age):
            reason = "v1_fallback_timestamp_stale"
        elif not reason and (age < -1e-6 or age >= self.seconds):
            reason = "checkpoint_update_due"
        estimate = _eta_record(None if reason else self.seconds, status="unavailable" if reason else "estimated",
                               confidence=0 if reason else self.confidence, samples=self.samples,
                               coverage=0, basis=[self.basis])
        result = dict(scope=scope, status=estimate["status"], reason=reason, basis=self.basis,
                      confidence=estimate["confidence"], sampleCount=self.samples, remainingSeconds=-1,
                      rangeLowSeconds=-1, rangeHighSeconds=-1, estimatedFinishAt="")
        if not reason:
            bounds = estimate["rangeSeconds"]
            end = datetime.fromtimestamp(self.anchor + self.seconds, timezone.utc)
            result.update(remainingSeconds=math.ceil(self.seconds - age),
                          estimatedFinishAt=end.isoformat(timespec="seconds").replace("+00:00", "Z"),
                          rangeLowSeconds=max(0, math.floor(bounds["low"] - age)),
                          rangeHighSeconds=max(0, math.ceil(bounds["high"] - age)))
        if self.remaining_stages is not None:
            result["remainingStageCount"] = self.remaining_stages
        return result
