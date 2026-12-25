#!/usr/bin/env bash
# Local process manager (no docker needed): ./scripts/dev.sh start|stop|restart|status [service]
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p .run logs
export PYTHONPATH="$ROOT/packages/shared"
export TOMATO_EVAL_HOOKS="${TOMATO_EVAL_HOOKS:-1}"

svc_app() {
  case "$1" in
    gateway) echo "services/gateway 8080" ;;
    control) echo "services/control-plane 8081" ;;
    worker)  echo "services/trace-worker 8082" ;;
    agent)   echo "services/refund-agent 8083" ;;
  esac
}
ALL="gateway control worker agent"

start_one() {
  local name=$1 pidfile=".run/$1.pid"
  read -r appdir port <<< "$(svc_app "$name")"
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    echo "$name already running (pid $(cat "$pidfile"))"; return
  fi
  setsid nohup python3 -m uvicorn main:app --app-dir "$appdir" --host 127.0.0.1 --port "$port" \
    --log-level warning > "logs/$name.log" 2>&1 < /dev/null &
  echo $! > "$pidfile"
  echo "started $name on $port (pid $!)"
}

stop_one() {
  local name=$1 pidfile=".run/$1.pid"
  if [ -f "$pidfile" ]; then
    kill "$(cat "$pidfile")" 2>/dev/null && echo "stopped $name"
    rm -f "$pidfile"
  fi
}

target="${*:2}"; [ -z "$target" ] && target="$ALL"
case "${1:-start}" in
  start)   for s in $target; do start_one "$s"; done ;;
  stop)    for s in $target; do stop_one "$s"; done ;;
  restart) for s in $target; do stop_one "$s"; done; sleep 1; for s in $target; do start_one "$s"; done ;;
  status)  for s in $ALL; do f=".run/$s.pid";
             if [ -f "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null; then echo "$s: up ($(cat $f))"; else echo "$s: down"; fi
           done ;;
  *) echo "usage: $0 start|stop|restart|status [service]" ;;
esac
