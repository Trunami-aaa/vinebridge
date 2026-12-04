#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""longterm.py — 从炉忆库生成「长期记忆前缀」，供 harness 常驻在 system 段。

要点：
1. 只读打开（mode=ro），不会碰 WAL，不会和 mem.py 抢锁。
2. salience 最高的一批里混着分词残渣（HTML 实体、表格分隔线、单字符），
   所以先过一遍质量筛，再按 kind 权重排序 —— 这一层不做，长期记忆就是垃圾场。
3. 输出带 content-hash 版本号：内容不变 ⇒ 前缀字节不变 ⇒ 缓存一直命中。
"""
import hashlib
import json
import os
import re
import sqlite3
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("LUYI_DB") or os.path.join(HERE, "..", "memanvil", "mem.db")
CACHE = os.path.join(HERE, "logs", "longterm.cache.json")

KIND_ZH = {
    "pref": "偏好",
    "decision": "决定",
    "issue": "问题",
    "fact": "事实",
    "hypothesis": "猜测",
}
KIND_ORDER = {"pref": 0, "decision": 1, "issue": 2, "hypothesis": 3, "fact": 4}

_JUNK = ("&quot", "&lt", "&gt", "&amp", "&#", "\\u", "|\t", "<param", "```")
_PUNCT_ONLY = re.compile(r"^[\W_]+$", re.UNICODE)


def _clean(text):
    t = (text or "").strip()
    if len(t) < 12:
        return None
    if any(j in t for j in _JUNK):
        return None
    if _PUNCT_ONLY.match(t):
        return None
    if t.count("|") > 3:
        return None
    if t.count("-") > 12:
        return None
    # 控制字符
    if any(ord(c) < 9 for c in t):
        return None
    t = re.sub(r"\s+", " ", t)
    if len(t) > 180:
        t = t[:177] + "…"
    return t


def build(limit=60, max_chars=2600, kinds_exclude=("note",), ttl=600, force=False,
          essences=None, pins=None, mutes=None):
    """返回 (text, meta)。text 稳定：同样的库 ⇒ 同样的字节。"""
    essence_block = ""
    if essences:
        essence_block = ("\n\n【本相要旨 · 每一轮都在】\n" +
                         "\n".join("- " + e for e in essences if e))
    pins = pins or []
    if len(pins) > 30:          # 根段只背得动这么多，多的从最早开始掉
        pins = pins[-30:]
    mutes = set(str(x) for x in (mutes or []))
    pin_block = "\n".join("- (钉) " + str(x.get("text") or "") for x in pins if x.get("text"))
    stamp = hashlib.sha1(
        ("%s|%s|%s|%s|%s|%s" % (limit, max_chars, ",".join(kinds_exclude),
                                essence_block, pin_block,
                                ",".join(sorted(mutes)))).encode()
    ).hexdigest()[:8]

    if not force and os.path.exists(CACHE):
        try:
            with open(CACHE, "r", encoding="utf-8") as f:
                c = json.load(f)
            if c.get("stamp") == stamp and time.time() - c.get("built_at", 0) < ttl:
                return c["text"], c
        except Exception:
            pass

    rows = []
    if os.path.exists(DB):
        try:
            con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=5)
            cur = con.execute(
                "SELECT id, kind, text, salience FROM nodes"
                " WHERE IFNULL(arch,0)=0 AND length(text) >= 12"
                " ORDER BY salience DESC, id DESC LIMIT ?",
                (max(limit * 12, 400),),
            )
            rows = cur.fetchall()
            con.close()
        except Exception as e:
            rows = []
            rows.append((-1, "error", "longterm 读取失败：%s" % e, 0.0))

    picked = []
    seen = set()
    for nid, kind, text, sal in rows:
        if kind in kinds_exclude:
            continue
        if str(nid) in mutes:
            continue
        t = _clean(text)
        if not t:
            continue
        key = t[:60]
        if key in seen:
            continue
        seen.add(key)
        picked.append({"id": nid, "kind": kind, "text": t, "score": sal})

    picked.sort(key=lambda r: (KIND_ORDER.get(r["kind"], 5), -(r["score"] or 0)))

    # 按字符预算截断
    lines, used = [], 0
    if pin_block:
        lines.append(pin_block)
        used += len(pin_block) + 1
    for r in picked:
        line = "- (%s) %s" % (KIND_ZH.get(r["kind"], r["kind"]), r["text"])
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
        if len(lines) >= limit:
            break

    version = hashlib.sha1(("\n".join(lines) + essence_block).encode("utf-8")).hexdigest()[:8]
    text = ("【档案 · 长期记忆 v%s · %d 条】\n%s%s"
            % (version, len(lines), "\n".join(lines), essence_block))

    meta = {
        "stamp": stamp,
        "version": version,
        "count": len(lines),
        "chars": len(text),
        "built_at": time.time(),
        "items": [{"id": r["id"], "kind": r["kind"],
                   "text": r["text"], "score": round(r["score"] or 0, 3)}
                  for r in picked[:limit]],
        "pins": pins,
        "mutes": sorted(mutes),
    }
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump(dict(meta, text=text), f, ensure_ascii=False)
    except Exception:
        pass
    return text, meta


if __name__ == "__main__":
    cfg = {}
    try:
        with open(os.path.join(HERE, "config.json"), "r", encoding="utf-8") as f:
            cfg = json.load(f).get("longterm", {})
    except Exception:
        pass
    t, m = build(
        limit=cfg.get("limit", 60),
        max_chars=cfg.get("max_chars", 2600),
        kinds_exclude=tuple(cfg.get("kinds_exclude", ["note"])),
        force="-f" in os.sys.argv,
    )
    print(t)
    print("\n--- meta:", json.dumps({k: v for k, v in m.items() if k != "text"}, ensure_ascii=False))
