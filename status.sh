#!/usr/bin/env bash
# 蔓桥状态。不依赖 PATH。
cd "$(dirname "$0")" || exit 1

PY=""
for c in "$(command -v python3 2>/dev/null)" /usr/bin/python3 /usr/local/bin/python3 \
         /data/data/com.termux/files/usr/bin/python3 /system/bin/python3; do
  if [ -n "$c" ] && [ -x "$c" ] && "$c" -V >/dev/null 2>&1; then PY="$c"; break; fi
done
PY="${PY:-python3}"

PORT=$("$PY" -c "import json;print(json.load(open('config.json')).get('server',{}).get('port',8787))" 2>/dev/null || echo 8787)

echo "--- python ---"
echo "$PY"
echo "--- pid ---"
pgrep -af 'python3 .*harness\.py' || echo "(没在跑)"
echo "--- health (port $PORT) ---"
"$PY" - "$PORT" <<'PY'
import sys, urllib.request
port = sys.argv[1] if len(sys.argv) > 1 else '8787'
try:
    print(urllib.request.urlopen("http://127.0.0.1:%s/health" % port, timeout=3).read().decode())
except Exception as e:
    print("down:", e)
PY
echo "--- 最近 8 条 trace ---"
tail -n 8 "logs/trace-$(date +%Y%m%d).jsonl" 2>/dev/null | cut -c1-240 || echo "(今天还没有)"