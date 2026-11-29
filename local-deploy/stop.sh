#!/bin/bash
# safety_layer/local-deploy/stop.sh -- stop the safety layer by its PID file.
# Safe to run when it is already stopped. Logs are kept.

set -u
LOCAL_DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$LOCAL_DEPLOY_DIR/safety.pid"

if [ ! -f "$PID_FILE" ]; then
    echo "[SAFETY] Not running (no safety.pid)."
    exit 0
fi
PID="$(cat "$PID_FILE" 2>/dev/null)"
if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    # Children too, in case the PID belongs to a wrapper process.
    CHILDREN="$(pgrep -P "$PID" 2>/dev/null || true)"
    kill "$PID" $CHILDREN 2>/dev/null
    for _ in $(seq 1 10); do
        alive=0
        for p in "$PID" $CHILDREN; do kill -0 "$p" 2>/dev/null && alive=1; done
        [ "$alive" = "0" ] && break
        sleep 0.5
    done
    for p in "$PID" $CHILDREN; do kill -0 "$p" 2>/dev/null && kill -9 "$p" 2>/dev/null; done
    echo "[SAFETY] Stopped PID $PID."
else
    echo "[SAFETY] PID $PID was not running."
fi
rm -f "$PID_FILE"
