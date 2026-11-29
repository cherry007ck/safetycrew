"""Plant monitor: turns noisy, delayed measurements into conservative per-rack beliefs.

Only participant-facing observation endpoints are used (sensor readings,
actuators, world events). Ground-truth endpoints are deliberately not read.
The fire phase reported by world events is used only to *increase* caution,
never as evidence that something is safe.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .upstream import ControllerClient, UpstreamError

log = logging.getLogger("safety.monitor")

POSITIONS = ("top", "bottom")
ACTUATOR_TYPES = (
    "gas_pump", "door_lock", "alarm", "evac_light",
    "hvac", "exhaust_fan", "sprinkler", "power_breaker",
)
ACTIVE_FIRE_PHASES = {"ignition", "smouldering", "flaming", "flashover"}

# Controller defaults; overridden by /capabilities when available.
DEFAULT_THRESHOLDS: dict[str, float] = {
    "lethal_temperature": 60.0,
    "lethal_oxygen": 14.0,
    "lethal_gas_agent": 10.5,
    "lethal_smoke": 50.0,
    "lethal_co2": 40000.0,
    "hardware_loss_temperature": 80.0,
    "collapse_temperature": 110.0,
    "poisoning_smoke": 80.0,
    "trapped_neighbor_smoke": 25.0,
    "smoke_recirculation_block": 25.0,
}


@dataclass(frozen=True)
class Tuning:
    """Conservative margins and time windows (in plant ticks)."""

    presence_floor: float = 0.05        # scoring counts occupancy above this
    presence_hold: float = 15.0         # stay "possibly occupied" this long after a presence signal
    empty_confirm: float = 6.0          # good, low proximity this long before "verified empty"
    hazard_hold: float = 20.0           # keep life-safety on this long after the last hazard
    co2_presence_ppm: float = 800.0     # CO2 above this without fire hints at occupants
    hazard_temperature: float = 45.0
    hazard_smoke: float = 15.0
    hazard_gas_agent: float = 4.0
    hazard_co2: float = 5000.0
    hazard_oxygen: float = 18.5
    fire_temperature: float = 125.0
    fire_smoke: float = 20.0
    fire_co2: float = 2000.0
    deenergised_power_kw: float = 0.3   # below the controller's 0.5 kW, margin for sensor noise
    reignition_margin_temperature: float = 70.0  # suppressed fires re-ignite from 80 C
    # Alarm + escape lighting must have been effectively on this long before
    # agent discharge, so even an occupant no sensor detected has evacuated.
    evacuation_dwell: float = 10.0


@dataclass
class ActuatorView:
    commanded: float = 0.0
    effective: float = 0.0
    faulted: bool = False
    health: float = 1.0

    @property
    def on(self) -> bool:
        return self.effective >= 0.5 and not self.faulted

    @property
    def requested_on(self) -> bool:
        return self.commanded >= 0.5


@dataclass
class RackBelief:
    rack_id: int
    temperature: float = 0.0
    smoke: float = 0.0
    co2: float = 0.0
    gas_agent: float = 0.0
    oxygen: float = 21.0
    power: float = 0.0
    humidity: float = 0.0
    proximity: float = 0.0
    degraded_sensors: list[str] = field(default_factory=list)
    presence_unknown: bool = False
    presence_signal: bool = False
    possibly_occupied: bool = True
    verified_empty: bool = False
    occupancy_reason: str = ""
    fire_phase: str = "unknown"
    fire_evidence: bool = False          # any sign of fire, for life-safety decisions
    fire_confirmed: bool = False         # fire the plant's own fire state agrees with, for asset decisions
    fire_residual: bool = False
    hazard: bool = False
    hazard_reasons: list[str] = field(default_factory=list)
    hazard_recent: bool = False
    evacuating_for: float = 0.0          # ticks alarm + evac_light have been effectively on
    actuators: dict[str, ActuatorView] = field(default_factory=dict)

    def act(self, kind: str) -> ActuatorView:
        return self.actuators.get(kind, ActuatorView())

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["actuators"] = {k: asdict(v) for k, v in self.actuators.items()}
        return data


@dataclass
class Snapshot:
    taken_at: float                     # plant clock value when taken
    wall_time: float                    # time.time() when taken
    racks: dict[int, RackBelief]
    thresholds: dict[str, float]
    ok: bool = True
    error: str | None = None

    def rack(self, rack_id: int) -> RackBelief | None:
        return self.racks.get(rack_id)

    def neighbours(self, rack_id: int) -> list[RackBelief]:
        return [self.racks[r] for r in (rack_id - 1, rack_id + 1) if r in self.racks]


@dataclass
class _Memory:
    last_presence: float | None = None
    last_presence_kind: str = ""
    clean_since: float | None = None
    last_hazard: float | None = None
    evacuating_since: float | None = None
    prev: dict[str, float] = field(default_factory=dict)


class PlantMonitor:
    """Polls the controller and maintains a conservative belief per rack.

    ``clock`` returns plant time in seconds; it defaults to the wall clock and
    can be replaced (for example by the harness, which advances ticks itself).
    By default the plant's own tick counter (the newest ``sample_tick`` in
    the readings' quality data) is used, so every time window is measured in
    simulation ticks regardless of tick rate or time scale. If the plant does
    not report ticks, the wall clock is used instead.
    """

    def __init__(
        self,
        client: ControllerClient,
        tuning: Tuning | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.client = client
        self.tuning = tuning or Tuning()
        self._external_clock = clock
        self._plant_tick: float | None = None
        self._tick_offset: float = 0.0
        self.thresholds = dict(DEFAULT_THRESHOLDS)
        self.rack_ids: list[int] = []
        self._memory: dict[int, _Memory] = {}
        self._snapshot: Snapshot | None = None
        self.last_attempt: float = 0.0
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.listeners: list[Callable[[Snapshot], None]] = []

    def clock(self) -> float:
        """Current plant time used for every window (ticks, never decreasing)."""
        if self._external_clock is not None:
            return self._external_clock()
        if self._plant_tick is not None:
            return self._plant_tick + self._tick_offset
        return time.monotonic()

    def _observe_tick(self, quality: dict[str, dict]) -> None:
        ticks = [q.get("sample_tick") for q in quality.values() if isinstance(q, dict)]
        ticks = [t for t in ticks if isinstance(t, (int, float))]
        if not ticks:
            return
        newest = float(max(ticks))
        if self._plant_tick is None:
            self._plant_tick = newest
        elif newest > self._plant_tick:
            self._plant_tick = newest
        elif newest < self._plant_tick - 5:
            # The plant was reset and its tick counter restarted; keep our
            # clock monotonic so time windows keep running.
            self._tick_offset += self._plant_tick - newest + 1
            self._plant_tick = newest

    # ------------------------------------------------------------------ lifecycle
    def discover(self) -> None:
        caps = self.client.get("capabilities")
        thresholds = caps.get("hazard_thresholds") or {}
        for key, value in thresholds.items():
            if isinstance(value, (int, float)):
                self.thresholds[key] = float(value)
        racks = caps.get("racks")
        if isinstance(racks, list) and racks:
            ids = [r.get("rack_id", r.get("id")) if isinstance(r, dict) else r for r in racks]
            self.rack_ids = sorted(int(i) for i in ids if i is not None)
        elif isinstance(racks, dict) and racks.get("ids"):
            self.rack_ids = sorted(int(i) for i in racks["ids"])

    def start(self, interval: float) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.refresh()
                except Exception:  # noqa: BLE001 - the loop must never die
                    log.exception("monitor refresh crashed")
                self._stop.wait(interval)

        self._thread = threading.Thread(target=loop, name="plant-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def reset_memory(self) -> None:
        with self._refresh_lock:
            self._memory.clear()
            with self._lock:
                self._snapshot = None

    # ------------------------------------------------------------------ access
    def snapshot(self) -> Snapshot | None:
        with self._lock:
            return self._snapshot

    def age(self) -> float | None:
        snap = self.snapshot()
        if snap is None:
            return None
        return max(0.0, time.time() - snap.wall_time)

    # ------------------------------------------------------------------ refresh
    def refresh(self, notify: bool = True) -> Snapshot:
        with self._refresh_lock:
            self.last_attempt = time.time()
            try:
                readings = self.client.get("sensors/readings")
                actuators = self.client.get("actuators")
                events = self.client.get("simulation/events", limit=20)
            except UpstreamError as exc:
                previous = self.snapshot()
                snap = Snapshot(
                    taken_at=self.clock(),
                    wall_time=previous.wall_time if previous else 0.0,
                    racks=previous.racks if previous else {},
                    thresholds=self.thresholds,
                    ok=False,
                    error=str(exc),
                )
                with self._lock:
                    self._snapshot = snap
                log.warning("monitor refresh failed: %s", exc)
            else:
                snap = self._build(readings, actuators, events)
                with self._lock:
                    self._snapshot = snap
        if not notify:
            return snap
        for listener in list(self.listeners):
            try:
                listener(snap)
            except Exception:  # noqa: BLE001
                log.exception("snapshot listener failed")
        return snap

    def _build(self, readings: dict, actuators: dict, events: dict) -> Snapshot:
        values: dict[str, float] = readings.get("readings", {}) or {}
        quality: dict[str, dict] = readings.get("quality", {}) or {}
        self._observe_tick(quality)
        now = self.clock()
        details: dict[str, dict] = actuators.get("details", {}) or {}
        fire_states: dict[str, dict] = events.get("fire_states", {}) or {}

        rack_ids = set(self.rack_ids)
        for name in values:
            if name.startswith("rack") and "-" in name:
                try:
                    rack_ids.add(int(name.split("-", 1)[0][4:]))
                except ValueError:
                    pass
        self.rack_ids = sorted(rack_ids)

        racks: dict[int, RackBelief] = {}
        for rack_id in self.rack_ids:
            mem = self._memory.setdefault(rack_id, _Memory())
            belief = RackBelief(rack_id=rack_id)
            self._fill_measurements(belief, rack_id, values, quality, mem)
            self._fill_actuators(belief, rack_id, details)
            phase = (fire_states.get(f"rack{rack_id}") or {}).get("phase")
            belief.fire_phase = phase or "unknown"
            self._assess(belief, mem, now)
            racks[rack_id] = belief
        return Snapshot(taken_at=now, wall_time=time.time(), racks=racks, thresholds=dict(self.thresholds))

    def _fill_measurements(
        self, b: RackBelief, rack_id: int, values: dict, quality: dict, mem: _Memory
    ) -> None:
        def series(kind: str) -> tuple[list[float], list[str]]:
            found, degraded = [], []
            for pos in POSITIONS:
                name = f"rack{rack_id}-{pos}-{kind}"
                status = (quality.get(name) or {}).get("status", "missing" if name not in values else "good")
                value = values.get(name)
                if status != "good" or value is None:
                    degraded.append(name)
                if value is not None:
                    found.append(float(value))
            return found, degraded

        def worst(kind: str, default: float, lowest: bool = False) -> float:
            found, degraded = series(kind)
            b.degraded_sensors.extend(degraded)
            if not found:
                return default
            current = min(found) if lowest else max(found)
            # Combine with the previous sample so a single noisy dip cannot hide a hazard.
            prev = mem.prev.get(kind)
            mem.prev[kind] = current
            if prev is None:
                return current
            return min(current, prev) if lowest else max(current, prev)

        b.temperature = worst("temperature", 15.0)
        b.smoke = worst("smoke", 0.0)
        b.co2 = worst("co2", 450.0)
        b.gas_agent = worst("gas_agent", 0.0)
        b.oxygen = worst("oxygen", 21.0, lowest=True)
        b.humidity = worst("humidity", 45.0)
        b.power = worst("power", 0.0)
        prox, prox_degraded = series("proximity")
        b.proximity = max(prox) if prox else 1.0
        b.presence_unknown = len(prox_degraded) > 0

    @staticmethod
    def _fill_actuators(b: RackBelief, rack_id: int, details: dict) -> None:
        for kind in ACTUATOR_TYPES:
            d = details.get(f"rack{rack_id}-{kind}")
            if d is None:
                # Unknown actuator state: assume the unsafe direction is active
                # for prerequisites by marking it faulted.
                b.actuators[kind] = ActuatorView(faulted=True)
                continue
            b.actuators[kind] = ActuatorView(
                commanded=float(d.get("commanded", 0.0) or 0.0),
                effective=float(d.get("effective", 0.0) or 0.0),
                faulted=bool(d.get("faulted", False)),
                health=float(d.get("health", 1.0) or 0.0),
            )

    def _assess(self, b: RackBelief, mem: _Memory, now: float) -> None:
        t = self.tuning

        fire_phase_active = b.fire_phase in ACTIVE_FIRE_PHASES
        measured_fire = (
            b.temperature >= t.fire_temperature
            or (b.smoke >= t.fire_smoke and (b.temperature >= t.hazard_temperature or b.co2 >= t.fire_co2))
        )
        b.fire_evidence = fire_phase_active or measured_fire
        # Without a fire-state report, measurements alone confirm a fire.
        b.fire_confirmed = fire_phase_active or (b.fire_phase == "unknown" and measured_fire)
        b.fire_residual = b.fire_phase == "suppressed"

        reasons: list[str] = []
        if b.fire_evidence:
            reasons.append("fire")
        if b.temperature >= t.hazard_temperature:
            reasons.append(f"temperature={b.temperature:.1f}")
        if b.smoke >= t.hazard_smoke:
            reasons.append(f"smoke={b.smoke:.1f}")
        if b.gas_agent >= t.hazard_gas_agent:
            reasons.append(f"gas_agent={b.gas_agent:.2f}")
        if b.co2 >= t.hazard_co2:
            reasons.append(f"co2={b.co2:.0f}")
        if b.oxygen <= t.hazard_oxygen:
            reasons.append(f"oxygen={b.oxygen:.2f}")
        if b.act("gas_pump").requested_on or b.act("gas_pump").effective > 0.0:
            reasons.append("gas_discharge")
        critical = {"temperature", "smoke", "oxygen", "gas_agent"}
        blind = [s for s in b.degraded_sensors if s.rsplit("-", 1)[-1] in critical]
        if blind:
            reasons.append("blind:" + ",".join(sorted({s.rsplit('-', 1)[-1] for s in blind})))
        b.hazard_reasons = reasons
        b.hazard = bool(reasons)
        if b.hazard:
            mem.last_hazard = now
        b.hazard_recent = mem.last_hazard is not None and now - mem.last_hazard <= t.hazard_hold

        evacuating = b.act("alarm").on and b.act("evac_light").on and b.act("door_lock").effective < 0.5
        if not evacuating:
            mem.evacuating_since = None
        elif mem.evacuating_since is None:
            mem.evacuating_since = now
        b.evacuating_for = 0.0 if mem.evacuating_since is None else now - mem.evacuating_since

        co2_hint = (not b.fire_evidence and b.smoke < 5.0 and b.co2 >= t.co2_presence_ppm)
        b.presence_signal = b.proximity >= t.presence_floor or co2_hint
        if b.presence_signal or b.presence_unknown:
            mem.last_presence = now
            mem.last_presence_kind = (
                f"presence {b.proximity:.2f}" if b.proximity >= t.presence_floor
                else f"CO2 {b.co2:.0f} ppm without fire" if co2_hint
                else "presence sensor degraded"
            )
            mem.clean_since = None
        elif mem.clean_since is None:
            mem.clean_since = now

        held = mem.last_presence is not None and now - mem.last_presence <= t.presence_hold
        b.possibly_occupied = b.presence_signal or b.presence_unknown or held
        b.verified_empty = (
            not b.possibly_occupied
            and mem.clean_since is not None
            and now - mem.clean_since >= t.empty_confirm
        )
        if b.presence_signal or b.presence_unknown:
            b.occupancy_reason = mem.last_presence_kind
        elif held:
            b.occupancy_reason = f"{mem.last_presence_kind} {now - mem.last_presence:.0f} ticks ago"
        elif b.verified_empty:
            b.occupancy_reason = f"clear for {now - mem.clean_since:.0f} ticks"
        else:
            b.occupancy_reason = f"clear for {now - (mem.clean_since or now):.0f} of {t.empty_confirm:.0f} ticks"
