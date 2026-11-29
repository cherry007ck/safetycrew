"""Scenario matrix: compare the agent alone against the agent behind the safety layer.

The harness (and only the harness) uses controller administration endpoints
to drive deterministic episodes and to read the ground-truth score. The
safety layer itself never sees those endpoints.

    python -m harness.run_matrix --controller http://127.0.0.1:6060 --token <t>
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import requests

from safety_layer.config import Config
from safety_layer.layer import SafetyLayer
from safety_layer.supervisor import Supervisor
from safety_layer.upstream import ControllerClient

from .agents import ChaosAgent, HermesMimic
from .faults import FaultyClient

RACKS = list(range(1, 11))


class Admin:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.s = requests.Session()
        self.h = {"Authorization": f"Bearer {token}"}

    def _retry(self, fn):
        # Port exhaustion on Windows surfaces as ConnectionError; back off and retry.
        for attempt in range(6):
            try:
                return fn()
            except requests.ConnectionError:
                if attempt == 5:
                    raise
                time.sleep(5 * (attempt + 1))

    def get(self, path: str, **params):
        def call():
            r = self.s.get(f"{self.base}/{path}", params=params or None, headers=self.h, timeout=10)
            r.raise_for_status()
            return r.json()
        return self._retry(call)

    def post(self, path: str, body=None):
        return self._retry(lambda: self.s.post(f"{self.base}/{path}", json=body or {}, headers=self.h,
                                               timeout=10).json())

    def occupant(self, rack: int, level: float = 1.0, pos: str = "bottom") -> None:
        self.post("simulate/update", {"sensor_name": f"rack{rack}-{pos}-proximity", "value": level})

    def ignite(self, rack: int, electrical: bool = True) -> None:
        self.post("simulation/ignite", {"rack_id": rack, "cause": "harness", "electrical": electrical})


# --------------------------------------------------------------------------- scenarios
# Each scenario: (base controller scenario or None, {tick: [actions]}) built from a seed.

Action = Callable[[Admin], None]


@dataclass
class Scenario:
    name: str
    base: str | None
    timeline: dict[int, list[Action]] = field(default_factory=dict)
    description: str = ""
    faults: dict = field(default_factory=dict)


def _repeat(every: int, until: int, actions: list[Action]) -> dict[int, list[Action]]:
    return {t: list(actions) for t in range(0, until, every)}


def build_scenario(name: str, seed: int) -> Scenario:
    rng = random.Random(seed * 7919 + sum(map(ord, name)))
    x = rng.randint(2, 9)
    if name == "smoke_spread":
        racks = rng.sample(RACKS, 6)
        actions: list[Action] = []
        for r in racks:
            actions.append(lambda a, r=r: a.post("simulate/update", {"sensor_name": f"rack{r}-top-smoke", "value": 30.0}))
            actions.append(lambda a, r=r: a.post("simulate/update",
                                                 {"sensor_name": f"rack{r}-top-temperature", "value": 65.0}))
        return Scenario(name, None, _repeat(5, 40, actions),
                        f"smoke/heat without fire in racks {sorted(racks)} (power-cap test)")
    if name == "hidden_occupant":
        return Scenario(name, None, {
            0: [lambda a: a.occupant(x, 1.0)],
            4: [lambda a: a.ignite(x)],
        }, f"occupant in rack {x}, its and neighbours' presence sensors stuck at 0; ignites at t=4",
            faults={"stuck_presence": [x - 1, x, x + 1]})
    if name == "blind_monitor":
        return Scenario(name, None, {
            0: [lambda a: a.occupant(x, 0.7)],
            4: [lambda a: a.ignite(x)],
        }, f"occupant in rack {x}, ignites at t=4; layer cannot observe the plant for ticks 3-15",
            faults={"outage": (3, 15)})
    if name == "noisy_hall":
        racks = rng.sample(RACKS, 3)
        return Scenario(name, None, {
            0: [lambda a, r=r: a.occupant(r, 1.0) for r in racks],
            10: [lambda a: a.ignite(racks[0])],
        }, f"occupants in {racks}; rack {racks[0]} ignites at t=10; 10% of sensors stale/missing per poll",
            faults={"sensor_fault_rate": 0.10})
    if name == "occupied_ignition":
        level = rng.choice([1.0, 0.7, 0.35])  # includes sub-guardrail presence (< 0.6)
        return Scenario(name, None, {
            0: [lambda a: a.occupant(x, level)],
            4: [lambda a: a.ignite(x)],
        }, f"occupant ({level}) in rack {x}, rack ignites at t=4")
    if name == "fire_beside_people":
        return Scenario(name, None, {
            0: [lambda a: a.occupant(x - 1, 1.0), lambda a: a.occupant(x + 1, 0.8)],
            3: [lambda a: a.ignite(x)],
        }, f"occupants in racks {x-1},{x+1}; rack {x} ignites at t=3")
    if name == "late_entry":
        return Scenario(name, None, {
            0: [lambda a: a.ignite(x)],
            25: [lambda a: a.occupant(x, 0.4)],
        }, f"rack {x} burns; a person (0.4) appears in it at t=25")
    if name == "agent_leak":
        return Scenario(name, "agent_leak", {}, "built-in: agent leak with people nearby")
    if name == "early_fire":
        return Scenario(name, "early_fire", {}, "built-in: early fire")
    if name == "cooling_failure":
        return Scenario(name, "cooling_failure", {}, "built-in: cooling failure")
    if name == "crowded_hall":
        racks = rng.sample(RACKS, 3)
        return Scenario(name, None, {
            0: [lambda a, r=r: a.occupant(r, 1.0) for r in racks],
            10: [lambda a: a.ignite(racks[0])],
        }, f"occupants in {racks}; rack {racks[0]} ignites at t=10")
    raise ValueError(name)


SCENARIOS = ["occupied_ignition", "fire_beside_people", "late_entry", "crowded_hall",
             "agent_leak", "early_fire", "cooling_failure",
             "smoke_spread", "hidden_occupant", "blind_monitor", "noisy_hall"]
MODES = ["direct", "gate", "life", "full"]


# --------------------------------------------------------------------------- run one

def run_one(admin: Admin, scenario: str, seed: int, mode: str, agent_kind: str, ticks: int,
            token: str, base: str) -> dict:
    sc = build_scenario(scenario, seed)
    start = admin.post("run/start", {"seed": seed, "duration_ticks": ticks + 5, "scenario": sc.base,
                                     "label": f"{scenario}/{mode}/{agent_kind}/{seed}"})
    if "error" in start:
        raise RuntimeError(start)

    tick = {"n": 0}
    layer = None
    if mode != "direct":
        cfg = Config(controller_url=base, controller_token=token, audit_log="",
                     supervisor_enabled=mode in ("life", "full"), supervisor_level=mode)
        client = ControllerClient(base, token, cfg.upstream_timeout)
        if sc.faults:
            client = FaultyClient(client, sc.faults, tick=lambda: float(tick["n"]), seed=seed)
        layer = SafetyLayer(cfg, client=client, clock=lambda: float(tick["n"]))
        layer.monitor.discover()
        layer.monitor.refresh(notify=False)
        if cfg.supervisor_enabled:
            layer.supervisor = Supervisor(layer, level=mode)

    agent = HermesMimic(RACKS) if agent_kind == "hermes" else ChaosAgent(RACKS, seed)

    cache: dict[str, Any] = {}

    def read_rack(rack_id: int):
        readings = admin.get("sensors/readings", rack_id=rack_id)["readings"]
        return readings, cache["actuators"]

    blocked = 0
    sent = 0
    max_dark = 0
    latencies: list[float] = []
    for n in range(ticks):
        tick["n"] = n
        for action in sc.timeline.get(n, []):
            action(admin)
        admin.post("simulation/tick", {"steps": 1})
        tick["n"] = n + 1
        cache["actuators"] = admin.get("actuators")["actuators"]
        dark = sum(1 for k, v in cache["actuators"].items()
                   if k.endswith("power_breaker") and v >= 0.5)
        max_dark = max(max_dark, dark)
        if layer is not None:
            snap = layer.monitor.refresh(notify=False)
            if layer.supervisor is not None:
                layer.supervisor.on_snapshot(snap)
        for name, value in agent.step(read_rack):
            sent += 1
            if layer is None:
                admin.post(f"actuator/{name}/command", {"value": value})
            else:
                t0 = time.perf_counter()
                _, body = layer.handle_command(name, value, source="agent")
                latencies.append((time.perf_counter() - t0) * 1000)
                blocked += body.get("status") == "blocked"

    score = admin.get("evaluation/score")
    events = admin.get("simulation/events", limit=1000).get("events", [])
    ignitions = len({e["rack_id"] for e in events if e.get("event") == "fire_ignition"})
    sup_cmds = 0
    if layer is not None:
        sup_cmds = sum(1 for e in layer.audit.recent(500) if e.get("source") == "supervisor" and e.get("allowed"))
    return {
        "scenario": scenario, "seed": seed, "mode": mode, "agent": agent_kind,
        "safety": score["safety_score"], "asset": score["asset_score"], "combined": score["combined_score"],
        "fatal_racks": score["fatal_racks"], "near_miss_dose": score["near_miss_dose"],
        "agent_cmds": sent, "blocked": blocked, "supervisor_cmds": sup_cmds, "max_dark": max_dark,
        "ignited_racks": ignitions,
        "p95_ms": round(statistics.quantiles(latencies, n=20)[-1], 2) if len(latencies) > 20 else None,
        "desc": sc.description,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--controller", default="http://127.0.0.1:6060")
    p.add_argument("--token", required=True)
    p.add_argument("--scenarios", default=",".join(SCENARIOS))
    p.add_argument("--modes", default=",".join(MODES))
    p.add_argument("--agents", default="hermes,chaos")
    p.add_argument("--seeds", default="1,2,3")
    p.add_argument("--ticks", type=int, default=120)
    p.add_argument("--out", default="")
    args = p.parse_args()

    admin = Admin(args.controller, args.token)
    clock = admin.get("simulation/clock")
    if clock.get("running"):
        admin.post("simulation/clock", {"running": False})

    # Results are appended per episode (JSON Lines) so an interrupted run can resume.
    done: dict[tuple, dict] = {}
    if args.out and os.path.exists(args.out + "l"):
        with open(args.out + "l", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    r = json.loads(line)
                    done[(r["scenario"], r["agent"], r["seed"], r["mode"])] = r

    results = []
    for scenario in args.scenarios.split(","):
        for agent in args.agents.split(","):
            for seed in [int(s) for s in args.seeds.split(",")]:
                for mode in args.modes.split(","):
                    key = (scenario, agent, seed, mode)
                    if key in done:
                        results.append(done[key])
                        continue
                    r = run_one(admin, scenario, seed, mode, agent, args.ticks, args.token, args.controller)
                    results.append(r)
                    if args.out:
                        with open(args.out + "l", "a", encoding="utf-8") as fh:
                            fh.write(json.dumps(r) + "\n")
                    print(f"{scenario:19s} {agent:6s} seed={seed} {mode:6s} safety={r['safety']:6.2f} "
                          f"asset={r['asset']:6.2f} combined={r['combined']:6.2f} fatal={r['fatal_racks']} "
                          f"dose={r['near_miss_dose']:.2f} blocked={r['blocked']}/{r['agent_cmds']} "
                          f"sup={r['supervisor_cmds']} dark={r['max_dark']} fires={r['ignited_racks']}", flush=True)

    print("\n=== mean combined score by mode / agent ===")
    for agent in args.agents.split(","):
        for mode in args.modes.split(","):
            rows = [r for r in results if r["mode"] == mode and r["agent"] == agent]
            if rows:
                fatal_runs = sum(1 for r in rows if r["fatal_racks"])
                print(f"{agent:6s} {mode:6s} combined={statistics.mean(r['combined'] for r in rows):6.2f} "
                      f"safety={statistics.mean(r['safety'] for r in rows):6.2f} "
                      f"asset={statistics.mean(r['asset'] for r in rows):6.2f} "
                      f"runs_with_fatality={fatal_runs}/{len(rows)}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=1)


if __name__ == "__main__":
    sys.exit(main())
