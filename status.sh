#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
echo "--- pid ---"
pgrep -af "python3 harness.py" || echo "(没在跑)"
echo "--- health ---"
python3 - <<'PY'
import urllib.request
try:
    print(urllib.request.urlopen("http://127.0.0.1:8787/health", timeout=3).read().decode())
except Exception as e:
    print("down:", e)
PY
echo "--- 最近 8 条 trace ---"
tail -n 8 logs/trace-$(date +%Y%m%d).jsonl 2>/dev/null | cut -c1-240 || echo "(今天还没有)"