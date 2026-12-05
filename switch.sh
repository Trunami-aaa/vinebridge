#!/usr/bin/env bash
# 用法: bash switch.sh work | alice
#   work  —— 干活档：四段全跑，校开着（去 AI 腔）
#   alice —— 对话档：校关掉（她自己的文体比梳子严格），只留井
cd "$(dirname "$0")" || exit 1
case "$1" in
  work)  SRC=config.work.json ;;
  alice) SRC=config.alice.json ;;
  *) echo "用法: bash switch.sh work|alice"; exit 1 ;;
esac
if [ ! -f "$SRC" ]; then
  echo "缺 $SRC"
  exit 1
fi
cp "$SRC" config.json
echo "已切到 $1（$SRC -> config.json）"

python3 - <<'PY'
import json, urllib.request
try:
    req = urllib.request.Request(
        "http://127.0.0.1:8787/_harness/reload", data=b"{}",
        headers={"Content-Type": "application/json"}, method="POST")
    print("reload:", urllib.request.urlopen(req, timeout=8).read().decode())
except Exception as e:
    print("reload 没成功（服务可能没在跑）:", e)
c = json.load(open("config.json", encoding="utf-8"))
print("critic.enabled =", c["critic"]["enabled"], "| plugins =", c["plugins"])
PY