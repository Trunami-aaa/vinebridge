#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
PIDF=logs/harness.pid
mkdir -p logs/raw data
if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo "already running pid=$(cat "$PIDF")"
  exit 0
fi
if pgrep -f '^python3 harness\.py$' >/dev/null; then
  echo "already running"
  exit 0
fi
setsid nohup python3 harness.py >> logs/harness.out 2>&1 < /dev/null &
sleep 1.5
PID=$(pgrep -f '^python3 harness\.py$' | head -1)
if [ -n "$PID" ]; then
  echo "$PID" > "$PIDF"
  echo "started pid=$PID"
else
  echo "起不来，看 logs/harness.out"
  tail -n 15 logs/harness.out
  exit 1
fi
