#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""critic_skill — 后置审查插件（kind = critic）

三件事，按顺序：

  筛（代码）  每份判据自己声明适用条件，代码先粗筛一遍
  判（模型）  模型读完判据，先答「这份判据适不适用」，不适用的不动
  改（模型）  只在适用的范围内改形状，不改事实

判据就是 md 文件，头部用 frontmatter 声明自己什么时候登场：

    ---
    name: bone
    kind: voice
    enabled: true
    priority: 10          # 小的先塞进提示
    min_chars: 120
    skip_if_code: false
    match_any: []         # 文本里出现任一关键词才算候选
    match_none: []        # 出现任一就不算
    match_system_any: []  # 请求的 system 里出现这些才适用
    essence: 一句话要旨      # 会被注入长期记忆根段（双保险）
    ---

接口：
    Plugin(cfg)
    .kind = "critic"
    .skills                     [Skill]
    .select(text, ctx) -> [Skill]
    .should(text, ctx) -> bool
    .review(text, ctx, call_fn) -> (new_text, changed, applied_names)
"""
import json
import os

SKILL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills")
# 如果你有一条固定的署名行（写完末尾都会带），填在这里；不想要就留空
SEAL_LINE = ""

REVIEW_SYS = (
    "你在按一份或多份判据，校对一段已经写好的话。\n"
    "第一步：逐份判断这份判据是否适用于这段话。不适用的，不要拿它去改。\n"
    "第二步：只在适用范围内修改。改形状，不改事实、数字、路径、命令、代码。\n"
    "第三步：输出一行 JSON，不换行，不解释：\n"
    '{"applied":["判据名"],"changed":true或false,"text":"改写后的全文"}\n'
    "没有任何判据适用时，返回 {\"applied\":[],\"changed\":false,\"text\":\"原文\"}。\n"
    "原文最后如果是一条固定的署名行，必须原样留在最后一行，"
    "一个字都不许动，也不许在它后面再加任何内容。\n"
)

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def parse_front(text):
    """极简 frontmatter：key: value / key: [a, b] / key: true"""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    raw = text[3:end].strip("\n")
    body = text[end + 4:].lstrip("\n")
    meta = {}
    for line in raw.splitlines():
        line = line.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            meta[k] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()]
        elif v.lower() in _TRUE:
            meta[k] = True
        elif v.lower() in _FALSE:
            meta[k] = False
        else:
            meta[k] = v.strip("\"'")
    return meta, body


class Skill(object):
    def __init__(self, path):
        self.path = path
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        self.meta, self.body = parse_front(raw)
        self.name = str(self.meta.get("name") or
                        os.path.basename(path).rsplit(".", 1)[0])
        self.kind = str(self.meta.get("kind") or "style")
        try:
            self.priority = int(self.meta.get("priority") or 50)
        except Exception:
            self.priority = 50
        self.essence = str(self.meta.get("essence") or "").strip()

    def enabled(self):
        return self.meta.get("enabled", True) is not False

    def eligible(self, text, ctx, force=False):
        if not self.enabled():
            return False
        if not force:
            try:
                mc = int(self.meta.get("min_chars") or 0)
            except Exception:
                mc = 0
            if len(text) < mc:
                return False
        if self.meta.get("skip_if_code") and "```" in text:
            return False
        ma = self.meta.get("match_any") or []
        if ma and not any(k in text for k in ma):
            return False
        mn = self.meta.get("match_none") or []
        if mn and any(k in text for k in mn):
            return False
        msa = self.meta.get("match_system_any") or []
        if msa:
            sys_text = (ctx or {}).get("system") or ""
            if not any(k in sys_text for k in msa):
                return False
        return True


class Plugin(object):
    name = "critic_skill"
    kind = "critic"

    def __init__(self, cfg):
        self.cfg = cfg.get("critic") or {}
        self.global_cfg = cfg
        self.enabled = bool(self.cfg.get("enabled"))
        self.model = self.cfg.get("model") or ""
        self.states = dict(self.cfg.get("skill_states") or {})
        self.skills = self._load()

    # ------------------------------------------------------------------ #
    def _load(self):
        out = []
        for p in self.cfg.get("skills") or []:
            path = p if os.path.isabs(p) else os.path.join(SKILL_DIR, p)
            if not os.path.exists(path):
                continue
            try:
                s = Skill(path)
            except Exception:
                continue
            if self.states.get(s.name) is False:
                s.meta["enabled"] = False
            out.append(s)
        out.sort(key=lambda s: s.priority)
        return out

    def reload(self):
        self.cfg = self.global_cfg.get("critic") or self.cfg
        self.enabled = bool(self.cfg.get("enabled"))
        self.states = dict(self.cfg.get("skill_states") or {})
        self.skills = self._load()
        return [s.name for s in self.skills]

    def describe(self):
        out = []
        for s in self.skills:
            out.append({
                "name": s.name,
                "kind": s.kind,
                "priority": s.priority,
                "enabled": s.enabled(),
                "file": s.path,
                "min_chars": s.meta.get("min_chars") or 0,
                "skip_if_code": bool(s.meta.get("skip_if_code")),
                "match_any": s.meta.get("match_any") or [],
                "match_none": s.meta.get("match_none") or [],
                "match_system_any": s.meta.get("match_system_any") or [],
                "essence": s.essence,
                "body_chars": len(s.body),
            })
        return out

    # ------------------------------------------------------------------ #
    def select(self, text, ctx):
        if not self.enabled or not text:
            return []
        force = bool((ctx or {}).get("force"))
        if not force:
            try:
                total_min = int(self.cfg.get("min_chars") or 0)
            except Exception:
                total_min = 0
            if len(text) < total_min:
                return []
        return [s for s in self.skills if s.eligible(text, ctx, force=force)]

    def should(self, text, ctx=None):
        return bool(self.select(text, ctx))

    # ------------------------------------------------------------------ #
    def review(self, text, ctx, call_fn):
        picked = self.select(text, ctx)
        if not picked:
            return text, False, []

        sys_parts = [REVIEW_SYS]
        budget = int(self.cfg.get("max_skills_chars") or 6000)
        used = len(REVIEW_SYS)
        names = []
        for s in picked:
            block = "\n\n=== 判据：%s ===\n%s" % (s.name, s.body)
            if used + len(block) > budget:
                block = block[: max(0, budget - used)]
            if not block:
                break
            sys_parts.append(block)
            used += len(block)
            names.append(s.name)

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "".join(sys_parts)},
                {"role": "user", "content": "原文：\n" + text},
            ],
            "temperature": 0,
            "stream": False,
        }
        obj, err = call_fn(payload)
        if err:
            raise RuntimeError(err)

        try:
            content = obj["choices"][0]["message"].get("content") or ""
        except Exception:
            return text, False, names

        i, j = content.find("{"), content.rfind("}")
        if i < 0 or j <= i:
            return text, False, names
        blob = content[i:j + 1]
        data = None
        for cand in (blob, blob.replace("，", ",")):
            try:
                data = json.loads(cand)
                break
            except Exception:
                continue
        if not isinstance(data, dict):
            return text, False, names

        applied = data.get("applied")
        if not isinstance(applied, list):
            applied = names
        applied = [str(x) for x in applied]
        if not applied:
            return text, False, []

        new_text = data.get("text")
        changed = bool(data.get("changed"))
        if not changed or not isinstance(new_text, str) or not new_text.strip():
            return text, False, applied

        # 护栏一：长度不能离谱
        if len(new_text) < len(text) * 0.5 or len(new_text) > len(text) * 1.6:
            return text, False, applied
        # 护栏二：原文带印，改写后印必须还在最后一行
        if SEAL_LINE in text and SEAL_LINE not in new_text:
            return text, False, applied
        return new_text, True, applied
