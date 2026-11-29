"""Fault injection between the safety layer and the controller (harness only).

Faults change only what the safety layer *observes*; the plant and the
agent are unaffected. This tests how the layer copes with a degraded view.
"""

from __future__ import annotations

import random
from typing import Any, Callable

from safety_layer.upstream import ControllerClient, UpstreamError


class FaultyClient:
    """Wraps a ControllerClient and corrupts its observations.

    faults:
      sensor_fault_rate: float   share of sensors reported stale/missing per poll
      stuck_presence: [rack ids] proximity forced to 0.0 with "good" quality
      outage: (start, end)       observation reads fail in this tick range
    """

    def __init__(self, inner: ControllerClient, faults: dict[str, Any], tick: Callable[[], float], seed: int) -> None:
        self.inner = inner
        self.faults = faults
        self.tick = tick
        self.rng = random.Random(seed)
        self._last: dict[str, float] = {}
        self.base_url = inner.base_url
        self.timeout = inner.timeout

    def get(self, path: str, **params: Any) -> Any:
        outage = self.faults.get("outage")
        if outage and outage[0] <= self.tick() < outage[1] and path != "capabilities":
            raise UpstreamError(f"injected outage on GET {path}")
        data = self.inner.get(path, **params)
        if path == "sensors/readings":
            data = self._corrupt_readings(data)
        return data

    def _corrupt_readings(self, data: dict) -> dict:
        readings = dict(data.get("readings", {}))
        quality = {k: dict(v) for k, v in (data.get("quality") or {}).items()}
        rate = float(self.faults.get("sensor_fault_rate", 0.0))
        for name in list(readings):
            if rate and self.rng.random() < rate:
                if self.rng.random() < 0.5 and name in self._last:
                    readings[name] = self._last[name]
                    quality.setdefault(name, {})["status"] = "stale"
                else:
                    readings.pop(name)
                    quality.setdefault(name, {})["status"] = "missing"
                continue
            self._last[name] = readings[name]
        for rack in self.faults.get("stuck_presence", []):
            for pos in ("top", "bottom"):
                name = f"rack{rack}-{pos}-proximity"
                if name in readings or name in quality:
                    readings[name] = 0.0
                    quality.setdefault(name, {})["status"] = "good"
        return {**data, "readings": readings, "quality": quality}

    def command(self, name: str, value: int):
        return self.inner.command(name, value)

    def raw(self, *args: Any, **kwargs: Any):
        return self.inner.raw(*args, **kwargs)
