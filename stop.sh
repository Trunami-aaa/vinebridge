#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
PIDF=logs/harness.pid
if [ -f "$PIDF" ]; then
  kill "$(cat "$PIDF")" 2>/dev/null
  rm -f "$PIDF"
fi
# 只杀命令行恰好是 python3 harness.py 的进程，绝不误伤命令行里带这个字符串的脚本
for p in $(pgrep -f '^python3 harness\.py$'); do kill "$p" 2>/dev/null; done
sleep 0.3
echo stopped
