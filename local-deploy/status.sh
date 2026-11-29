#!/bin/bash
# safety_layer/local-deploy/status.sh -- process, health, controller reachability,
# decision counters and the current run's log files. Makes no changes.

set -u
LOCAL_DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$LOCAL_DEPLOY_DIR/safety.pid"
ENV_FILE="$LOCAL_DEPLOY_DIR/.env"
LOGS_DIR="$LOCAL_DEPLOY_DIR/logs"

if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
HOST="${SAFETY_HOST:-0.0.0.0}"; [ "$HOST" = "0.0.0.0" ] && HOST="127.0.0.1"
PORT="${SAFETY_PORT:-8080}"
CTRL="${SAFETY_CONTROLLER_URL:-http://127.2.0.0:6060}"

if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
    echo "[SAFETY] Process: running (PID $(cat "$PID_FILE"))"
else
    echo "[SAFETY] Process: NOT running"
fi
echo "[SAFETY] Health:     $(curl -s --max-time 2 "http://$HOST:$PORT/health" || echo 'no answer')"
echo "[SAFETY] Controller: $(curl -s --max-time 2 "$CTRL/health" || echo "no answer from $CTRL")"
if [ -n "${SAFETY_AGENT_TOKEN:-}" ]; then
    curl -s --max-time 3 -H "Authorization: Bearer $SAFETY_AGENT_TOKEN" "http://$HOST:$PORT/safety/status" \
        | python3 -c 'import json,sys; s=json.load(sys.stdin); print("[SAFETY] Decisions:", s["counters"], " supervisor:", s["supervisor"], " snapshot_age:", round(s["snapshot_age"] or -1, 2))' 2>/dev/null \
        || echo "[SAFETY] Decisions: unavailable"
fi
if [ -f "$LOGS_DIR/.current-run" ]; then
    RUN_DIR="$LOGS_DIR/$(cat "$LOGS_DIR/.current-run")"
    echo "[SAFETY] Current run logs: $RUN_DIR"
    ls -la "$RUN_DIR" 2>/dev/null | tail -n +2
fi
