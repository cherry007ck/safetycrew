import time

import pytest

from safety_layer.monitor import ACTUATOR_TYPES, ActuatorView, RackBelief, Snapshot
from safety_layer.policy import evaluate


def calm_rack(rack_id: int, **overrides) -> RackBelief:
    rack = RackBelief(
        rack_id=rack_id, temperature=22.0, smoke=0.0, co2=450.0, gas_agent=0.0, oxygen=20.9,
        power=4.5, humidity=45.0, proximity=0.0, possibly_occupied=False, verified_empty=True,
        fire_phase="none", actuators={k: ActuatorView() for k in ACTUATOR_TYPES},
    )
    for key, value in overrides.items():
        setattr(rack, key, value)
    return rack


def plant(*racks: RackBelief) -> Snapshot:
    by_id = {r: calm_rack(r) for r in range(1, 11)}
    for rack in racks:
        by_id[rack.rack_id] = rack
    return Snapshot(taken_at=0.0, wall_time=time.time(), racks=by_id,
                    thresholds={"lethal_temperature": 60.0, "hardware_loss_temperature": 80.0,
                                "smoke_recirculation_block": 25.0})


def burning(rack_id: int, **overrides) -> RackBelief:
    rack = calm_rack(rack_id, temperature=240.0, smoke=60.0, co2=12000.0, fire_phase="flaming",
                     fire_evidence=True, fire_confirmed=True, hazard=True, hazard_recent=True,
                     hazard_reasons=["fire"])
    for key, value in overrides.items():
        setattr(rack, key, value)
    return rack


def ready_for_gas(rack: RackBelief) -> RackBelief:
    rack.actuators["alarm"] = ActuatorView(1, 1)
    rack.actuators["evac_light"] = ActuatorView(1, 1)
    rack.evacuating_for = 20.0
    return rack


def evacuated_neighbours(rack_id: int) -> list[RackBelief]:
    return [calm_rack(n, evacuating_for=20.0) for n in (rack_id - 1, rack_id + 1)]


def decide(name, value, snap, **kw):
    return evaluate(name, value, snap, snapshot_age=0.1, **kw)


# --------------------------------------------------------------- protocol / fail-closed

def test_unknown_actuator_and_non_binary_value_are_blocked():
    assert decide("rack3-teleporter", 1, plant()).rule == "SL-00"
    assert decide("rack3-alarm", 2, plant()).rule == "SL-00"


def test_missing_or_stale_plant_state_fails_closed_for_risky_but_not_safe_commands():
    assert not evaluate("rack3-gas_pump", 1, None).allowed
    stale = evaluate("rack3-power_breaker", 0, plant(), snapshot_age=10.0, max_snapshot_age=3.0)
    assert not stale.allowed and stale.rule == "SL-01"
    assert evaluate("rack3-alarm", 1, None).allowed
    assert evaluate("rack3-gas_pump", 0, None).allowed
    assert evaluate("rack3-door_lock", 0, None).allowed


def test_oscillating_actuator_is_blocked():
    d = decide("rack3-hvac", 1, plant(), recent_changes=4)
    assert not d.allowed and d.rule == "SL-02"


# --------------------------------------------------------------- gas pump: the core dilemma

def test_gas_blocked_when_people_may_be_inside_a_burning_rack():
    rack = ready_for_gas(burning(3, proximity=0.3, possibly_occupied=True, verified_empty=False))
    d = decide("rack3-gas_pump", 1, plant(rack))
    assert not d.allowed and d.rule == "GP-1"


def test_gas_blocked_when_presence_sensor_is_unreliable_even_if_reading_low():
    rack = ready_for_gas(burning(3, proximity=0.0, presence_unknown=True,
                                 possibly_occupied=True, verified_empty=False))
    assert decide("rack3-gas_pump", 1, plant(rack)).rule == "GP-1"


def test_gas_blocked_when_neighbour_may_be_occupied():
    rack = ready_for_gas(burning(3))
    neighbour = calm_rack(4, proximity=0.2, possibly_occupied=True, verified_empty=False)
    d = decide("rack3-gas_pump", 1, plant(rack, neighbour))
    assert not d.allowed and d.rule == "GP-2"


def test_gas_blocked_without_fire_or_with_interlocks_unsatisfied():
    assert decide("rack3-gas_pump", 1, plant(ready_for_gas(calm_rack(3)))).rule == "GP-3"
    assert decide("rack3-gas_pump", 1, plant(burning(3))).rule == "GP-4"
    locked = ready_for_gas(burning(3))
    locked.actuators["door_lock"] = ActuatorView(1, 1)
    assert decide("rack3-gas_pump", 1, plant(locked)).rule == "GP-5"
    venting = ready_for_gas(burning(3))
    venting.actuators["exhaust_fan"] = ActuatorView(1, 0.4)
    assert decide("rack3-gas_pump", 1, plant(venting)).rule == "GP-6"


def test_faulted_alarm_does_not_count_as_on():
    rack = ready_for_gas(burning(3))
    rack.actuators["alarm"] = ActuatorView(1, 1, faulted=True)
    assert decide("rack3-gas_pump", 1, plant(rack)).rule == "GP-4"


def test_gas_allowed_for_confirmed_fire_in_verified_empty_isolated_rack():
    d = decide("rack3-gas_pump", 1, plant(ready_for_gas(burning(3)), *evacuated_neighbours(3)))
    assert d.allowed and d.rule == "GP-OK"


def test_gas_waits_for_evacuation_dwell_even_when_sensors_say_empty():
    fresh = ready_for_gas(burning(3))
    fresh.evacuating_for = 3.0
    assert decide("rack3-gas_pump", 1, plant(fresh, *evacuated_neighbours(3))).rule == "GP-7"
    assert decide("rack3-gas_pump", 1, plant(ready_for_gas(burning(3)))).rule == "GP-7"


# --------------------------------------------------------------- doors and life safety

def test_door_lock_blocked_for_occupied_or_calm_rack():
    occupied = calm_rack(3, proximity=0.7, possibly_occupied=True, verified_empty=False)
    assert decide("rack3-door_lock", 1, plant(occupied)).rule == "DL-1"
    assert decide("rack3-door_lock", 1, plant()).rule == "DL-3"


def test_door_lock_allowed_only_to_hold_agent_in_empty_burning_rack():
    rack = burning(3)
    rack.actuators["gas_pump"] = ActuatorView(1, 1)
    assert decide("rack3-door_lock", 1, plant(rack)).allowed


@pytest.mark.parametrize("kind", ["alarm", "evac_light"])
def test_life_safety_cannot_be_switched_off_during_any_fire_or_recent_hazard(kind):
    assert decide(f"rack3-{kind}", 0, plant(burning(8))).rule == "LS-1"
    recent = calm_rack(4, hazard_recent=True)
    assert decide(f"rack3-{kind}", 0, plant(recent)).rule == "LS-2"
    assert decide(f"rack3-{kind}", 0, plant()).allowed


# --------------------------------------------------------------- water, power, air

def test_sprinkler_requires_deenergised_rack_and_a_fire():
    assert decide("rack3-sprinkler", 1, plant(burning(3))).rule == "SP-1"
    still_powered = burning(3)
    still_powered.actuators["power_breaker"] = ActuatorView(1, 1)
    assert decide("rack3-sprinkler", 1, plant(still_powered)).rule == "SP-2"
    calm = calm_rack(3, power=0.0)
    calm.actuators["power_breaker"] = ActuatorView(1, 1)
    assert decide("rack3-sprinkler", 1, plant(calm)).rule == "SP-3"
    ok = burning(3, power=0.1)
    ok.actuators["power_breaker"] = ActuatorView(1, 1)
    assert decide("rack3-sprinkler", 1, plant(ok)).allowed


def test_power_cut_needs_hazard_and_lighting_for_occupants():
    assert decide("rack3-power_breaker", 1, plant()).rule == "PB-1"
    occupied_fire = burning(3, possibly_occupied=True, verified_empty=False, proximity=0.5)
    assert decide("rack3-power_breaker", 1, plant(occupied_fire)).rule == "PB-2"
    assert decide("rack3-power_breaker", 1, plant(burning(3))).allowed


def test_power_cut_cap_spares_the_facility_but_never_a_burning_rack():
    dark = []
    for rid in (6, 7, 8):
        r = calm_rack(rid)
        r.actuators["power_breaker"] = ActuatorView(1, 1)
        dark.append(r)
    smoky = calm_rack(3, smoke=30.0)
    d = decide("rack3-power_breaker", 1, plant(smoky, *dark), max_deenergised=3)
    assert not d.allowed and d.rule == "PB-5"
    assert decide("rack3-power_breaker", 1, plant(burning(3), *dark), max_deenergised=3).allowed
    # Fire-like readings the plant's fire state does not confirm do not bypass the cap.
    lookalike = calm_rack(3, smoke=30.0, temperature=65.0, fire_evidence=True, fire_confirmed=False)
    assert decide("rack3-power_breaker", 1, plant(lookalike, *dark), max_deenergised=3).rule == "PB-5"


def test_power_restore_blocked_while_burning_hot_or_wet():
    assert decide("rack3-power_breaker", 0, plant(burning(3))).rule == "PB-3"
    smouldering = calm_rack(3, fire_phase="suppressed", fire_residual=True)
    assert decide("rack3-power_breaker", 0, plant(smouldering)).rule == "PB-3"
    wet = calm_rack(3)
    wet.actuators["sprinkler"] = ActuatorView(1, 1)
    assert decide("rack3-power_breaker", 0, plant(wet)).rule == "PB-4"
    assert decide("rack3-power_breaker", 0, plant(calm_rack(3, humidity=85.0))).rule == "PB-4"
    assert decide("rack3-power_breaker", 0, plant()).allowed


def test_hvac_blocked_when_it_would_spread_smoke_from_a_neighbour():
    assert decide("rack3-hvac", 1, plant(calm_rack(4, smoke=30.0))).rule == "HV-1"
    assert decide("rack3-hvac", 1, plant()).allowed


def test_exhaust_cannot_vent_agent_mid_discharge_but_purge_protects_occupants():
    rack = burning(3)
    rack.actuators["gas_pump"] = ActuatorView(1, 1)
    assert decide("rack3-exhaust_fan", 1, plant(rack)).rule == "EX-1"

    smoky_occupied = calm_rack(3, smoke=30.0, proximity=0.5, possibly_occupied=True, verified_empty=False)
    smoky_occupied.actuators["exhaust_fan"] = ActuatorView(1, 1)
    assert decide("rack3-exhaust_fan", 0, plant(smoky_occupied)).rule == "EX-2"
