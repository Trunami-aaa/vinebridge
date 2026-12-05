#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bootcheck — 重启后自检：state / ui / skill 列表 / 根段是否带上要旨"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8787"
out = []


def get(p, timeout=4):
    return urllib.request.urlopen(BASE + p, timeout=timeout)


last = None
for _ in range(25):
    try:
        st = json.loads(get("/_harness/state").read().decode("utf-8"))
        break
    except Exception as e:
        last = e
        time.sleep(1)
else:
    print("FAIL: state 打不开 ->", last)
    raise SystemExit(1)

print("STATE OK")
print("  name   :", st.get("name"))
print("  mode   :", st.get("mode"))
print("  critic :", st.get("critic_enabled"))
print("  skills :", [(s["name"], s["enabled"], s["min_chars"]) for s in st.get("skills", [])])
print("  states :", st.get("skill_states"))

try:
    r = get("/_harness/ui", timeout=6)
    body = r.read()
    print("UI     :", r.status, len(body), "bytes",
          "| doctype ok:", body.lstrip().lower().startswith(b"<!doctype"))
except Exception as e:
    print("UI FAIL:", e)

# 试梳（不花审查模型的钱：只测代码层筛）
try:
    req = urllib.request.Request(
        BASE + "/_harness/skill/test",
        data=json.dumps({"text": "这是一段短话。"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    res = json.loads(urllib.request.urlopen(req, timeout=10).read().decode())
    print("TEST   : selected=", res.get("selected"), "| note=", res.get("note"))
except Exception as e:
    print("TEST FAIL:", e)
