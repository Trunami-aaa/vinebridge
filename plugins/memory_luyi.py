#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memory_luyi — 炉忆召回插件（kind = memory）

接口约定（harness 只认这个）：

    Plugin(cfg)
    .kind = "memory"
    .recall(queries, hops, k, budget_chars, min_score) -> (text, items)

要换记忆后端（向量库、RAG、别的东西），照这个接口写一个新插件，
把 config.plugins 里的名字换掉就行 —— harness 一行都不用动。
"""
import json
import os
import subprocess

MEM_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "memanvil")
KIND_ZH = {"pref": "偏好", "decision": "决定", "issue": "问题",
           "fact": "事实", "hypothesis": "猜测", "note": "笔记"}


class Plugin:
    name = "memory_luyi"
    kind = "memory"

    def __init__(self, cfg):
        self.cfg = cfg
        self.mem_dir = (cfg.get("memory_luyi") or {}).get("mem_dir") or MEM_DIR
        self.timeout = int((cfg.get("memory_luyi") or {}).get("timeout") or 25)

    # ------------------------------------------------------------------ #
    def _wander(self, query, hops, k):
        cmd = ["python3", "mem.py", "wander", query, str(hops), str(k)]
        try:
            p = subprocess.run(cmd, cwd=self.mem_dir, capture_output=True,
                               timeout=self.timeout)
        except subprocess.TimeoutExpired:
            return []
        except Exception:
            return []
        raw = (p.stdout or b"").decode("utf-8", "replace").strip()
        if not raw:
            return []
        try:
            obj = json.loads(raw)
        except Exception:
            # 有时前面混了警告行，取第一段 { 到最后一个 }
            i, j = raw.find("{"), raw.rfind("}")
            if i < 0 or j <= i:
                return []
            try:
                obj = json.loads(raw[i:j + 1])
            except Exception:
                return []
        return obj.get("items") or []

    # ------------------------------------------------------------------ #
    def recall(self, queries, hops, k, budget_chars=1400, min_score=0.0):
        merged = {}
        for q in queries[:4]:
            for it in self._wander(q, hops, k):
                nid = it.get("id")
                if nid is None:
                    continue
                score = float(it.get("score") or 0.0)
                if score < float(min_score or 0.0):
                    continue
                old = merged.get(nid)
                if old and float(old.get("score") or 0) >= score:
                    continue
                merged[nid] = {
                    "id": nid,
                    "text": (it.get("text") or "").strip(),
                    "kind": it.get("kind") or "fact",
                    "score": score,
                    "hop": it.get("hop", 0),
                }

        items = sorted(merged.values(), key=lambda r: -r["score"])

        lines, used = [], 0
        for it in items:
            t = it["text"]
            if not t:
                continue
            line = "- [%s] %s" % (KIND_ZH.get(it["kind"], it["kind"]), t)
            if used + len(line) + 1 > budget_chars:
                break
            lines.append(line)
            used += len(line) + 1
            it["used"] = True

        kept = [it for it in items if it.get("used")]
        if not lines:
            return "", []
        text = "（下面是从档案室取回的原话摘录，共 %d 条，可能与本轮无关，自行判断）\n%s" % (
            len(lines), "\n".join(lines))
        return text, kept
