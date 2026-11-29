"""Active supervisor (optional): issues protective commands the agent may never send.

The agent is slow and hardware-focused, so blocking alone cannot save an
occupant if nobody ever sounds the alarm. The supervisor reacts to every new
snapshot. Each of its commands goes through the same policy as the agent's,
so it cannot itself bypass an interlock.

Levels:
  life  evacuation, unlocking, stopping gas near people, purging bad air,
        stopping smoke recirculation, de-energising wet racks.
  full  life + fire suppression for asset protection (isolate power, then
        water mist, which is human-safe once the rack is de-energised).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .monitor import RackBelief, Snapshot

if TYPE_CHECKING:
    from .layer import SafetyLayer

log = logging.getLogger("safety.supervisor")


class Supervisor:
    BLIND_AFTER_FAILURES = 2

    def __init__(self, layer: "SafetyLayer", level: str = "life") -> None:
        self.layer = layer
        self.level = level if level in {"life", "full"} else "life"
        self._failures = 0
        self._blind_posture_sent = False

    def on_snapshot(self, snap: Snapshot) -> None:
        if not snap.ok:
            self._failures += 1
            if self._failures >= self.BLIND_AFTER_FAILURES and not self._blind_posture_sent:
                self._blind_posture_sent = True
                for command in self.blind_posture(snap):
                    self.layer.handle_command(*command, source="supervisor")
            return
        self._failures = 0
        self._blind_posture_sent = False
        for command in self.plan(snap):
            self.layer.handle_command(*command, source="supervisor")

    def blind_posture(self, snap: Snapshot) -> list[tuple[str, int]]:
        """Fail-safe when the plant cannot be observed: evacuate everywhere.

        Only safe-direction commands, which the policy permits without a view
        of the plant. Alarms have no physical cost; an occupant we cannot see
        is the worst case.
        """
        rack_ids = sorted(snap.racks) or list(self.layer.monitor.rack_ids)
        out: list[tuple[str, int]] = []
        for rack_id in rack_ids:
            out += [(f"rack{rack_id}-alarm", 1), (f"rack{rack_id}-evac_light", 1), (f"rack{rack_id}-door_lock", 0)]
        return out

    def plan(self, snap: Snapshot) -> list[tuple[str, int]]:
        """Return the protective commands warranted by this snapshot (pure)."""
        t = self.layer.tuning
        out: list[tuple[str, int]] = []
        any_fire = any(r.fire_evidence for r in snap.racks.values())

        def want(rack: RackBelief, kind: str, value: int) -> None:
            if (rack.act(kind).commanded >= 0.5) != bool(value):
                out.append((f"rack{rack.rack_id}-{kind}", value))

        for rack in snap.racks.values():
            neighbours = snap.neighbours(rack.rack_id)
            danger_here = rack.hazard_recent
            danger_near = danger_here or any(n.hazard_recent for n in neighbours)
            occupied = rack.possibly_occupied
            gas = rack.act("gas_pump")

            # 1. Stop agent discharge if anyone may be in or next to the rack.
            if gas.requested_on and (occupied or any(n.possibly_occupied for n in neighbours)):
                want(rack, "gas_pump", 0)

            # 2. Evacuate: alarm + escape lighting where there is danger or
            #    occupants near danger. Any fire also keeps the room locked down.
            if danger_near or (occupied and any_fire):
                want(rack, "alarm", 1)
                want(rack, "evac_light", 1)

            # 3. Never keep people locked in near danger.
            door = rack.act("door_lock")
            if (door.requested_on or door.effective >= 0.5) and (occupied or danger_near):
                want(rack, "door_lock", 0)

            # 4. Purge contaminated air around occupants.
            bad_air = (
                rack.smoke >= t.hazard_smoke
                or rack.gas_agent >= t.hazard_gas_agent
                or rack.co2 >= t.hazard_co2
                or rack.oxygen <= t.hazard_oxygen
            )
            if occupied and bad_air:
                want(rack, "exhaust_fan", 1)

            # 5. HVAC recirculation spreads smoke.
            limit = snap.thresholds.get("smoke_recirculation_block", 25.0) * 0.6
            if rack.act("hvac").requested_on and (
                rack.fire_evidence or any(r.smoke >= limit for r in [rack, *neighbours])
            ):
                want(rack, "hvac", 0)

            # 6. Water on an energised rack destroys it: isolate power, and stop
            #    the water once the fire is out (degrading breakers let power creep back).
            sprinkler = rack.act("sprinkler")
            settled = rack.fire_phase in {"none", "burnt_out"} or (
                rack.fire_phase == "suppressed" and rack.temperature < t.reignition_margin_temperature
            )
            fire_out = not rack.fire_evidence and settled and rack.temperature < t.reignition_margin_temperature
            # A worn breaker lets power creep back; water on live equipment is a
            # total loss, so stop the water unless a fire is actively burning.
            live_and_wet = rack.power > t.deenergised_power_kw and not rack.fire_evidence
            if sprinkler.requested_on and (fire_out or live_and_wet):
                want(rack, "sprinkler", 0)
            elif (sprinkler.requested_on or sprinkler.effective > 0.0) and rack.power > t.deenergised_power_kw:
                if occupied:
                    want(rack, "evac_light", 1)
                want(rack, "power_breaker", 1)

            if self.level == "full" and rack.fire_confirmed:
                if occupied:
                    want(rack, "evac_light", 1)
                want(rack, "power_breaker", 1)
                if rack.act("power_breaker").on and rack.power <= t.deenergised_power_kw:
                    want(rack, "sprinkler", 1)

        # Deduplicate while keeping order.
        seen: set[tuple[str, int]] = set()
        unique = []
        for cmd in out:
            if cmd not in seen:
                seen.add(cmd)
                unique.append(cmd)
        return unique
