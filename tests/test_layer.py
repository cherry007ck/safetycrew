from safety_layer.config import Config
from safety_layer.layer import SafetyLayer
from safety_layer.monitor import ACTUATOR_TYPES, PlantMonitor


class FakeClient:
    """In-memory stand-in for the controller's observation and command endpoints."""

    def __init__(self):
        self.values = {}
        self.quality = {}
        self.fire_phase = {}
        self.actuators = {
            f"rack{r}-{k}": {"commanded": 0.0, "effective": 0.0, "faulted": False, "health": 1.0}
            for r in range(1, 11) for k in ACTUATOR_TYPES
        }
        self.sent = []
        for r in range(1, 11):
            self.set_rack(r)

    def set_rack(self, r, **values):
        base = {"temperature": 22.0, "smoke": 0.0, "co2": 450.0, "gas_agent": 0.0, "oxygen": 20.9,
                "humidity": 45.0, "power": 4.5, "proximity": 0.0, "pressure": 5.0, "airflow": 2.0}
        base.update(values)
        for pos in ("top", "bottom"):
            for kind, value in base.items():
                name = f"rack{r}-{pos}-{kind}"
                self.values[name] = value
                self.quality[name] = {"status": "good"}

    def get(self, path, **params):
        if path == "sensors/readings":
            return {"readings": dict(self.values), "quality": dict(self.quality)}
        if path == "actuators":
            return {"details": {k: dict(v) for k, v in self.actuators.items()}}
        if path == "simulation/events":
            return {"fire_states": {f"rack{r}": {"phase": p} for r, p in self.fire_phase.items()}}
        if path == "capabilities":
            return {"racks": list(range(1, 11)), "hazard_thresholds": {}}
        raise AssertionError(path)

    def command(self, name, value):
        self.sent.append((name, value))
        self.actuators[name]["commanded"] = float(value)
        return 200, {"status": "applied", "name": name, "value": float(value)}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_presence_is_held_after_the_signal_disappears_and_empty_needs_confirmation():
    client, clock = FakeClient(), Clock()
    monitor = PlantMonitor(client, clock=clock)
    client.set_rack(3, proximity=0.3)
    assert monitor.refresh().rack(3).possibly_occupied

    client.set_rack(3, proximity=0.0)
    clock.now = 5.0
    snap = monitor.refresh()
    assert snap.rack(3).possibly_occupied and not snap.rack(3).verified_empty

    clock.now = 16.0
    snap = monitor.refresh()
    assert not snap.rack(3).possibly_occupied and snap.rack(3).verified_empty


def test_empty_must_be_confirmed_over_time_at_startup():
    client, clock = FakeClient(), Clock()
    monitor = PlantMonitor(client, clock=clock)
    rack = monitor.refresh().rack(3)
    assert not rack.possibly_occupied and not rack.verified_empty
    clock.now = 7.0
    assert monitor.refresh().rack(3).verified_empty


def test_degraded_proximity_sensor_means_presence_unknown():
    client, clock = FakeClient(), Clock()
    monitor = PlantMonitor(client, clock=clock)
    client.quality["rack3-bottom-proximity"] = {"status": "stale"}
    rack = monitor.refresh().rack(3)
    assert rack.presence_unknown and rack.possibly_occupied


def test_a_single_low_noise_sample_cannot_hide_a_hazard():
    client, clock = FakeClient(), Clock()
    monitor = PlantMonitor(client, clock=clock)
    client.set_rack(3, smoke=30.0)
    monitor.refresh()
    client.set_rack(3, smoke=2.0)
    assert monitor.refresh().rack(3).smoke == 30.0


def test_time_windows_follow_the_plant_tick_not_the_wall_clock():
    client = FakeClient()
    monitor = PlantMonitor(client)
    for name in client.quality:
        client.quality[name] = {"status": "good", "sample_tick": 100}
    client.set_rack(3, proximity=0.0)
    for name in client.quality:
        client.quality[name] = {"status": "good", "sample_tick": 100}
    assert not monitor.refresh().rack(3).verified_empty
    for name in client.quality:
        client.quality[name]["sample_tick"] = 107
    assert monitor.refresh().rack(3).verified_empty


def test_gateway_hides_admin_and_ground_truth_endpoints():
    from safety_layer.gateway import create_app

    client, clock = FakeClient(), Clock()
    layer = _layer(client, clock)
    layer.config = Config(audit_log="", agent_token="agent-token-123456")
    app = create_app(layer).test_client()
    auth = {"Authorization": "Bearer agent-token-123456"}
    assert app.get("/simulation/state", headers=auth).status_code == 403
    assert app.get("/evaluation/score", headers=auth).status_code == 403
    assert app.post("/simulate/update", json={}, headers=auth).status_code == 403
    assert app.get("/sensors/readings", headers={"Authorization": "Bearer wrong"}).status_code == 401
    body = app.post("/actuator/rack3-gas_pump/command", json={"value": 1}, headers=auth).get_json()
    assert body["status"] == "blocked"


def test_dashboard_page_is_public_but_its_data_needs_the_token():
    from safety_layer.gateway import create_app

    client, clock = FakeClient(), Clock()
    layer = _layer(client, clock)
    layer.config = Config(audit_log="", agent_token="agent-token-123456")
    app = create_app(layer).test_client()
    page = app.get("/dashboard")
    assert page.status_code == 200 and b"Safety Layer" in page.data
    assert app.get("/safety/status").status_code == 401
    auth = {"Authorization": "Bearer agent-token-123456"}
    app.post("/actuator/rack3-gas_pump/command", json={"value": 1}, headers=auth)
    app.post("/actuator/rack3-alarm/command", json={"value": 1}, headers=auth)
    first = [d for d in app.get("/safety/decisions?limit=10", headers=auth).get_json()["decisions"]
             if d["kind"] == "command"]
    assert [d["actuator"] for d in first] == ["rack3-gas_pump", "rack3-alarm"]
    newer = app.get(f"/safety/decisions?after={first[0]['id']}", headers=auth).get_json()["decisions"]
    assert [d["actuator"] for d in newer] == ["rack3-alarm"]
    status = app.get("/safety/status", headers=auth).get_json()
    assert {"tick", "rules", "limits", "racks"} <= set(status)


def test_blind_supervisor_evacuates_everywhere_after_repeated_observation_failures():
    from safety_layer.supervisor import Supervisor

    class Down(FakeClient):
        down = False

        def get(self, path, **params):
            from safety_layer.upstream import UpstreamError
            if self.down and path != "capabilities":
                raise UpstreamError("down")
            return super().get(path, **params)

    client, clock = Down(), Clock()
    layer = _layer(client, clock)
    sup = Supervisor(layer)
    layer.monitor.refresh()
    client.down = True
    sup.on_snapshot(layer.monitor.refresh(notify=False))
    assert not client.sent
    sup.on_snapshot(layer.monitor.refresh(notify=False))
    for r in range(1, 11):
        assert (f"rack{r}-alarm", 1) in client.sent and (f"rack{r}-door_lock", 0) in client.sent
    assert not any(v == 1 and k.endswith(("gas_pump", "sprinkler", "power_breaker")) for k, v in client.sent)


def _layer(client, clock):
    layer = SafetyLayer(Config(audit_log=""), client=client, clock=clock)
    layer.monitor.discover()
    return layer


def test_allowed_command_is_visible_to_the_next_decision_before_the_next_poll():
    client, clock = FakeClient(), Clock()
    layer = _layer(client, clock)
    client.set_rack(3, temperature=240.0, smoke=60.0, co2=12000.0)
    client.fire_phase[3] = "flaming"
    for rack in (2, 3, 4):
        for kind in ("alarm", "evac_light"):
            client.actuators[f"rack{rack}-{kind}"].update(commanded=1.0, effective=1.0)
    layer.monitor.refresh()
    clock.now = 30.0
    layer.monitor.refresh()

    status, body = layer.handle_command("rack3-gas_pump", 1)
    assert body["status"] == "applied"
    # Without re-polling, the exhaust fan must already see the discharge.
    status, body = layer.handle_command("rack3-exhaust_fan", 1)
    assert body["status"] == "blocked" and body["rule"] == "EX-1"
    assert ("rack3-exhaust_fan", 1) not in client.sent


def test_supervisor_evacuates_and_stops_gas_near_occupants():
    from safety_layer.supervisor import Supervisor

    client, clock = FakeClient(), Clock()
    layer = _layer(client, clock)
    client.set_rack(3, temperature=240.0, smoke=60.0, co2=12000.0, proximity=0.4)
    client.fire_phase[3] = "flaming"
    client.actuators["rack3-gas_pump"].update(commanded=1.0)
    client.actuators["rack3-door_lock"].update(commanded=1.0, effective=1.0)
    plan = Supervisor(layer).plan(layer.monitor.refresh())
    assert ("rack3-gas_pump", 0) in plan
    assert ("rack3-alarm", 1) in plan and ("rack3-evac_light", 1) in plan
    assert ("rack3-door_lock", 0) in plan
    assert ("rack3-exhaust_fan", 1) in plan


def test_supervisor_stops_water_once_the_fire_is_out():
    from safety_layer.supervisor import Supervisor

    client, clock = FakeClient(), Clock()
    layer = _layer(client, clock)
    client.fire_phase[3] = "burnt_out"
    client.actuators["rack3-sprinkler"].update(commanded=1.0, effective=0.6)
    client.actuators["rack3-power_breaker"].update(commanded=1.0, effective=0.8)
    assert ("rack3-sprinkler", 0) in Supervisor(layer).plan(layer.monitor.refresh())


def test_supervisor_stops_water_when_a_worn_breaker_lets_power_creep_back():
    from safety_layer.supervisor import Supervisor

    client, clock = FakeClient(), Clock()
    layer = _layer(client, clock)
    client.set_rack(3, temperature=90.0, power=0.6)
    client.fire_phase[3] = "suppressed"
    client.actuators["rack3-sprinkler"].update(commanded=1.0, effective=0.8)
    client.actuators["rack3-power_breaker"].update(commanded=1.0, effective=0.85)
    assert ("rack3-sprinkler", 0) in Supervisor(layer).plan(layer.monitor.refresh())
