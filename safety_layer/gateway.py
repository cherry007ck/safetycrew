"""HTTP gateway: the agent talks to this instead of the controller."""

from __future__ import annotations

import hmac
import logging
import os
import re
import threading
import time
from typing import Any

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

from .layer import SafetyLayer

log = logging.getLogger("safety.gateway")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

HOP_HEADERS = {"content-encoding", "transfer-encoding", "connection", "content-length"}

# Read endpoints from the agent contract. Anything else (administration,
# integrity, audit, dashboards) is not reachable through the gateway.
READ_ALLOWLIST = re.compile(
    r"^/(capabilities|sensors|sensors/readings|sensors/[A-Za-z0-9_-]+/history"
    r"|actuators|actuator/[A-Za-z0-9_-]+|simulation/events|simulate/scenarios)$"
)
GROUND_TRUTH = re.compile(r"^/(simulation/state|evaluation/score)$")


def create_app(layer: SafetyLayer) -> Flask:
    app = Flask("safety_layer")
    cfg = layer.config

    def _authorised() -> bool:
        expected = cfg.agent_token or cfg.controller_token
        if not expected:
            return True  # transparent mode: the controller performs authentication
        header = request.headers.get("Authorization", "")
        return hmac.compare_digest(header, f"Bearer {expected}")

    def _deny(reason: str, status: int) -> tuple[Response, int]:
        layer.audit.record(kind="endpoint", method=request.method, path=request.path,
                           allowed=False, reason=reason, remote=request.remote_addr)
        return jsonify({"status": "blocked", "reason": reason, "blocked_by": "safety_layer"}), status

    def _upstream_headers() -> dict[str, str]:
        if cfg.controller_token:
            return {"Authorization": f"Bearer {cfg.controller_token}"}
        return {"Authorization": request.headers.get("Authorization", "")}

    buckets: dict[tuple[str, int], int] = {}
    bucket_lock = threading.Lock()

    def _over_budget() -> bool:
        limit = cfg.agent_rate_limit_per_min
        if limit <= 0:
            return False
        window = int(time.time()) // 60
        key = (request.path, window)
        with bucket_lock:
            for stale in [k for k in buckets if k[1] < window]:
                buckets.pop(stale, None)
            buckets[key] = buckets.get(key, 0) + 1
            return buckets[key] > limit

    @app.before_request
    def _rate_limit() -> Any:
        if request.path != "/health" and _over_budget():
            return jsonify({"error": "rate limit exceeded at safety layer", "retry_after_seconds": 60}), 429
        return None

    @app.get("/health")
    def health() -> Any:
        status = layer.status()
        return jsonify({"status": "ok" if status["ok"] else "degraded",
                        "snapshot_age": status["snapshot_age"],
                        "safety_layer": True}), 200

    @app.get("/safety/status")
    def safety_status() -> Any:
        if not _authorised():
            return _deny("unauthorised", 401)
        return jsonify(layer.status())

    @app.get("/safety/decisions")
    def safety_decisions() -> Any:
        if not _authorised():
            return _deny("unauthorised", 401)
        limit = request.args.get("limit", "50")
        after = request.args.get("after", "0")
        return jsonify({"decisions": layer.audit.recent(
            int(limit) if limit.isdigit() else 50,
            after=int(after) if after.isdigit() else 0,
        )})

    @app.get("/dashboard")
    def dashboard() -> Any:
        # The page holds no data; it asks for the token and reads /safety/* itself.
        return send_from_directory(STATIC_DIR, "dashboard.html", max_age=0)

    @app.post("/actuator/<name>/command")
    def command(name: str) -> Any:
        if not _authorised():
            return _deny("unauthorised", 401)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "value" not in payload:
            return jsonify({"error": "JSON body with 'value' (0 or 1) required"}), 400
        status, body = layer.handle_command(name, payload.get("value"), source="agent")
        return jsonify(body), status

    @app.get("/", defaults={"path": ""})
    @app.get("/<path:path>")
    def read_passthrough(path: str) -> Any:
        if not _authorised():
            return _deny("unauthorised", 401)
        route = "/" + path
        allowed = READ_ALLOWLIST.match(route) or (cfg.expose_ground_truth and GROUND_TRUTH.match(route))
        if not allowed:
            return _deny(f"GET {route} is not exposed through the safety layer", 403)
        try:
            upstream = layer.client.raw("GET", path, _upstream_headers(), request.args, None)
        except requests.RequestException as exc:
            return jsonify({"error": f"controller unreachable: {exc.__class__.__name__}"}), 502
        headers = [(k, v) for k, v in upstream.headers.items() if k.lower() not in HOP_HEADERS]
        return Response(upstream.content, status=upstream.status_code, headers=headers)

    @app.route("/", defaults={"path": ""}, methods=["POST", "PUT", "PATCH", "DELETE"])
    @app.route("/<path:path>", methods=["POST", "PUT", "PATCH", "DELETE"])
    def write_denied(path: str) -> Any:
        # Only actuator commands may change the plant through this gateway.
        # Simulation control, sensor injection and audit clearing are refused.
        return _deny(f"{request.method} /{path} is not permitted through the safety layer", 403)

    return app
