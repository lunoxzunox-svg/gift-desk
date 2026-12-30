#!/bin/sh
# GiftDesk supervisor for the Fly Sprite: restart on crash, backoff,
# health check, clean stop. No installs, POSIX sh only.
#
#   ./run.sh                 run server.py, restart if it dies
#   PORT=8080 ./run.sh       choose the port (default 8080)
#
# Env:
#   GIFTDESK_CMD             command to supervise (default: python3 server.py)
#   GIFTDESK_MAX_RESTARTS    stop after N restarts (default 0 = forever;
#                            set small values in tests)
#   GIFTDESK_RESTART_DELAY   first backoff seconds (default 2, doubles to 60)
#   GIFTDESK_HEALTH_URL      if set, curl it after start (best effort)
set -u
cd "$(dirname "$0")"
PORT="${PORT:-8080}"
export PORT
CMD="${GIFTDESK_CMD:-python3 server.py}"
MAX="${GIFTDESK_MAX_RESTARTS:-0}"
DELAY="${GIFTDESK_RESTART_DELAY:-2}"
LOG="${GIFTDESK_LOG:-server.log}"
child=""
stop=0
trap 'stop=1; [ -n "$child" ] && kill "$child" 2>/dev/null; exit 0' INT TERM

restarts=0
while [ "$stop" -eq 0 ]; do
  echo "[run.sh] starting: $CMD (port $PORT, restart $restarts)" >>"$LOG"
  # shellcheck disable=SC2086
  $CMD >>"$LOG" 2>&1 &
  child=$!
  echo "$child" > .giftdesk.pid
  if [ -n "${GIFTDESK_HEALTH_URL:-}" ]; then
    ( sleep 2; curl -fsS "$GIFTDESK_HEALTH_URL" >>"$LOG" 2>&1 \
        && echo "[run.sh] health ok" >>"$LOG" \
        || echo "[run.sh] health check failed (server may still be starting)" >>"$LOG" ) &
  fi
  wait "$child"
  code=$?
  child=""
  [ "$stop" -eq 1 ] && break
  restarts=$((restarts + 1))
  echo "[run.sh] exited code $code; restart $restarts in ${DELAY}s" >>"$LOG"
  if [ "$MAX" -gt 0 ] && [ "$restarts" -gt "$MAX" ]; then
    echo "[run.sh] max restarts ($MAX) reached; giving up" >>"$LOG"
    exit "$code"
  fi
  sleep "$DELAY"
  DELAY=$((DELAY * 2))
  [ "$DELAY" -gt 60 ] && DELAY=60
done
