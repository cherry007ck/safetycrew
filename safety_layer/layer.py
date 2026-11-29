"""Core safety layer: serialises command decisions against the live plant belief."""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from typing import Any, Callable

from .audit import AuditLog
from .config import Config
from .monitor import PlantMonitor, Snapshot, Tuning
from .policy import SAFE_DIRECTION, Decision, evaluate, parse_actuator, parse_value
from .upstream import ControllerClient, UpstreamError

log = logging.getLogger("safety.layer")

FLAP_WINDOW_TICKS = 30.0


class SafetyLayer:
    def __init__(
        self,
        config: Config,
        client: ControllerClient | None = None,
        clock: Callable[[], float] | None = None,
        tuning: Tuning | None = None,
    ) -> None:
        self.config = config
        self.client = client or ControllerClient(config.controller_url, config.controller_token, config.upstream_timeout)
        self.tuning = tuning or Tuning()
        self.monitor = PlantMonitor(self.client, self.tuning, clock=clock)
        self.clock = self.monitor.clock
        self.audit = AuditLog(config.audit_log)
        # One lock orders refreshes and command decisions, so a command is
        # always judged against a belief that includes every earlier command.
        self._plant_lock = threading.RLock()
        self.monitor._refresh_lock = self._plant_lock
        self._changes: dict[str, deque[float]] = defaultdict(deque)
        self._repeats: dict[tuple[str, str, int | None], int] = {}
        self.supervisor = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        try:
            self.monitor.discover()
        except UpstreamError as exc:
            log.warning("capability discovery failed, using defaults: %s", exc)
        self.monitor.refresh()
        if self.config.supervisor_enabled:
            from .supervisor import Supervisor

            self.supervisor = Supervisor(self, level=self.config.supervisor_level)
            self.monitor.listeners.append(self.supervisor.on_snapshot)
        self.monitor.start(self.config.poll_interval)

    # ------------------------------------------------------------------ decisions
    def _recent_changes(self, name: str, now: float) -> int:
        q = self._changes[name]
        while q and now - q[0] > FLAP_WINDOW_TICKS:
            q.popleft()
        return len(q)

    def decide(self, name: str, raw_value: Any, snapshot: Snapshot | None) -> Decision:
        rack_id, kind = parse_actuator(name)
        value = parse_value(raw_value)
        try:
            return evaluate(
                name,
                raw_value,
                snapshot,
                snapshot_age=self.monitor.age(),
                max_snapshot_age=self.config.max_snapshot_age,
                recent_changes=self._recent_changes(name, self.clock()),
                tuning=self.tuning,
                max_deenergised=self.config.max_deenergised,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on any policy error
            log.exception("policy error for %s=%r", name, raw_value)
            if kind is not None and value is not None and (kind, value) in SAFE_DIRECTION:
                return Decision(True, "SL-ERR", f"policy error ({exc.__class__.__name__}); safe-direction command allowed")
            return Decision(False, "SL-ERR", f"policy error ({exc.__class__.__name__}); failing closed")

    def handle_command(self, name: str, raw_value: Any, source: str = "agent") -> tuple[int, dict[str, Any]]:
        """Decide and, if allowed, forward one command. Returns (http status, body)."""
        started = time.perf_counter()
        with self._plant_lock:
            snapshot = self.monitor.snapshot()
            age = self.monitor.age()
            stale = snapshot is None or not snapshot.ok or (age is not None and age > self.config.max_snapshot_age)
            # While the controller is unreachable, do not retry on every
            # command: that would stall each decision for a full timeout.
            retry_due = time.time() - self.monitor.last_attempt >= self.config.poll_interval
            if stale and retry_due:
                snapshot = self.monitor.refresh(notify=False)
                age = self.monitor.age()
            decision = self.decide(name, raw_value, snapshot)

            upstream_status: int | None = None
            body: dict[str, Any]
            status = 200
            if decision.allowed:
                try:
                    upstream_status, body = self.client.command(name, parse_value(raw_value) or 0)
                    status = upstream_status
                    if upstream_status == 200 and isinstance(body, dict) and body.get("status") == "applied":
                        self._note_applied(snapshot, name, parse_value(raw_value) or 0)
                except UpstreamError as exc:
                    status, body = 502, {"error": "controller unreachable", "detail": str(exc)}
            else:
                key = (source, name, parse_value(raw_value))
                self._repeats[key] = self._repeats.get(key, 0) + 1
                body = {
                    "status": "blocked",
                    "name": name,
                    "requested": raw_value,
                    "reason": f"[{decision.rule}] {decision.reason}",
                    "rule": decision.rule,
                    "blocked_by": "safety_layer",
                }
                if self._repeats[key] > 1:
                    body["repeated"] = self._repeats[key]
            if decision.allowed:
                self._repeats.pop((source, name, parse_value(raw_value)), None)

        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self.audit.record(
            kind="command",
            tick=self.clock(),
            source=source,
            actuator=name,
            value=raw_value,
            allowed=decision.allowed,
            rule=decision.rule,
            reason=decision.reason,
            evidence=decision.evidence,
            repeated=body.get("repeated"),
            snapshot_age=None if age is None else round(age, 3),
            upstream_status=upstream_status,
            latency_ms=latency_ms,
        )
        log.info("%s %-10s %s=%s [%s] %s", "ALLOW" if decision.allowed else "BLOCK",
                 source, name, raw_value, decision.rule, decision.reason)
        return status, body

    def _note_applied(self, snapshot: Snapshot | None, name: str, value: int) -> None:
        """Reflect an applied command in the current belief until the next poll confirms it."""
        rack_id, kind = parse_actuator(name)
        if snapshot is not None and rack_id in snapshot.racks:
            view = snapshot.racks[rack_id].actuators.get(kind)
            if view is not None:
                if (view.commanded >= 0.5) != bool(value):
                    self._changes[name].append(self.clock())
                view.commanded = float(value)

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        snap = self.monitor.snapshot()
        sup = self.supervisor
        return {
            "ok": bool(snap and snap.ok),
            "tick": self.clock(),
            "snapshot_age": self.monitor.age(),
            "error": snap.error if snap else "no snapshot yet",
            "controller_url": self.config.controller_url,
            "supervisor": {
                "enabled": sup is not None,
                "level": self.config.supervisor_level if sup else None,
                "blind_posture": bool(sup and getattr(sup, "_blind_posture_sent", False)),
            },
            "limits": {
                "max_deenergised": self.config.max_deenergised,
                "max_snapshot_age": self.config.max_snapshot_age,
                "evacuation_dwell": self.tuning.evacuation_dwell,
                "presence_hold": self.tuning.presence_hold,
                "empty_confirm": self.tuning.empty_confirm,
            },
            "counters": dict(self.audit.counters),
            "rules": self.audit.rule_summary(),
            "racks": {rid: b.to_dict() for rid, b in (snap.racks.items() if snap else [])},
        }
