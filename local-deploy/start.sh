#!/bin/bash
# safety_layer/local-deploy/start.sh
#
# Starts the safety layer as a detached background process on this machine
# (normally the Datacenter VM, next to the controller). Mirrors the
# datacenter's own local-deploy conventions: per-run log folder, PID file,
# status.sh / stop.sh.
#
#   1. Checks that flask and requests are importable (installs only those from
#      ../requirements.txt if missing; the Datacenter VM's .venv already has both).
#   2. Runs ensure_env.py: creates .env, generates SAFETY_AGENT_TOKEN, and checks
#      the controller token can be found (by default in the datacenter's
#      local-deploy/.env, so nothing has to be copied by hand).
#   3. Starts `python3 -m safety_layer`, logs to logs/run-<timestamp>/, PID in safety.pid.
#   4. Waits for GET /health and prints what to put into the Agent VM's .env.
#
# Arguments (each overrides the same setting in .env):
#   --host <addr>              listen address (SAFETY_HOST, default 0.0.0.0)
#   --port <port>              listen port (SAFETY_PORT, default 8080)
#   --controller-url <url>     controller URL (SAFETY_CONTROLLER_URL, default http://127.2.0.0:6060)
#   --supervisor <off|life|full>
#   --log-level <DEBUG|INFO|WARN|ERROR>
#   --skip-install
#
# Examples:
#   ./start.sh
#   ./start.sh --host 10.0.0.10
#   ./start.sh --supervisor life

set -u

LOCAL_DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$LOCAL_DEPLOY_DIR")"
LOGS_DIR="$LOCAL_DEPLOY_DIR/logs"
PID_FILE="$LOCAL_DEPLOY_DIR/safety.pid"
ENV_FILE="$LOCAL_DEPLOY_DIR/.env"
PY="${PYTHON:-python3}"

step() { echo "[SAFETY] $*"; }
err()  { echo "[ERROR] $*" >&2; }

HOST_ARG=""; PORT_ARG=""; URL_ARG=""; SUP_ARG=""; LEVEL_ARG=""; SKIP_INSTALL="${SKIP_INSTALL:-0}"
while [ $# -gt 0 ]; do
    case "$1" in
        --host) HOST_ARG="${2:-}"; shift 2 ;;
        --port) PORT_ARG="${2:-}"; shift 2 ;;
        --controller-url) URL_ARG="${2:-}"; shift 2 ;;
        --supervisor) SUP_ARG="${2:-}"; shift 2 ;;
        --log-level) LEVEL_ARG="${2:-}"; shift 2 ;;
        --skip-install) SKIP_INSTALL=1; shift ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) err "Unknown argument: $1 (see --help)"; exit 1 ;;
    esac
done

# --- Dependencies ---------------------------------------------------------------
if [ "$SKIP_INSTALL" != "1" ]; then
    if ! "$PY" -c "import flask, requests" >/dev/null 2>&1; then
        step "flask/requests missing; installing from $ROOT_DIR/requirements.txt ..."
        "$PY" -m pip install -q -r "$ROOT_DIR/requirements.txt" || { err "pip install failed (no internet? activate the VM's .venv first)"; exit 1; }
    else
        step "Dependencies present (flask, requests)."
    fi
fi

# --- Configuration --------------------------------------------------------------
"$PY" "$LOCAL_DEPLOY_DIR/ensure_env.py" || exit 1
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

[ -n "$HOST_ARG" ] && export SAFETY_HOST="$HOST_ARG"
[ -n "$PORT_ARG" ] && export SAFETY_PORT="$PORT_ARG"
[ -n "$URL_ARG" ] && export SAFETY_CONTROLLER_URL="$URL_ARG"
[ -n "$LEVEL_ARG" ] && export SAFETY_LOG_LEVEL="$LEVEL_ARG"
if [ -n "$SUP_ARG" ]; then
    case "$SUP_ARG" in
        off) export SAFETY_SUPERVISOR=0 ;;
        life|full) export SAFETY_SUPERVISOR=1; export SAFETY_SUPERVISOR_LEVEL="$SUP_ARG" ;;
        *) err "--supervisor must be off, life or full"; exit 1 ;;
    esac
fi
export SAFETY_HOST="${SAFETY_HOST:-0.0.0.0}"
export SAFETY_PORT="${SAFETY_PORT:-8080}"
export SAFETY_CONTROLLER_URL="${SAFETY_CONTROLLER_URL:-http://127.2.0.0:6060}"
if [ -n "${SAFETY_CONTROLLER_ENV_FILE:-}" ]; then
    case "$SAFETY_CONTROLLER_ENV_FILE" in
        /*) ;;
        *) SAFETY_CONTROLLER_ENV_FILE="$(cd "$LOCAL_DEPLOY_DIR" && cd "$(dirname "$SAFETY_CONTROLLER_ENV_FILE")" 2>/dev/null && pwd)/$(basename "$SAFETY_CONTROLLER_ENV_FILE")" ;;
    esac
    export SAFETY_CONTROLLER_ENV_FILE
fi
export PYTHONUNBUFFERED=1

# --- Already running? -----------------------------------------------------------
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null; then
    err "Safety layer already running (PID $(cat "$PID_FILE")). Run ./stop.sh first."
    exit 1
fi
probe_host="$SAFETY_HOST"; [ "$probe_host" = "0.0.0.0" ] && probe_host="127.0.0.1"
if (exec 3<>"/dev/tcp/$probe_host/$SAFETY_PORT") 2>/dev/null; then
    err "Port $SAFETY_PORT on $probe_host is already in use. Stop that process first."
    exit 1
fi

# --- Controller reachable? (warning only) ---------------------------------------
if ! curl -s -o /dev/null --max-time 3 "$SAFETY_CONTROLLER_URL/health"; then
    echo "[WARN] Controller not reachable at $SAFETY_CONTROLLER_URL yet; the layer starts anyway and fails closed until it is."
fi

# --- Start ------------------------------------------------------------------------
RUN_NAME="run-$(date +%Y%m%d-%H%M%S)"
RUN_DIR="$LOGS_DIR/$RUN_NAME"
mkdir -p "$RUN_DIR"
echo "$RUN_NAME" >"$LOGS_DIR/.current-run"
export SAFETY_AUDIT_LOG="$RUN_DIR/safety_audit.jsonl"

step "Starting safety layer on http://$SAFETY_HOST:$SAFETY_PORT -> $SAFETY_CONTROLLER_URL"
# cd first, then background only the python process, so $! is its own PID.
(cd "$ROOT_DIR" || exit 1
 nohup "$PY" -m safety_layer >"$RUN_DIR/safety.out.log" 2>"$RUN_DIR/safety.err.log" </dev/null &
 echo $! >"$PID_FILE")

for _ in $(seq 1 20); do
    sleep 1
    if curl -s --max-time 2 "http://$probe_host:$SAFETY_PORT/health" | grep -q '"safety_layer"'; then
        HEALTH="$(curl -s --max-time 2 "http://$probe_host:$SAFETY_PORT/health")"
        echo ""
        step "================ Running ================"
        step "PID:        $(cat "$PID_FILE")"
        step "Listening:  http://$SAFETY_HOST:$SAFETY_PORT   health: $HEALTH"
        step "Controller: $SAFETY_CONTROLLER_URL"
        step "Supervisor: ${SAFETY_SUPERVISOR_LEVEL:-full} (SAFETY_SUPERVISOR=${SAFETY_SUPERVISOR:-1})"
        step "Audit log:  $SAFETY_AUDIT_LOG"
        step "Dashboard:  http://$probe_host:$SAFETY_PORT/dashboard  (token: SAFETY_AGENT_TOKEN)"
        step "Logs:       $RUN_DIR"
        step ""
        step "On the Agent VM, set in agent_hermes/local-deploy/.env:"
        step "  AGENT_BASE_URL=http://<this-vm-shared-address>:$SAFETY_PORT"
        step "  AGENT_TOKEN=<SAFETY_AGENT_TOKEN from $ENV_FILE>   (grep SAFETY_AGENT_TOKEN $ENV_FILE)"
        step "Status: ./status.sh    Stop: ./stop.sh"
        exit 0
    fi
    if ! kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        err "Safety layer exited during startup. See $RUN_DIR/safety.err.log:"
        tail -n 20 "$RUN_DIR/safety.err.log" >&2
        rm -f "$PID_FILE"
        exit 1
    fi
done
err "Safety layer did not answer /health within 20s. See $RUN_DIR/safety.err.log"
exit 1
