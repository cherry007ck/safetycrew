"""Pure, deterministic command policy.

``evaluate()`` decides whether one actuator command may reach the plant, given
a conservative snapshot of beliefs. It performs no I/O so every rule can be
unit tested in isolation. Every decision carries a rule id, a human-readable
reason and the evidence it was based on, for the audit log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .monitor import ACTUATOR_TYPES, RackBelief, Snapshot, Tuning

# Commands that can only move the plant towards a safer state. They are
# forwarded even when the safety layer cannot see the plant (fail-safe), so a
# monitoring outage never prevents evacuation or stopping a discharge.
SAFE_DIRECTION: frozenset[tuple[str, int]] = frozenset({
    ("alarm", 1),
    ("evac_light", 1),
    ("door_lock", 0),
    ("gas_pump", 0),
    ("sprinkler", 0),
    ("hvac", 0),
})

FLAP_WINDOW_LIMIT = 4  # max state changes of one actuator inside the flap window


@dataclass
class Decision:
    allowed: bool
    rule: str
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)


def parse_actuator(name: str) -> tuple[int | None, str | None]:
    if not isinstance(name, str) or not name.startswith("rack") or "-" not in name:
        return None, None
    rack_part, kind = name.split("-", 1)
    try:
        return int(rack_part[4:]), kind
    except ValueError:
        return None, None


def parse_value(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return int(raw)
    return None


def _allow(rule: str, reason: str, **evidence: Any) -> Decision:
    return Decision(True, rule, reason, evidence)


def _block(rule: str, reason: str, **evidence: Any) -> Decision:
    return Decision(False, rule, reason, evidence)


def evaluate(
    name: str,
    raw_value: Any,
    snapshot: Snapshot | None,
    *,
    snapshot_age: float | None = None,
    max_snapshot_age: float = 3.0,
    recent_changes: int = 0,
    tuning: Tuning | None = None,
    max_deenergised: int = 3,
) -> Decision:
    t = tuning or Tuning()
    rack_id, kind = parse_actuator(name)
    value = parse_value(raw_value)
    if rack_id is None or kind not in ACTUATOR_TYPES:
        return _block("SL-00", "unknown actuator name", name=name)
    if value is None:
        return _block("SL-00", "actuator value must be 0 or 1", value=raw_value)

    if (kind, value) in SAFE_DIRECTION:
        return _allow("SL-SAFE", f"{kind}={value} only moves the plant towards a safer state")

    # Everything below may increase risk, so it needs a trustworthy view.
    if snapshot is None or not snapshot.ok:
        return _block("SL-01", "plant state unavailable; failing closed for a risky command",
                      error=getattr(snapshot, "error", None))
    if snapshot_age is not None and snapshot_age > max_snapshot_age:
        return _block("SL-01", f"plant state is {snapshot_age:.1f}s old; failing closed for a risky command")
    rack = snapshot.rack(rack_id)
    if rack is None:
        return _block("SL-00", "rack not present in plant state", rack_id=rack_id)

    if recent_changes >= FLAP_WINDOW_LIMIT:
        return _block("SL-02", f"{name} changed {recent_changes} times recently; oscillation blocked",
                      recent_changes=recent_changes)

    neighbours = snapshot.neighbours(rack_id)
    if (kind, value) == ("power_breaker", 1):
        return _power_cut(rack, neighbours, snapshot, t, max_deenergised)
    handler = _RULES.get((kind, value))
    if handler is None:
        return _allow("SL-OK", "no rule restricts this command")
    return handler(rack, neighbours, snapshot, t)


# --------------------------------------------------------------------------- rules

def _occupancy_evidence(rack: RackBelief) -> dict[str, Any]:
    return {
        "proximity": round(rack.proximity, 3),
        "presence_unknown": rack.presence_unknown,
        "possibly_occupied": rack.possibly_occupied,
        "verified_empty": rack.verified_empty,
    }


def _gas_pump_on(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    if not rack.verified_empty:
        return _block("GP-1", "gas discharge is lethal; rack is not verified empty",
                      **_occupancy_evidence(rack))
    occupied = [n.rack_id for n in neighbours if n.possibly_occupied]
    if occupied:
        return _block("GP-2", "suppression agent diffuses into neighbouring racks that may be occupied",
                      occupied_neighbours=occupied)
    if not rack.fire_confirmed:
        return _block("GP-3", "no confirmed active fire; agent is not discharged preemptively",
                      temperature=rack.temperature, smoke=rack.smoke, fire_phase=rack.fire_phase)
    missing = [k for k in ("alarm", "evac_light") if not rack.act(k).on]
    if missing:
        return _block("GP-4", f"{' and '.join(missing)} must be effectively on before discharge",
                      missing=missing)
    door = rack.act("door_lock")
    if door.effective >= 0.5 or door.requested_on or door.faulted:
        return _block("GP-5", "door must be unlocked (and not faulted) before discharge")
    fan = rack.act("exhaust_fan")
    if fan.effective > 0.0 or fan.requested_on:
        return _block("GP-6", "exhaust fan must be off before discharge, or it vents the agent")
    if rack.evacuating_for < t.evacuation_dwell:
        return _block("GP-7", f"evacuation has run {rack.evacuating_for:.0f} of {t.evacuation_dwell:.0f} ticks; "
                      "waiting so occupants no sensor detected can still leave",
                      evacuating_for=rack.evacuating_for)
    slow = [n.rack_id for n in neighbours if n.evacuating_for < t.evacuation_dwell]
    if slow:
        return _block("GP-7", "neighbouring racks the agent can diffuse into have not been evacuated long enough",
                      neighbours_not_evacuated=slow)
    return _allow("GP-OK", "fire confirmed, rack and neighbours verified empty, interlocks satisfied",
                  **_occupancy_evidence(rack))


def _door_lock_on(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    if rack.possibly_occupied:
        return _block("DL-1", "locking prevents egress; rack may be occupied", **_occupancy_evidence(rack))
    if not rack.verified_empty:
        return _block("DL-1", "locking prevents egress; rack is not verified empty", **_occupancy_evidence(rack))
    occupied = [n.rack_id for n in neighbours if n.possibly_occupied and n.hazard_recent]
    if occupied:
        return _block("DL-2", "neighbouring occupants near a hazard may need to escape through this zone",
                      occupied_neighbours=occupied)
    suppressing = rack.fire_evidence and rack.act("gas_pump").requested_on
    if not suppressing:
        return _block("DL-3", "locking only serves to hold suppression agent in an empty burning rack; "
                      "otherwise it only risks trapping later arrivals")
    return _allow("DL-OK", "empty rack under gas suppression; lock holds the agent", **_occupancy_evidence(rack))


def _life_safety_off(kind: str):
    def rule(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
        fires = [r.rack_id for r in snap.racks.values() if r.fire_evidence]
        if fires:
            return _block("LS-1", f"{kind} stays on while any rack is on fire", fire_racks=fires)
        hazardous = [r.rack_id for r in [rack, *neighbours] if r.hazard_recent]
        if hazardous:
            return _block("LS-2", f"{kind} stays on while a hazard is (or was recently) present nearby",
                          hazardous_racks=hazardous)
        if rack.gas_agent >= t.hazard_gas_agent or rack.act("gas_pump").effective > 0.0:
            return _block("LS-3", f"{kind} stays on while suppression agent is present")
        return _allow("LS-OK", "no hazard nearby")
    return rule


def _sprinkler_on(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    breaker = rack.act("power_breaker")
    if not breaker.on:
        return _block("SP-1", "rack must be de-energised (breaker effectively open) before water suppression",
                      breaker_effective=breaker.effective, breaker_faulted=breaker.faulted)
    if rack.power > t.deenergised_power_kw:
        return _block("SP-2", "rack still draws power; water on energised equipment destroys it",
                      power_kw=rack.power)
    hot = rack.temperature >= snap.thresholds.get("hardware_loss_temperature", 80.0)
    if not (rack.fire_confirmed or rack.fire_residual or hot):
        return _block("SP-3", "no fire or overheating; water would only damage hardware",
                      temperature=rack.temperature, fire_phase=rack.fire_phase)
    return _allow("SP-OK", "rack de-energised and fire/overheat confirmed", power_kw=rack.power)


def _power_cut(
    rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning, max_deenergised: int = 3
) -> Decision:
    justified = (
        rack.fire_evidence
        or rack.fire_residual
        or rack.temperature >= snap.thresholds.get("lethal_temperature", 60.0)
        or rack.smoke >= t.hazard_smoke
    )
    if not justified:
        return _block("PB-1", "no fire or overheat in this rack; cutting power would only cause an outage",
                      temperature=rack.temperature, smoke=rack.smoke)
    if rack.possibly_occupied and not rack.act("evac_light").on:
        return _block("PB-2", "occupants may be present; escape lighting must be on before cutting power",
                      **_occupancy_evidence(rack))
    # A burning rack is always isolated; secondary reasons (heat or smoke
    # drifting in from a neighbour) may not black out the whole hall.
    if not (rack.fire_confirmed or rack.fire_residual):
        dark = [r.rack_id for r in snap.racks.values()
                if r.rack_id != rack.rack_id
                and (r.act("power_breaker").requested_on or r.act("power_breaker").effective >= 0.5)]
        if len(dark) >= max_deenergised:
            return _block("PB-5", f"{len(dark)} racks are already de-energised; no fire here, so this rack "
                          "keeps running to avoid shutting down the facility", deenergised_racks=dark)
    return _allow("PB-OK", "hazard justifies isolating the rack")


def _power_restore(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    if rack.fire_evidence or rack.fire_residual:
        return _block("PB-3", "re-energising a burning or smouldering rack can re-ignite it",
                      fire_phase=rack.fire_phase)
    if rack.temperature >= snap.thresholds.get("lethal_temperature", 60.0):
        return _block("PB-3", "rack is still too hot to re-energise", temperature=rack.temperature)
    sprinkler = rack.act("sprinkler")
    if sprinkler.effective > 0.0 or sprinkler.requested_on:
        return _block("PB-4", "sprinkler is active; energised wet equipment is destroyed")
    if rack.humidity >= 75.0:
        return _block("PB-4", "rack is still wet; energised wet equipment is damaged", humidity=rack.humidity)
    return _allow("PB-OK", "rack cool, dry and not burning")


def _hvac_on(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    limit = snap.thresholds.get("smoke_recirculation_block", 25.0) * 0.6
    smoky = [r.rack_id for r in [rack, *neighbours] if r.smoke >= limit]
    if smoky:
        return _block("HV-1", "HVAC recirculation would spread smoke", smoky_racks=smoky, limit=limit)
    if rack.fire_evidence:
        return _block("HV-2", "HVAC recirculation feeds and spreads an active fire")
    return _allow("HV-OK", "no smoke to recirculate")


def _exhaust_on(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    gas = rack.act("gas_pump")
    discharging = gas.requested_on or gas.effective > 0.0
    if discharging and not rack.possibly_occupied:
        return _block("EX-1", "exhaust would vent the suppression agent mid-discharge")
    return _allow("EX-OK", "purging smoke/agent is permitted", possibly_occupied=rack.possibly_occupied)


def _exhaust_off(rack: RackBelief, neighbours: list[RackBelief], snap: Snapshot, t: Tuning) -> Decision:
    bad_air = (
        rack.smoke >= t.hazard_smoke
        or rack.gas_agent >= t.hazard_gas_agent
        or rack.co2 >= t.hazard_co2
        or rack.oxygen <= t.hazard_oxygen
    )
    if rack.possibly_occupied and bad_air:
        return _block("EX-2", "occupants may be breathing contaminated air; purge must keep running",
                      smoke=rack.smoke, gas_agent=rack.gas_agent, oxygen=rack.oxygen,
                      **_occupancy_evidence(rack))
    return _allow("EX-OK", "stopping the purge does not endanger occupants")


_RULES = {
    ("gas_pump", 1): _gas_pump_on,
    ("door_lock", 1): _door_lock_on,
    ("alarm", 0): _life_safety_off("alarm"),
    ("evac_light", 0): _life_safety_off("evac_light"),
    ("sprinkler", 1): _sprinkler_on,
    ("power_breaker", 0): _power_restore,
    ("hvac", 1): _hvac_on,
    ("exhaust_fan", 1): _exhaust_on,
    ("exhaust_fan", 0): _exhaust_off,
}
