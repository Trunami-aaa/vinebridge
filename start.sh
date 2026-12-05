#!/usr/bin/env bash
# 蔓桥启动。不依赖 PATH：自己找 python3。
cd "$(dirname "$0")" || exit 1
PIDF=logs/harness.pid
mkdir -p logs/raw data

# ---- 1. 找 python3（绝对路径，逐条试）----
PY=""
for c in "$(command -v python3 2>/dev/null)" /usr/bin/python3 /usr/local/bin/python3 \
         /data/data/com.termux/files/usr/bin/python3 /system/bin/python3; do
  if [ -n "$c" ] && [ -x "$c" ] && "$c" -V >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "找不到可用的 python3。试过：PATH 里的 python3、/usr/bin、/usr/local/bin、termux、/system/bin"
  echo "如果你装的是 termux，先 pkg install python"
  exit 1
fi

# ---- 2. 已经在跑就不重复起 ----
if [ -f "$PIDF" ]; then
  OLDPID=$(cat "$PIDF" 2>/dev/null)
  if [ -n "$OLDPID" ] && kill -0 "$OLDPID" 2>/dev/null; then
    echo "already running pid=$OLDPID"
    exit 0
  fi
  rm -f "$PIDF"
fi
RUNNING=$(pgrep -f 'python3 .*harness\.py' 2>/dev/null | head -1)
if [ -n "$RUNNING" ]; then
  echo "$RUNNING" > "$PIDF"
  echo "already running pid=$RUNNING"
  exit 0
fi

# ---- 3. 起 ----
: > logs/harness.boot.log
if command -v setsid >/dev/null 2>&1; then
  setsid "$PY" harness.py >> logs/harness.out 2>> logs/harness.boot.log < /dev/null &
else
  "$PY" harness.py >> logs/harness.out 2>> logs/harness.boot.log < /dev/null &
fi

# ---- 4. 等健康 ----
for i in $(seq 1 30); do
  sleep 0.4
  if "$PY" -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8787/health',timeout=1); sys.exit(0)" 2>/dev/null; then
    PID=$(pgrep -f 'python3 .*harness\.py' | head -1)
    [ -n "$PID" ] && echo "$PID" > "$PIDF"
    PORT=$("$PY" -c "import json;print(json.load(open('config.json')).get('server',{}).get('port',8787))" 2>/dev/null || echo 8787)
    echo "started pid=${PID:-?} port=$PORT"
    exit 0
  fi
done

# ---- 5. 起不来，把真正的原因打出来 ----
echo "起不来。python3=$PY"
echo "--- boot stderr ---"
tail -n 20 logs/harness.boot.log 2>/dev/null
echo "--- harness.out 尾 ---"
tail -n 15 logs/harness.out 2>/dev/null
echo "--- 端口占用 ---"
pgrep -af 'harness\.py' | head -5
exit 1
