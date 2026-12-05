#!/usr/bin/env bash
# 蔓桥停止。按 pid 文件 + 精确命令行双重兜底。
cd "$(dirname "$0")" || exit 1
PIDF=logs/harness.pid
KILLED=0

if [ -f "$PIDF" ]; then
  P=$(cat "$PIDF" 2>/dev/null)
  if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then
    kill "$P" 2>/dev/null && KILLED=1
  fi
  rm -f "$PIDF"
fi

# 兜底：只杀「命令行含 harness.py 且是 python」的进程，不误伤带这串字的脚本
for p in $(pgrep -f 'python3 .*harness\.py' 2>/dev/null); do
  kill "$p" 2>/dev/null && KILLED=1
done

# 等它真死
for i in 1 2 3 4 5 6 7 8 9 10; do
  sleep 0.2
  pgrep -f 'python3 .*harness\.py' >/dev/null 2>&1 || break
done

if [ "$KILLED" = "1" ]; then echo "stopped"; else echo "(本来就沒在跑)"; fi
