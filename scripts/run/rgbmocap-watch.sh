#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
ROOT="$(cd "$(dirname "$SCRIPT_PATH")/../.." && pwd)"
WATCH_DIR="${WATCH_DIR:-$HOME/.rgbmocap-web/watch}"
PID_FILE="$WATCH_DIR/watch.pid"
LOG_FILE="$WATCH_DIR/watch.log"
PYTHON_BIN="${PYTHON_BIN:-python3}"
QUEUE_SCRIPT="$ROOT/tools/watch_queue.py"

usage() {
    cat <<'EOF'
Usage: scripts/run/rgbmocap-watch.sh <command> [watch_queue.py flags...]

Commands:
  start [flags...]   Start watch queue daemon in the background.
  stop               Stop the running watch queue daemon cleanly (SIGTERM).
  status             Show daemon status and PID/log paths.
  once [flags...]    Process all currently settled inbox videos once and exit.
  logs [lines]       Print tail of the daemon log (default: 50 lines).
  --help, -h, help   Show this help message.

Environment variables:
  WATCH_DIR            State/PID/log directory (default: $HOME/.rgbmocap-web/watch).
  RGB_MOCAP_DATA       Data root containing uploads/inbox, exports/batch, cache/.
  WATCH_WEBHOOK_URL    Optional webhook URL forwarded to watch_queue.py.
  WATCH_WEBHOOK_FORMAT Webhook format: generic | discord | slack | feishu.
  PYTHON_BIN           Python interpreter to run watch_queue.py (default: python3).

Examples:
  ./scripts/run/rgbmocap-watch.sh start --model flowhmr --correct-contacts --export-bvh
  ./scripts/run/rgbmocap-watch.sh once --settle-seconds 0 --model gvhmr
  ./scripts/run/rgbmocap-watch.sh status
  ./scripts/run/rgbmocap-watch.sh logs 100
  ./scripts/run/rgbmocap-watch.sh stop
EOF
}

is_running() {
    if [ ! -f "$PID_FILE" ]; then
        return 1
    fi
    local pid
    pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
    case "$pid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    if kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    return 1
}

read_pid() {
    tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true
}

cmd_start() {
    if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
        echo "[rgbmocap-watch] Error: Python interpreter not found: $PYTHON_BIN" >&2
        exit 1
    fi
    if [ ! -f "$QUEUE_SCRIPT" ]; then
        echo "[rgbmocap-watch] Error: Queue script not found: $QUEUE_SCRIPT" >&2
        exit 1
    fi
    mkdir -p "$WATCH_DIR"
    if is_running; then
        local pid
        pid="$(read_pid)"
        echo "[rgbmocap-watch] Already running (PID $pid, log=$LOG_FILE)."
        return 0
    fi
    rm -f "$PID_FILE"
    nohup "$PYTHON_BIN" -X utf8 "$QUEUE_SCRIPT" "$@" </dev/null >>"$LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" > "$PID_FILE"
    sleep 0.25
    if ! kill -0 "$pid" 2>/dev/null; then
        rm -f "$PID_FILE"
        echo "[rgbmocap-watch] Error: daemon exited immediately. Recent log:" >&2
        tail -n 30 "$LOG_FILE" >&2 || true
        exit 1
    fi
    echo "[rgbmocap-watch] Started (PID $pid, log=$LOG_FILE)."
}

cmd_stop() {
    if ! [ -f "$PID_FILE" ]; then
        echo "[rgbmocap-watch] Not running (no PID file at $PID_FILE)."
        return 0
    fi
    local pid
    pid="$(read_pid)"
    if ! is_running; then
        rm -f "$PID_FILE"
        echo "[rgbmocap-watch] Cleaned up stale PID file (PID ${pid:-unknown})."
        return 0
    fi
    kill -TERM "$pid" 2>/dev/null || true
    local i
    for i in $(seq 1 40); do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PID_FILE"
            echo "[rgbmocap-watch] Stopped (PID $pid)."
            return 0
        fi
        sleep 0.25
    done
    kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    echo "[rgbmocap-watch] Force-stopped (PID $pid)."
}

cmd_status() {
    if is_running; then
        local pid
        pid="$(read_pid)"
        echo "[rgbmocap-watch] Running (PID $pid)"
        echo "  PID file: $PID_FILE"
        echo "  Log file: $LOG_FILE"
        return 0
    fi
    echo "[rgbmocap-watch] Stopped"
    echo "  Watch dir: $WATCH_DIR"
    return 1
}

cmd_once() {
    if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
        echo "[rgbmocap-watch] Error: Python interpreter not found: $PYTHON_BIN" >&2
        exit 1
    fi
    exec "$PYTHON_BIN" -X utf8 "$QUEUE_SCRIPT" --once "$@"
}

cmd_logs() {
    local lines="${1:-50}"
    if [ ! -f "$LOG_FILE" ]; then
        echo "[rgbmocap-watch] No log file yet at $LOG_FILE."
        return 0
    fi
    tail -n "$lines" "$LOG_FILE"
}

if [ "$#" -eq 0 ]; then
    usage
    exit 1
fi

action="$1"
shift

case "$action" in
    start) cmd_start "$@" ;;
    stop) cmd_stop ;;
    status) cmd_status ;;
    once) cmd_once "$@" ;;
    logs) cmd_logs "${1:-50}" ;;
    --help|-h|help) usage ;;
    *)
        echo "[rgbmocap-watch] Error: Unknown command '$action'." >&2
        usage >&2
        exit 1
        ;;
esac
