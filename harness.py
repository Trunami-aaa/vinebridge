#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""harness v0.1 — 控制流网关 / control-flow gateway

把 retrieval → generation → critique 从「模型内部过程」
拆成「代码强制、可观测、可换模型」的外部状态机。

    IDLE → PLAN → RECALL → GENERATE → REVIEW → DELIVER

两种模式（config.pipeline.mode）：
  record   纯透明代理，只录请求、原样转发、原样回传。用来抓真实请求体。
  assisted 三趟。PLAN 决定检索 → RECALL 走炉忆 → GENERATE → 可选的 REVIEW。

只依赖 Python 标准库。

对外接口（OpenAI 兼容，任何前端都能接）：
  POST /v1/chat/completions
  GET  /v1/models
  GET  /health
  GET  /_harness/logs?n=30
  GET  /_harness/latest
  GET  /_harness/raw/<turn_id>
"""
import copy
import hashlib
import importlib.util
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
RAW_DIR = os.path.join(LOG_DIR, "raw")
PLUG_DIR = os.path.join(HERE, "plugins")
DATA_DIR = os.path.join(HERE, "data")
MEM_DIR_DEFAULT = os.path.join(HERE, "memanvil")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
try:
    os.makedirs(CACHE_DIR, exist_ok=True)
except Exception:
    pass

CFG = {}
PLUGINS = []
_LOCK = threading.Lock()

DEFAULT_CFG = {
    "server": {"host": "0.0.0.0", "port": 8787},
    "upstream": {"base_url": "", "api_key": "", "timeout": 180},
    "pipeline": {
        "mode": "record",
        "history_turns": 12,
        "recall_char_budget": 1400,
        "recall_min_score": 0.35,
        "recall_hops": 2,
        "recall_k": 6,
        "recall_max_queries": 3,
        "stream_chunk": 12,
        "max_msg_chars": 12000,
    },
    "plan": {"enabled": True, "model": "", "max_tokens": 220},
    "critic": {"enabled": False, "model": "", "min_chars": 260},
    "longterm": {"enabled": True, "limit": 60, "max_chars": 2600, "ttl_seconds": 600},
    "plugins": [],
    "log_stdout": True,
}


# --------------------------------------------------------------------------- #
# 基础设施
# --------------------------------------------------------------------------- #
def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def config_path():
    p = os.environ.get("HARNESS_CONFIG")
    if p:
        return p if os.path.isabs(p) else os.path.join(HERE, p)
    return os.path.join(HERE, "config.json")


def load_config():
    global CFG
    path = config_path()
    raw = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            print("[harness] config.json 解析失败：%s（用默认值）" % e, flush=True)
    CFG = deep_merge(DEFAULT_CFG, raw)
    return CFG


def trace(turn_id, event, **kw):
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "turn": turn_id, "ev": event}
    rec.update(kw)
    line = json.dumps(rec, ensure_ascii=False)
    try:
        with _LOCK:
            p = os.path.join(LOG_DIR, "trace-%s.jsonl" % time.strftime("%Y%m%d"))
            with open(p, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass
    if CFG.get("log_stdout"):
        print(line, flush=True)


def save_raw(turn_id, raw, tag="req"):
    try:
        os.makedirs(RAW_DIR, exist_ok=True)
        name = "%s-%s-%s.json" % (time.strftime("%Y%m%d-%H%M%S"), tag, turn_id)
        p = os.path.join(RAW_DIR, name)
        with open(p, "wb") as f:
            f.write(raw)
        return p
    except Exception:
        return ""


def load_plugins():
    PLUGINS.clear()
    seen = set()
    for name in CFG.get("plugins") or []:
        # 去重：同一个名字只装一次（旧版 toggle 会重复追加）
        if name in seen:
            trace("-", "plugin_dup_skip", name=name)
            continue
        seen.add(name)
        path = os.path.join(PLUG_DIR, name + ".py")
        if not os.path.exists(path):
            trace("-", "plugin_missing", name=name)
            continue
        try:
            spec = importlib.util.spec_from_file_location("hp_" + name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            inst = mod.Plugin(CFG)
            PLUGINS.append(inst)
            trace("-", "plugin_loaded", name=name, kind=getattr(inst, "kind", "?"))
        except Exception as e:
            trace("-", "plugin_error", name=name, err="%s" % e,
                  tb=traceback.format_exc()[-800:])


STAGE_ORDER = ("before_probe", "after_probe", "after_recall",
               "before_generate", "after_generate", "before_deliver")


def run_stages(at, ctx, turn_id):
    """用户自定义阶段。插件写 kind = "stage"，声明 at，实现 run(ctx)->ctx。"""
    if at not in STAGE_ORDER:
        return ctx
    for p in sorted([x for x in PLUGINS
                     if getattr(x, "kind", "") == "stage" and getattr(x, "at", "") == at],
                    key=lambda x: getattr(x, "order", 50)):
        try:
            out = p.run(dict(ctx), turn_id)
            if isinstance(out, dict):
                ctx = out
        except Exception as e:
            trace(turn_id, "stage_error", at=at, name=getattr(p, "name", "?"),
                  err="%s" % e)
    return ctx


def find_plugin(kind):
    for p in PLUGINS:
        if getattr(p, "kind", "") == kind:
            return p
    return None


# --------------------------------------------------------------------------- #
# 上游
# --------------------------------------------------------------------------- #
def _up_headers():
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    key = (CFG["upstream"].get("api_key") or "").strip()
    if key:
        h["Authorization"] = "Bearer " + key
    return h



def probe_upstream_models(base_url=None, api_key=None, timeout=25):
    """问上游 /models。返回 ({id: {...}}, errstr)。"""
    cfg = CFG["upstream"]
    base = (base_url or cfg.get("base_url") or "").rstrip("/")
    if not base:
        return None, "upstream.base_url 未配置"
    key = (api_key or cfg.get("api_key") or "").strip()
    h = {"Accept": "application/json"}
    if key:
        h["Authorization"] = "Bearer " + key
    url = base + "/models"
    req = urlrequest.Request(url, headers=h, method="GET")
    try:
        with urlrequest.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urlerror.HTTPError as e:
        return None, "HTTP %s: %s" % (e.code, e.read()[:400].decode("utf-8", "replace"))
    except Exception as e:
        return None, "unreachable: %s" % e
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:
        return None, "bad json: %s / %s" % (e, raw[:200])
    items = obj.get("data") if isinstance(obj, dict) else obj
    if not isinstance(items, list):
        return None, "upstream 返回里没有 data 列表"
    out = []
    for it in items:
        if isinstance(it, str):
            out.append({"id": it, "owned_by": ""})
        elif isinstance(it, dict) and it.get("id"):
            out.append({"id": str(it["id"]),
                        "owned_by": str(it.get("owned_by") or "")})
    ids = sorted({x["id"] for x in out})
    uniq = {i: next(x for x in out if x["id"] == i) for i in ids}
    return uniq, None


def call_upstream_json(body, timeout=None):
    """非流式调上游，返回 (obj, errstr)。"""
    cfg = CFG["upstream"]
    base = (cfg.get("base_url") or "").rstrip("/")
    if not base:
        return None, "upstream.base_url 未配置"
    url = base + "/chat/completions"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(url, data=data, headers=_up_headers(), method="POST")
    try:
        with urlrequest.urlopen(req, timeout=timeout or cfg.get("timeout", 180)) as r:
            raw = r.read()
    except urlerror.HTTPError as e:
        return None, "HTTP %s: %s" % (e.code, e.read()[:400].decode("utf-8", "replace"))
    except Exception as e:
        return None, "unreachable: %s" % e
    try:
        return json.loads(raw.decode("utf-8", "replace")), None
    except Exception as e:
        return None, "bad json: %s / %s" % (e, raw[:200])


MEM_FILE = os.path.join(HERE, "data", "memory.json")
_MEM_LOCK = threading.Lock()


def mem_store():
    d = {"pin": [], "mute": [], "pending": [], "log": []}
    try:
        with open(MEM_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k in d:
                if isinstance(raw.get(k), list):
                    d[k] = raw[k]
    except Exception:
        pass
    return d


def mem_save(d):
    try:
        os.makedirs(os.path.dirname(MEM_FILE), exist_ok=True)
        with _MEM_LOCK:
            with open(MEM_FILE, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def mem_write_luyi(text):
    try:
        import subprocess
        mem_dir = (CFG.get("memory_luyi") or {}).get("mem_dir") or os.path.join(HERE, "memanvil")
        subprocess.run(["python3", "mem.py", "add", text],
                       cwd=mem_dir, capture_output=True, timeout=25)
        return True
    except Exception:
        return False


def memory_payload():
    d = mem_store()
    lt = CFG.get("longterm") or {}
    out = {"store": d, "version": None, "count": 0, "chars": 0,
           "items": [], "text": "",
           "preskills": (CFG.get("longterm") or {}).get("skills") or []}
    try:
        import longterm
        text, meta = longterm.build(
            limit=lt.get("limit", 60),
            max_chars=lt.get("max_chars", 2600),
            kinds_exclude=tuple(lt.get("kinds_exclude", ["note"])),
            ttl=0,
            essences=skill_essences(),
            pins=d["pin"], mutes=d["mute"],
        )
        out.update({"version": meta.get("version"), "count": meta.get("count"),
                    "chars": meta.get("chars"), "items": meta.get("items") or [],
                    "text": text})
    except Exception as e:
        out["error"] = "%s" % e
    return out


SKILL_ROOTS = [os.path.join(HERE, "skills")]


def _peek_meta(path, fallback_name):
    """只看头部，不起插件：取 name / kind / 是否有 frontmatter。"""
    name, kind, has_fm = fallback_name, "style", False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(1200)
        if head.startswith("---"):
            has_fm = True
            end = head.find("\n---", 3)
            block = head[3:end] if end > 0 else head
            for line in block.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k, v = k.strip(), v.strip().strip(chr(34) + chr(39))
                if k == "name" and v:
                    name = v
                elif k == "kind" and v:
                    kind = v
    except Exception:
        pass
    return name, kind, has_fm


def catalog():
    mounted = set(CFG["critic"].get("skills") or [])
    out, seen = [], set()
    for root in SKILL_ROOTS:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except Exception:
            continue
        for fn in entries:
            if fn.startswith(".") or fn == "__pycache__":
                continue
            fp = os.path.join(root, fn)
            cand = None
            if os.path.isdir(fp):
                for inner in ("SKILL.md", "skill.md", "README.md", "index.md"):
                    ip = os.path.join(fp, inner)
                    if os.path.exists(ip):
                        cand = ip
                        break
            elif fn.lower().endswith(".md"):
                cand = fp
            if not cand or cand in seen:
                continue
            seen.add(cand)
            nm, kd, has_fm = _peek_meta(cand, fn.rsplit(".", 1)[0])
            try:
                size = os.path.getsize(cand)
            except Exception:
                size = 0
            out.append({"path": cand, "name": nm, "kind": kd, "file": fn,
                        "root": root, "mounted": cand in mounted,
                        "frontmatter": has_fm, "bytes": size})
    return {"skills": out, "mounted_paths": sorted(mounted),
            "roots": [r for r in SKILL_ROOTS if os.path.isdir(r)]}


def plugins_payload():
    enabled = set(CFG.get("plugins") or [])
    out = []
    try:
        for fn in sorted(os.listdir(PLUG_DIR)):
            if not fn.endswith(".py") or fn.startswith("_"):
                continue
            nm = fn[:-3]
            kind = "?"
            for p in PLUGINS:
                if getattr(p, "name", "") == nm:
                    kind = getattr(p, "kind", "?")
                    break
            out.append({"name": nm, "file": fn, "enabled": nm in enabled,
                        "loaded": any(getattr(p, "name", "") == nm for p in PLUGINS),
                        "kind": kind})
    except Exception:
        pass
    return {"plugins": out, "order": list(CFG.get("plugins") or [])}


def drop_lt_cache():
    try:
        os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
    except Exception:
        pass


def skill_essences():
    """把每份判据的要旨提取出来，常驻进根段 —— 前置一道，后置一道。"""
    crit = find_plugin("critic")
    if not crit:
        return []
    out = []
    for s in getattr(crit, "skills", []):
        try:
            if s.essence and s.enabled():
                out.append(s.essence)
        except Exception:
            continue
    return out


def static_prefix():
    """前缀必须字节稳定，否则缓存全废。"""
    parts = []
    p = os.path.join(HERE, "prefix.md")
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                parts.append(f.read().strip())
        except Exception:
            pass
    lt = CFG.get("longterm") or {}
    # 前置规矩：有些 skill 不适合做“校”，而是每轮都该在
    pre = lt.get("skills") or []
    if pre:
        blocks = []
        cap = int(lt.get("skill_chars") or 1500)
        for pth in pre:
            fp = pth if os.path.isabs(pth) else os.path.join(HERE, pth)
            if not os.path.exists(fp):
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    t = f.read()
            except Exception:
                continue
            if t.startswith("---"):
                e = t.find("\n---", 3)
                if e > 0:
                    t = t[e + 4:]
            t = t.strip()
            if len(t) > cap:
                t = t[:cap] + "…"
            nm = os.path.basename(os.path.dirname(fp)) or os.path.basename(fp)
            blocks.append("### " + nm + "\n" + t)
        if blocks:
            parts.append("【前置 · 常驻规矩】\n" + "\n\n".join(blocks))
    if lt.get("enabled", True):
        try:
            import longterm
            text, meta = longterm.build(
                limit=lt.get("limit", 60),
                max_chars=lt.get("max_chars", 2600),
                kinds_exclude=tuple(lt.get("kinds_exclude", ["note"])),
                ttl=lt.get("ttl_seconds", 600),
                essences=skill_essences(),
                pins=(mem_store().get("pin") or []),
                mutes=(mem_store().get("mute") or []),
            )
            if text:
                parts.append(text)
            trace("-", "longterm", version=meta.get("version"), count=meta.get("count"),
                  chars=meta.get("chars"))
        except Exception as e:
            trace("-", "longterm_error", err="%s" % e)
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# 消息组装
# --------------------------------------------------------------------------- #
def split_messages(msgs):
    sys_str, sys_other, conv = [], [], []
    for m in msgs or []:
        if m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str):
                sys_str.append(c)
            else:
                sys_other.append(m)
        else:
            conv.append(m)
    return sys_str, sys_other, conv


def last_user_text(msgs):
    sys_str, sys_other, conv = split_messages(msgs)
    for m in reversed(conv):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                buf = []
                for part in c:
                    if isinstance(part, dict) and part.get("type") == "text":
                        buf.append(part.get("text") or "")
                return "\n".join(buf)
    return ""


def trim_history(hist, n):
    """截断不能把 tool_calls 和它的 tool 响应拆开。
    n < 0  = 全部保留（旧行为）
    n == 0 = 一条历史都不带（只看长期记忆 + 新消息）"""
    if n < 0:
        return hist
    if n == 0:
        return []
    if len(hist) <= n:
        return hist
    start = len(hist) - n
    while start > 0 and hist[start].get("role") == "tool":
        start -= 1
    return hist[start:]


def sanitize_tool_pairs(msgs):
    """删掉任何前面没有 assistant(tool_calls) 的孤儿 tool 消息。"""
    out = []
    open_ids = set()
    for m in msgs:
        role = m.get("role")
        if role == "assistant":
            ids = set()
            for tc in (m.get("tool_calls") or []):
                if isinstance(tc, dict) and tc.get("id"):
                    ids.add(tc["id"])
            open_ids = ids
            out.append(m)
        elif role == "tool":
            if open_ids and m.get("tool_call_id") in open_ids:
                out.append(m)
        else:
            open_ids = set()
            out.append(m)
    return out


def clip_msg(m, limit):
    if not limit or not isinstance(m, dict):
        return m
    c = m.get("content")
    if isinstance(c, str) and len(c) > limit:
        m = dict(m)
        m["content"] = c[:limit] + "\n…[截断 %d 字]" % (len(c) - limit)
    return m


def fill_reasoning(msgs):
    """thinking 模式要求每条 assistant 都带 reasoning_content。
    前端不保存这个字段，我们就在拼装时补上，否则第二轮必定 400。"""
    if not CFG["pipeline"].get("fill_reasoning", True):
        return msgs
    out = []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "assistant":
            if not m.get("reasoning_content"):
                m = dict(m)
                m["reasoning_content"] = "（此前的推理没有保留）"
        out.append(m)
    return out


def assemble(body, prefix, recalled_text):
    sys_str, sys_other, conv = split_messages(body.get("messages") or [])
    # 稳定度排序：角色卡（几乎不变）→ prefix.md → 根段（会变）
    # 根段放在最后，它变了只废自己的那一小段，不碰角色卡的缓存
    parts_head = []
    if sys_str:
        parts_head.append("\n\n".join(sys_str))
    if prefix:
        parts_head.append(prefix)
    head = "\n\n".join(parts_head).strip()
    out = []
    if head.strip():
        out.append({"role": "system", "content": head})
    out.extend(sys_other)

    hist, last = [], None
    if conv and conv[-1].get("role") == "user":
        hist, last = conv[:-1], conv[-1]
    else:
        hist = conv

    n = int(CFG["pipeline"].get("history_turns") or 0) * 2
    hist = trim_history(hist, n)
    mlim = int(CFG["pipeline"].get("max_msg_chars") or 0)
    out.extend(clip_msg(m, mlim) for m in hist)

    if last is not None:
        c = last.get("content")
        if recalled_text and isinstance(c, str):
            merged = ("【档案 · 本轮召回】\n" + recalled_text +
                      "\n\n【新消息】\n" + c)
            out.append({"role": "user", "content": merged})
        elif recalled_text:
            out.append({"role": "system", "content": "【档案 · 本轮召回】\n" + recalled_text})
            out.append(last)
        else:
            out.append(last)
    return sanitize_tool_pairs(fill_reasoning(out))


def parse_json_loose(text):
    if not text:
        return None
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        return None
    blob = text[i:j + 1]
    for cand in (blob, blob.replace("'", '"'), blob.replace("，", ",")):
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


# --------------------------------------------------------------------------- #
# 三趟
# --------------------------------------------------------------------------- #
PLAN_SYS = (
    "你是检索计划器。只输出一行 JSON，不解释，不换行。\n"
    '格式：{"need":true,"queries":["…","…"],"hops":2,"k":6}\n'
    "规则：\n"
    "1. queries 1~3 条，每条 4~20 字，取问题里的实体、专名、数字、动作词。\n"
    "2. 出现「这个/那个/上次/之前/继续」这类指代时，用最近对话里最可能的对象替换它。\n"
    "3. 闲聊、问候、纯代码改写、单步操作 → need:false，queries 留空。\n"
    "4. hops 取 1~3，k 取 4~10。"
)


def do_plan(body, prefix, user_text, turn_id):
    cfg = CFG["plan"]
    if not cfg.get("enabled", True) or not user_text.strip():
        return None
    model = cfg.get("model") or body.get("model") or ""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": PLAN_SYS},
            {"role": "user", "content": (prefix[-1200:] + "\n\n【用户新消息】\n" + user_text)},
        ],
        "max_tokens": int(cfg.get("max_tokens") or 220),
        "temperature": 0,
        "stream": False,
    }
    t0 = time.time()
    obj, err = call_upstream_json(payload)
    if err:
        trace(turn_id, "plan_error", err=err, ms=int((time.time() - t0) * 1000))
        return None
    try:
        content = obj["choices"][0]["message"].get("content") or ""
    except Exception:
        content = ""
    plan = parse_json_loose(content)
    trace(turn_id, "plan", ms=int((time.time() - t0) * 1000),
          out=plan, raw=content[:300])
    if not plan:
        return None
    qs = plan.get("queries") or []
    if not isinstance(qs, list):
        qs = []
    plan["queries"] = [str(q).strip() for q in qs if str(q).strip()][
        : int(CFG["pipeline"].get("recall_max_queries") or 3)]
    if plan.get("need") is False or not plan["queries"]:
        return {"need": False, "queries": [], "hops": 0, "k": 0}
    try:
        plan["hops"] = max(1, min(3, int(plan.get("hops") or CFG["pipeline"]["recall_hops"])))
    except Exception:
        plan["hops"] = int(CFG["pipeline"]["recall_hops"])
    try:
        plan["k"] = max(4, min(10, int(plan.get("k") or CFG["pipeline"]["recall_k"])))
    except Exception:
        plan["k"] = int(CFG["pipeline"]["recall_k"])
    return plan


TURN_CACHE = {}          # fp -> {"plan":..., "recalled":..., "ts":...}
TURN_CACHE_TTL = 900     # 15 分钟没动就丢


def turn_fingerprint(body):
    """同一“逻辑轮”的指纹：最后一条 user 的内容 + 它之前的消息总数。
    Operit 每跑一次工具就会追加 2 条（assistant tool_calls + tool 结果），
    所以光看最后一条 user 不够 —— 但它更稳定；用 user 内容为主。"""
    msgs = body.get("messages") or []
    last_user = ""
    n_after_user = 0
    for m in reversed(msgs):
        if m.get("role") == "user":
            c = m.get("content")
            last_user = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)[:2000]
            break
        n_after_user += 1
    raw = (CFG["pipeline"].get("mode") or "") + "|" + last_user
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def turn_cache_get(fp):
    r = TURN_CACHE.get(fp)
    if not r:
        return None
    if time.time() - r.get("ts", 0) > TURN_CACHE_TTL:
        TURN_CACHE.pop(fp, None)
        return None
    r["ts"] = time.time()
    return r


def turn_cache_put(fp, plan, recalled):
    TURN_CACHE[fp] = {"plan": plan, "recalled": recalled, "ts": time.time()}
    # 防止无限长
    if len(TURN_CACHE) > 200:
        for k in sorted(TURN_CACHE, key=lambda x: TURN_CACHE[x]["ts"])[:80]:
            TURN_CACHE.pop(k, None)


_Q_WORDS = ("是否", "能不能", "有没有", "可不可以", "要不要", "可不可能",
            "怎么", "为什么", "如何", "难道", "会不会", "有没有办法")
_H_WORDS = ("理论上", "假设", "如果我们要", "是不是可以", "能不能够")


def _is_pure_question(t):
    """判断一条摘录是不是“旧问句 / 旧假设”——不是本轮待办。
    拿不准时返回 False（宁可留着，不随便删）。"""
    t = (t or "").strip()
    if not t:
        return False
    # 很长的一整段，里面通常有答案，不当纯问句处理
    if len(t) > 160:
        return False
    if t.endswith("？") or t.endswith("?"):
        return True
    # 短句里出现疑问词，就算问句
    if any(w in t for w in _Q_WORDS):
        return True
    # 旧假设 / 旧构想，也不该被当成待办
    if t.startswith(_H_WORDS) or any(t.startswith(w) for w in _H_WORDS):
        return True
    return False


def filter_recall_items(items, top_ratio=0.0, drop_questions=False):
    if not items:
        return []
    out = list(items)
    if drop_questions:
        out = [x for x in out if not _is_pure_question(x.get("text"))]
    if top_ratio and top_ratio > 0 and out:
        top = max(float(x.get("score") or 0) for x in out)
        cut = top * float(top_ratio)
        out = [x for x in out if float(x.get("score") or 0) >= cut]
    return out


def do_recall(plan, turn_id):
    mem = find_plugin("memory")
    if not mem or not plan or not plan.get("queries"):
        return "", []
    t0 = time.time()
    try:
        text, items = mem.recall(
            plan["queries"], plan["hops"], plan["k"],
            int(CFG["pipeline"].get("recall_char_budget") or 1400),
            float(CFG["pipeline"].get("recall_min_score") or 0.0),
        )
    except Exception as e:
        trace(turn_id, "recall_error", err="%s" % e, tb=traceback.format_exc()[-600:])
        return "", []
    trace(turn_id, "recall", ms=int((time.time() - t0) * 1000),
          n=len(items), chars=len(text or ""),
          ids=[i.get("id") for i in items][:20],
          top=[round(i.get("score", 0), 3) for i in items][:6])
    return text or "", items


def do_recall_filtered(plan, turn_id):
    """召回 + 去噪：剔纯问句，按相对分卡门槛，重拼文本。"""
    pl = CFG["pipeline"]
    text, items = do_recall(plan, turn_id)
    if not items:
        return "", [], {"kept": 0, "drop_q": 0, "drop_rel": 0}
    before = len(items)
    kept = filter_recall_items(
        items,
        top_ratio=float(pl.get("recall_rel_score") or 0.0),
        drop_questions=bool(pl.get("recall_drop_questions", True)),
    )
    drop_q = before - len([x for x in items if not _is_pure_question(x.get("text"))])
    drop_rel = before - drop_q - len(kept)
    if len(kept) == before:
        return text, items, {"kept": len(kept), "drop_q": 0, "drop_rel": 0}
    # 重拼：沿用插件那条前缀，然后用剩下的条目
    if not kept:
        return "", [], {"kept": 0, "drop_q": drop_q, "drop_rel": drop_rel}
    kindzh = {"pref": "偏好", "decision": "决定", "issue": "问题",
              "fact": "事实", "hypothesis": "猜测", "note": "笔记"}
    lines, used, budget = [], 0, int(pl.get("recall_char_budget") or 1400)
    for it in kept:
        line = "- [%s] %s" % (kindzh.get(it.get("kind"), it.get("kind")), it.get("text"))
        if used + len(line) + 1 > budget:
            break
        lines.append(line); used += len(line) + 1
    if not lines:
        return "", [], {"kept": 0, "drop_q": drop_q, "drop_rel": drop_rel}
    text = ("（下面是从档案室取回的原话摘录，共 %d 条。只取与本轮有关的；"
            "里面若是问句或假设，那是旧事，不是本轮待办，不要照着去做）\n%s"
            % (len(lines), "\n".join(lines)))
    trace(turn_id, "recall_filter", before=before, kept=len(lines),
          drop_q=drop_q, drop_rel=drop_rel)
    return text, kept, {"kept": len(lines), "drop_q": drop_q, "drop_rel": drop_rel}


def luyi_tool_spec():
    return {
        "type": "function",
        "function": {
            "name": "luyi_search",
            "description": (
                "在长期记忆（炉忆）里定向检索。上下文里没有的事、旧对话的细节、"
                "以前定过的约定和偏好，都先用它查。返回的是原话摘录。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要查什么，2~12 个字"},
                    "hops": {"type": "integer", "description": "联想跳数 1~3，默认 2"},
                },
                "required": ["query"],
            },
        },
    }


def luyi_add_spec():
    return {
        "type": "function",
        "function": {
            "name": "luyi_add",
            "description": (
                "把一件事写进长期记忆（炉忆）。只写值得长期留住的：他的偏好、定下来的决定、"
                "约定、重要的路径或配置。一次一句话，陈述句。寒暄、猜测、一次性细节都不要写。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "一句话，30~200 字"},
                    "kind": {"type": "string", "enum": ["pref", "decision", "fact", "issue"],
                             "description": "偏好/决定/事实/问题"},
                    "pin": {"type": "boolean",
                            "description": "是否必须每一轮都在（默认只有偏好和决定会进）"},
                },
                "required": ["text"],
            },
        },
    }


def luyi_brief_spec():
    return {"type": "function", "function": {
        "name": "luyi_brief",
        "description": "把炉忆里关于某个话题的东西压成一页简报。适合要整体把握、而不是找一条具体细节的时候。",
        "parameters": {"type": "object", "properties": {
            "about": {"type": "string", "description": "话题，2~20 字"},
            "chars": {"type": "integer", "description": "字数上限，默认 1200"}},
            "required": ["about"]}}}


def luyi_ingest_spec():
    return {"type": "function", "function": {
        "name": "luyi_ingest",
        "description": "把一整段长文本（一次对话、一份日志、一篇文章）整块吃进炉忆。会切块并补时间线。",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "整段原文"},
            "session": {"type": "string", "description": "归属名字，可空"}},
            "required": ["text"]}}}


def luyi_dream_spec():
    return {"type": "function", "function": {
        "name": "luyi_dream",
        "description": "让炉忆整理一遍记忆。sleep=去重降权；dream=桥接重组；nap=两者一起。手工调用少，但需要时可手动跑一次。",
        "parameters": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["sleep", "dream", "nap", "night"],
                     "description": "默认 nap"},
            "deep": {"type": "boolean", "description": "dream 是否深睡重建图式"}},
            "required": []}}}


def luyi_stats_spec():
    return {"type": "function", "function": {
        "name": "luyi_stats",
        "description": "看炉忆的规模：多少条、多少边、上次睡觉做梦是什么时候。",
        "parameters": {"type": "object", "properties": {}}}}


def luyi_link_spec():
    return {"type": "function", "function": {
        "name": "luyi_link",
        "description": "把两条记忆手动连起来（id 或完全一致的原文）。发现两件事有关但库没连上时用。",
        "parameters": {"type": "object", "properties": {
            "a": {"type": "string"}, "b": {"type": "string"},
            "rel": {"type": "string", "description": "关系名，默认 related"}},
            "required": ["a", "b"]}}}


def luyi_forget_spec():
    return {"type": "function", "function": {
        "name": "luyi_forget",
        "description": "归档一条已确认错误的记忆（不物理删除，只是不再被召回）。只用在他明确说“这条错了”的时候。",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string", "description": "记忆 id"}},
            "required": ["id"]}}}


OUR_TOOLS = ("luyi_search", "luyi_add", "luyi_brief", "luyi_ingest",
             "luyi_dream", "luyi_stats", "luyi_link", "luyi_forget")


def luyi_tools():
    return [luyi_tool_spec(), luyi_add_spec(), luyi_brief_spec(),
            luyi_ingest_spec(), luyi_dream_spec(), luyi_stats_spec(),
            luyi_link_spec(), luyi_forget_spec()]


def _mem_cli(args, timeout=60):
    """直接跑 mem.py，拿文本结果。"""
    try:
        import subprocess
        mem_dir = (CFG.get("memory_luyi") or {}).get("mem_dir") or MEM_DIR_DEFAULT
        pr = subprocess.run(["python3", "mem.py"] + args, cwd=mem_dir,
                            capture_output=True, timeout=timeout)
        out = (pr.stdout or b"").decode("utf-8", "replace").strip()
        err = (pr.stderr or b"").decode("utf-8", "replace").strip()
        return (out or err or "(空)")[:2000]
    except Exception as e:
        return "调用失败：%s" % e


def do_luyi_admin(name, args, turn_id):
    if name == "luyi_brief":
        about = str(args.get("about") or "").strip()
        if not about:
            return "（要简报什么？给个话题）"
        n = int(args.get("chars") or 1200)
        r = _mem_cli(["brief", about, str(n)])
        trace(turn_id, "luyi_admin", op=name, about=about[:40], chars=len(r))
        return r
    if name == "luyi_ingest":
        text = str(args.get("text") or "").strip()
        if not text:
            return "（没有内容）"
        ses = str(args.get("session") or "operit")
        r = _mem_cli(["ingest", text[:200000], ses], timeout=120)
        trace(turn_id, "luyi_admin", op=name, chars=len(text), ret=r[:100])
        return r
    if name == "luyi_dream":
        mode = str(args.get("mode") or "nap")
        if mode not in ("sleep", "dream", "nap", "night"):
            mode = "nap"
        cmd = [mode]
        if mode == "dream" and args.get("deep"):
            cmd = ["dream", "8", "deep"]
        r = _mem_cli(cmd, timeout=180)
        drop_lt_cache()
        trace(turn_id, "luyi_admin", op=name, mode=mode)
        return r
    if name == "luyi_stats":
        r = _mem_cli(["stats"])
        trace(turn_id, "luyi_admin", op=name)
        return r
    if name == "luyi_link":
        a = str(args.get("a") or "").strip()
        b = str(args.get("b") or "").strip()
        if not a or not b:
            return "（要连哪两条？）"
        r = _mem_cli(["link", a, b, str(args.get("rel") or "related")])
        trace(turn_id, "luyi_admin", op=name, a=a[:30], b=b[:30])
        return r
    if name == "luyi_forget":
        mid = str(args.get("id") or "").strip()
        if not mid:
            return "（要归档哪一条？给 id）"
        r = _mem_cli(["forget", mid])
        drop_lt_cache()
        trace(turn_id, "luyi_admin", op=name, id=mid)
        return r
    return "（未知的记忆操作：%s）" % name


def do_luyi_add(args, turn_id):
    text = str(args.get("text") or "").strip()
    if not text:
        return "（没有内容，没写）"
    kind = str(args.get("kind") or "fact")
    pin = bool(args.get("pin"))
    important = (kind in ("pref", "decision")) or pin
    d = mem_store()
    pid = "%d" % int(time.time() * 1000)
    item = {"id": pid, "text": text[:400], "kind": kind,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "pinned": important}
    if important:
        d["pin"].append({"id": pid, "text": text[:400], "kind": kind})
    d.setdefault("log", []).append(item)
    d["log"] = d["log"][-200:]
    mem_save(d)
    drop_lt_cache()
    ok = mem_write_luyi(text)
    trace(turn_id, "luyi_add", kind=kind, pinned=important, wrote=ok, text=text[:80])
    return "已写进炉忆（%s%s）：%s" % (
        kind, "，已进根段" if important else "，只在库里，需要时会召回", text[:80])


def run_generate(gen_body, turn_id, max_rounds=3):
    """生成，并就地代理 luyi_search：这个工具永远不转给前端。"""
    mem = find_plugin("memory")
    trace(turn_id, "luyi_dbg", has_mem=bool(mem), n_tools=len(gen_body.get("tools") or []))
    obj = None
    for _ in range(max_rounds):
        obj, err = call_upstream_json(gen_body)
        if err:
            return None, err
        try:
            msg = obj["choices"][0]["message"]
        except Exception:
            return obj, None
        tcs = msg.get("tool_calls") or []
        trace(turn_id, "luyi_seen", n=len(tcs), names=[((t.get("function") or {}).get("name")) for t in tcs])
        ours = set(OUR_TOOLS)
        mine = [tc for tc in tcs
                if ((tc.get("function") or {}).get("name") in ours)]
        if not mine or not mem:
            return obj, None

        keep, results = [], []
        for tc in mine:
            fn = tc.get("function") or {}
            tname = fn.get("name")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            if tname == "luyi_add":
                keep.append(tc)
                results.append((tc.get("id"), do_luyi_add(args, turn_id), []))
                continue
            if tname != "luyi_search":
                keep.append(tc)
                results.append((tc.get("id"),
                                do_luyi_admin(tname, args, turn_id), []))
                continue
            q = str(args.get("query") or "").strip()
            pl = CFG["pipeline"]
            try:
                hops = max(1, min(3, int(args.get("hops") or pl.get("luyi_hops") or 2)))
            except Exception:
                hops = int(pl.get("luyi_hops") or 2)
            kk = int(pl.get("luyi_k") or 6)
            bud = int(pl.get("luyi_budget") or 1200)
            ms = float(pl.get("luyi_min_score") or 0.2)
            text, items = "", []
            if q:
                try:
                    text, items = mem.recall([q], hops, kk, bud, ms)
                except Exception:
                    text = ""
            keep.append(tc)
            results.append((tc.get("id"), text, items))
            trace(turn_id, "luyi_tool", query=q, hops=hops,
                  n=len(items), chars=len(text or ""))

        gen_body["messages"].append({
            "role": "assistant", "content": msg.get("content") or "",
            "tool_calls": keep})
        for cid, text, items in results:
            gen_body["messages"].append({
                "role": "tool", "tool_call_id": cid,
                "content": text or "（炉忆里没有找到相关的，说不知道就行）"})
    obj, err = call_upstream_json(gen_body)
    return obj, err

def do_review(draft, turn_id, ctx=None):
    crit = find_plugin("critic")
    if not crit:
        return draft, False
    try:
        if not crit.should(draft, ctx):
            return draft, False
    except Exception:
        return draft, False
    t0 = time.time()
    try:
        res = crit.review(draft, ctx, call_upstream_json)
        new_text, changed, applied = (res + (None,))[:3] if len(res) == 2 else res
    except Exception as e:
        trace(turn_id, "review_error", err="%s" % e, tb=traceback.format_exc()[-600:])
        return draft, False
    trace(turn_id, "review", ms=int((time.time() - t0) * 1000),
          changed=changed, applied=applied,
          before=len(draft), after=len(new_text or ""),
          diff=(len(new_text or "") - len(draft)))
    if changed and new_text:
        return new_text, True
    return draft, False


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Server(ThreadingHTTPServer):
    """同一端口同时说 HTTP 和 HTTPS：看第一字节是不是 TLS ClientHello。"""
    daemon_threads = True
    allow_reuse_address = True
    ssl_ctx = None

    def get_request(self):
        conn, addr = self.socket.accept()
        try:
            conn.settimeout(15)
            first = conn.recv(1, socket.MSG_PEEK)
        except Exception:
            return conn, addr
        if first == b"\x16" and self.ssl_ctx is not None:
            try:
                conn = self.ssl_ctx.wrap_socket(conn, server_side=True)
            except Exception as e:
                trace("-", "tls_handshake_fail", err=str(e)[:120])
                return conn, addr
        try:
            conn.settimeout(None)
        except Exception:
            pass
        return conn, addr


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Harness/0.1"

    # ---- 基础 ----
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(payload)
        except Exception:
            pass

    def _read_body(self):
        n = self.headers.get("Content-Length")
        if n:
            try:
                return self.rfile.read(int(n))
            except Exception:
                return b""
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            data = b""
            while True:
                line = self.rfile.readline().strip()
                try:
                    size = int(line.split(b";")[0], 16)
                except Exception:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                data += self.rfile.read(size)
                self.rfile.readline()
            return data
        return b""

    # ---- GET ----
    def do_GET(self):
        path = urlparse.urlparse(self.path).path
        if path in ("/health", "/", "/v1/health"):
            return self._send(200, {
                "ok": True,
                "mode": CFG["pipeline"]["mode"],
                "upstream": CFG["upstream"]["base_url"],
                "plugins": [getattr(p, "name", "?") for p in PLUGINS],
                "version": "0.1",
            })
        if path == "/v1/models":
            ms = CFG["server"].get("models") or []
            return self._send(200, {"object": "list", "data": [
                {"id": m, "object": "model", "created": 0, "owned_by": "harness"} for m in ms
            ]})
        if path in ("/_harness/ui", "/ui", "/_harness/console", "/console"):
            fp = os.path.join(HERE, "ui.html")
            if not os.path.exists(fp):
                return self._send(404, {"error": "ui.html 不在"})
            with open(fp, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass
            return
        if path == "/_harness/models":
            q = urlparse.parse_qs(urlparse.urlparse(self.path).query)
            key = (q.get("refresh") or [""])[0]
            return self._probe_models(key == "1")
        if path == "/_harness/state":
            return self._send(200, state_payload())
        if path == "/_harness/skill/raw":
            q = urlparse.parse_qs(urlparse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            return self._skill_read(name)
        if path == "/_harness/memory":
            return self._send(200, memory_payload())
        if path == "/_harness/catalog":
            return self._send(200, catalog())
        if path == "/_harness/plugins":
            return self._send(200, plugins_payload())
        if path == "/_harness/clientlog":
            return self._send(200, {"ok": True})
        if path == "/_harness/logs":
            q = urlparse.parse_qs(urlparse.urlparse(self.path).query)
            n = int((q.get("n") or ["30"])[0])
            return self._send(200, {"lines": tail_trace(n)})
        if path == "/_harness/latest":
            return self._send(200, {"raw": latest_raw()})
        if path.startswith("/_harness/raw/"):
            tid = path.rsplit("/", 1)[-1]
            return self._send(200, {"raw": read_raw(tid)})
        return self._send(404, {"error": {"message": "no route: " + path}})

    # ---- POST ----
    def do_POST(self):
        path = urlparse.urlparse(self.path).path
        raw = self._read_body()
        if path == "/_harness/reload":
            load_config()
            load_plugins()
            return self._send(200, {"ok": True,
                                    "plugins": [getattr(p, "name", "?") for p in PLUGINS]})
        if path == "/_harness/clientlog":
            try:
                body = json.loads(raw.decode("utf-8", "replace") or "{}")
            except Exception:
                body = {}
            trace("-", "client_error", msg=str(body.get("msg"))[:300],
                  src=str(body.get("src"))[:120], line=body.get("line"),
                  col=body.get("col"))
            return self._send(200, {"ok": True})
        if path == "/_harness/ping":
            return self._ping_upstream(raw)
        if path == "/_harness/memory":
            return self._memory_op(raw)
        if path == "/_harness/plugins":
            return self._plugin_toggle(raw)
        if path == "/_harness/catalog":
            return self._catalog_toggle(raw)
        if path == "/_harness/models":
            return self._models_set(raw)
        if path == "/_harness/skill":
            return self._skill_toggle(raw)
        if path == "/_harness/skill/test":
            return self._skill_test(raw)
        if path == "/_harness/skill/save":
            return self._skill_save(raw)
        if path == "/_harness/skill/delete":
            return self._skill_delete(raw)
        if path == "/_harness/preset":
            return self._preset_apply(raw)
        if path == "/_harness/config":
            return self._config_set(raw)
        if not path.endswith("/chat/completions"):
            return self._send(404, {"error": {"message": "no route: " + path}})
        self._chat(raw)

    # ---- 主流程 ----
    def _chat(self, raw):
        t0 = time.time()
        turn_id = "%06x" % (int(time.time() * 1000) & 0xFFFFFF)
        try:
            body = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return self._send(400, {"error": {"message": "body is not json"}})

        save_raw(turn_id, raw, "req")
        mode = CFG["pipeline"]["mode"]
        trace(turn_id, "request_in", mode=mode, model=body.get("model"),
              stream=bool(body.get("stream")), n_msg=len(body.get("messages") or []),
              n_tools=len(body.get("tools") or []), bytes=len(raw))

        # ---- record：透明代理，只录不改 ----
        if mode == "record":
            return self._proxy(body, turn_id)

        # ---- assisted：三趟 ----
        try:
            self._assisted(body, turn_id, t0)
        except Exception as e:
            trace(turn_id, "fatal", err="%s" % e, tb=traceback.format_exc()[-1500:])
            self._send(500, {"error": {"message": "harness internal: %s" % e}})

    def _proxy(self, body, turn_id):
        cfg = CFG["upstream"]
        base = (cfg.get("base_url") or "").rstrip("/")
        if not base:
            return self._send(502, {"error": {"message": "upstream.base_url 未配置"}})
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urlrequest.Request(base + "/chat/completions", data=data,
                                 headers=_up_headers(), method="POST")
        try:
            resp = urlrequest.urlopen(req, timeout=cfg.get("timeout", 180))
        except urlerror.HTTPError as e:
            raw = e.read()
            trace(turn_id, "upstream_error", code=e.code,
                  body=raw[:800].decode("utf-8", "replace"))
            return self._send(e.code, raw, e.headers.get("Content-Type", "application/json"))
        except Exception as e:
            trace(turn_id, "upstream_unreachable", err="%s" % e)
            return self._send(502, {"error": {"message": "upstream unreachable: %s" % e}})

        ctype = resp.headers.get("Content-Type") or "application/json"
        self.send_response(resp.status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.close_connection = True

        head = bytearray()
        total = 0
        while True:
            try:
                chunk = resp.read(2048)
            except Exception:
                break
            if not chunk:
                break
            total += len(chunk)
            if len(head) < 8192:
                head.extend(chunk[:8192 - len(head)])
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except Exception:
                break
        trace(turn_id, "upstream_done", bytes=total,
              head=head[:500].decode("utf-8", "replace"))

    def _assisted(self, body, turn_id, t0):
        prefix = static_prefix()
        user_text = last_user_text(body.get("messages") or [])

        ctx = {"body": body, "prefix": prefix, "user_text": user_text,
               "recalled": "", "draft": "", "final": ""}
        ctx = run_stages("before_probe", ctx, turn_id)

        # 同一逻辑轮内（Operit 每跑一次工具就重发一次），探和汲只跑一次
        fp = turn_fingerprint(body) if CFG["pipeline"].get("reuse_turn", True) else None
        cached = turn_cache_get(fp) if fp else None
        if cached:
            plan = cached.get("plan")
            recalled = cached.get("recalled") or ""
            trace(turn_id, "turn_reuse", fp=fp,
                  recalled_chars=len(recalled), n_msg=len(body.get("messages") or []))
        else:
            plan = do_plan(body, prefix, ctx.get("user_text") or user_text, turn_id)
            ctx["plan"] = plan
            ctx = run_stages("after_probe", ctx, turn_id)
            recalled, _items, _stat = do_recall_filtered(plan, turn_id)
            ctx["recalled"] = recalled or ""
            ctx = run_stages("after_recall", ctx, turn_id)
            recalled = ctx.get("recalled") or ""
            if fp:
                turn_cache_put(fp, plan, recalled)

        ctx["plan"] = plan
        ctx["recalled"] = recalled

        gen_body = json.loads(json.dumps(body))
        ctx = run_stages("before_generate", ctx, turn_id)
        gen_body["messages"] = assemble(ctx.get("body") or body, prefix, recalled)
        gen_body["stream"] = False
        gen_body.pop("stream_options", None)

        # 工具门控：某些工具和蔓桥的职责重叠，拿掉它们，模型就不会去走岔路
        blocked = [str(x) for x in (CFG["pipeline"].get("block_tools") or [])]
        dropped = []
        if blocked and gen_body.get("tools"):
            kept = []
            for t in gen_body["tools"]:
                nm = ((t or {}).get("function") or {}).get("name")
                if nm in blocked:
                    dropped.append(nm)
                else:
                    kept.append(t)
            if kept:
                gen_body["tools"] = kept
            else:
                gen_body.pop("tools", None)
                gen_body.pop("tool_choice", None)
        if dropped:
            trace(turn_id, "tools_gated", dropped=dropped, left=len(gen_body.get("tools") or []))

        # 自家的记忆工具：只在本就带 tools 的场合挂上去
        if gen_body.get("tools") and CFG["pipeline"].get("luyi_tool", True):
            gen_body["tools"] = list(gen_body["tools"]) + luyi_tools()

        obj, err = run_generate(gen_body, turn_id)
        if err:
            code = 502
            m = re.search(r"HTTP (\d{3})", err or "")
            if m:
                c = int(m.group(1))
                if 400 <= c <= 599:
                    code = c
            trace(turn_id, "generate_error", err=err, code=code)
            return self._send(code, {"error": {"message": "upstream: %s" % err}})

        try:
            choice = obj["choices"][0]
            message = dict(choice.get("message") or {})
        except Exception:
            trace(turn_id, "generate_bad", obj=str(obj)[:400])
            return self._send(502, {"error": {"message": "bad upstream shape"}})

        draft = message.get("content") or ""
        has_tools = bool(message.get("tool_calls"))

        ctx["draft"] = draft
        ctx = run_stages("after_generate", ctx, turn_id)
        draft = ctx.get("draft") or draft

        final = draft
        if not has_tools and draft:
            sys_text = "\n".join(
                m.get("content") for m in (body.get("messages") or [])
                if m.get("role") == "system" and isinstance(m.get("content"), str))
            final, changed = do_review(draft, turn_id,
                                      {"system": sys_text, "turn_id": turn_id})
            if changed:
                message["content"] = final

        u = obj.get("usage") or {}
        trace(turn_id, "deliver", ms=int((time.time() - t0) * 1000),
              draft_chars=len(draft), final_chars=len(final),
              recalled_chars=len(recalled or ""), tool_calls=has_tools,
              prompt=u.get("prompt_tokens"),
              hit=u.get("prompt_cache_hit_tokens"),
              miss=u.get("prompt_cache_miss_tokens"),
              out_tok=u.get("completion_tokens"))

        ctx["final"] = final
        ctx = run_stages("before_deliver", ctx, turn_id)
        final = ctx.get("final") or final
        if final != draft:
            message["content"] = final

        # 每轮自动落一笔：细节不靠模型记得，靠这里记下
        if not has_tools and CFG["pipeline"].get("auto_ingest", True):
            try:
                au = last_user_text(body.get("messages") or [])
                if au and final:
                    cap = int(CFG["pipeline"].get("auto_ingest_chars") or 2000)
                    rec = "[他说] " + au[:cap // 2] + "\n[她答] " + final[:cap]

                    def _bg(txt=rec):
                        try:
                            import subprocess
                            mem_dir = (CFG.get("memory_luyi") or {}).get("mem_dir") or os.path.join(HERE, "memanvil")
                            subprocess.run(["python3", "mem.py", "add", txt],
                                           cwd=mem_dir, capture_output=True, timeout=30)
                        except Exception:
                            pass

                    threading.Thread(target=_bg, daemon=True).start()
                    trace(turn_id, "auto_ingest", chars=len(rec))
            except Exception as e:
                trace(turn_id, "auto_ingest_err", err="%s" % e)

        if body.get("stream"):
            return self._sse_message(message, obj.get("model") or body.get("model"), turn_id)
        message.pop("reasoning_content", None) if CFG.get("pipeline", {}).get("strip_reasoning") else None
        out = {
            "id": "chatcmpl-%s" % turn_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": obj.get("model") or body.get("model"),
            "choices": [{"index": 0, "message": message,
                         "finish_reason": choice.get("finish_reason") or "stop"}],
            "usage": obj.get("usage") or {},
        }
        return self._send(200, out)

    def _sse_message(self, message, model, turn_id):
        cid = "chatcmpl-%s" % turn_id
        created = int(time.time())

        def emit(delta, finish=None):
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                     "model": model,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
            try:
                self.wfile.flush()
            except Exception:
                pass

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.close_connection = True

        try:
            emit({"role": "assistant", "content": ""})
            rc = message.get("reasoning_content")
            if isinstance(rc, str) and rc:
                emit({"reasoning_content": rc})
            if message.get("tool_calls"):
                emit({"tool_calls": message["tool_calls"]})
            text = message.get("content") or ""
            step = max(1, int(CFG["pipeline"].get("stream_chunk") or 12))
            delay = float(CFG["pipeline"].get("stream_delay") or 0)
            for i in range(0, len(text), step):
                emit({"content": text[i:i + step]})
                if delay > 0:
                    time.sleep(delay)
            # 有 tool_calls 时必须是 tool_calls，否则客户端不会去执行工具
            emit({}, "tool_calls" if message.get("tool_calls") else "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except Exception:
            pass


    # ---- 控制台接口 ----
    def _memory_op(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        op = str(body.get("op") or "")
        d = mem_store()

        if op == "add":
            text = (body.get("text") or "").strip()
            if not text:
                return self._send(400, {"error": "need text"})
            kind = body.get("kind") or "fact"
            pin_it = bool(body.get("pin", True))
            ok = mem_write_luyi(text)
            if pin_it:
                if not any((x.get("text") or "") == text for x in d["pin"]):
                    d["pin"].append({"id": "%d" % int(time.time() * 1000),
                                      "text": text[:400], "kind": kind})
                    mem_save(d)
            try:
                os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
            except Exception:
                pass
            trace("-", "mem_add", wrote=ok, pinned=pin_it, text=text[:80])
            return self._send(200, {"ok": True, "wrote_luyi": ok, "pin": d["pin"]})

        if op == "propose":
            text = (body.get("text") or "").strip()
            if not text:
                return self._send(400, {"error": "need text"})
            it = {"id": "%d" % int(time.time() * 1000), "text": text[:400],
                  "kind": body.get("kind") or "fact",
                  "why": (body.get("why") or "")[:200],
                  "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
            # 入库永远直接；但根段是每一轮都背着的东西，只收重要的
            important = (it["kind"] in ("pref", "decision")) or bool(body.get("pin"))
            it["pinned"] = important
            if important:
                d["pin"].append({"id": it["id"], "text": it["text"], "kind": it["kind"]})
            d.setdefault("log", []).append(it)
            d["log"] = d["log"][-200:]
            mem_save(d)
            w = mem_write_luyi(it["text"])
            trace("-", "mem_propose", id=it["id"], text=text[:80], wrote=w)
            return self._send(200, {"ok": True, "item": it, "wrote_luyi": w,
                                    "pin": d["pin"]})

        if op == "approve":
            pid = str(body.get("id") or "")
            hit = None
            for it in d["pending"]:
                if str(it.get("id")) == pid:
                    hit = it
                    break
            if not hit:
                return self._send(404, {"error": "no such pending"})
            d["pending"] = [x for x in d["pending"] if str(x.get("id")) != pid]
            d["pin"].append({"id": pid, "text": hit["text"], "kind": hit.get("kind")})
            mem_save(d)
            ok = mem_write_luyi(hit["text"])
            trace("-", "mem_approve", id=pid, wrote=ok)
            return self._send(200, {"ok": True, "wrote_luyi": ok, "pin": d["pin"]})

        if op == "reject":
            pid = str(body.get("id") or "")
            d["pending"] = [x for x in d["pending"] if str(x.get("id")) != pid]
            mem_save(d)
            trace("-", "mem_reject", id=pid)
            return self._send(200, {"ok": True, "pending": d["pending"]})

        if op == "promote":
            pid = str(body.get("id") or "")
            hit = None
            for x in d.get("log") or []:
                if str(x.get("id")) == pid:
                    hit = x
                    break
            if not hit:
                return self._send(404, {"error": "no such log"})
            if not any((q.get("text") or "") == hit["text"] for q in d["pin"]):
                d["pin"].append({"id": pid, "text": hit["text"],
                                  "kind": hit.get("kind") or "fact"})
            for x in d.get("log") or []:
                if str(x.get("id")) == pid:
                    x["pinned"] = True
            mem_save(d)
            drop_lt_cache()
            trace("-", "mem_promote", id=pid)
            return self._send(200, {"ok": True, "pin": d["pin"]})

        if op == "demote":
            pid = str(body.get("id") or "")
            d["pin"] = [x for x in d["pin"] if str(x.get("id")) != pid]
            for x in d.get("log") or []:
                if str(x.get("id")) == pid:
                    x["pinned"] = False
            mem_save(d)
            drop_lt_cache()
            trace("-", "mem_demote", id=pid)
            return self._send(200, {"ok": True, "pin": d["pin"]})

        if op == "pin":
            text = (body.get("text") or "").strip()
            on = bool(body.get("on"))
            if on:
                if not any((p.get("text") or "") == text for p in d["pin"]):
                    d["pin"].append({"id": "%d" % int(time.time() * 1000),
                                      "text": text[:400], "kind": "pin"})
            else:
                d["pin"] = [p for p in d["pin"] if (p.get("text") or "") != text]
            mem_save(d)
            try:
                os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
            except Exception:
                pass
            return self._send(200, {"ok": True, "pin": d["pin"]})

        if op == "mute":
            mid = str(body.get("id") or "")
            on = bool(body.get("on"))
            if not mid:
                return self._send(400, {"error": "need id"})
            if on and mid not in d["mute"]:
                d["mute"].append(mid)
            if not on:
                d["mute"] = [x for x in d["mute"] if str(x) != mid]
            mem_save(d)
            try:
                os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
            except Exception:
                pass
            drop_lt_cache()
            trace("-", "mem_mute", id=mid, on=on)
            return self._send(200, {"ok": True, "mute": d["mute"]})

        if op == "forget":
            mid = str(body.get("id") or "")
            d["pin"] = [x for x in d["pin"] if str(x.get("id")) != mid]
            if mid not in d["mute"]:
                d["mute"].append(mid)
            mem_save(d)
            trace("-", "mem_forget", id=mid)
            return self._send(200, {"ok": True})

        if op == "preskill":
            path = str(body.get("path") or "")
            on = bool(body.get("on"))
            if not path:
                return self._send(400, {"error": "need path"})
            lt = CFG.setdefault("longterm", {})
            ls = [x for x in (lt.get("skills") or []) if x != path]
            if on:
                ls.append(path)
            lt["skills"] = ls
            save_config()
            try:
                os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
            except Exception:
                pass
            trace("-", "preskill", path=path, on=on)
            return self._send(200, {"ok": True, "preskills": ls})

        if op == "rebuild":
            try:
                os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
            except Exception:
                pass
            trace("-", "mem_rebuild")
            return self._send(200, {"ok": True, "root": memory_payload()})

        return self._send(400, {"error": "unknown op: " + op})

    def _skill_read(self, name):
        crit = find_plugin("critic")
        if not crit:
            return self._send(404, {"error": "no critic"})
        for s in getattr(crit, "skills", []):
            if s.name == name:
                try:
                    with open(s.path, "r", encoding="utf-8") as f:
                        return self._send(200, {"name": s.name, "file": s.path, "content": f.read()})
                except Exception as e:
                    return self._send(500, {"error": "%s" % e})
        return self._send(404, {"error": "not found: " + name})

    def _skill_save(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        name = re.sub(r"[^a-zA-Z0-9_\-一-鿿]", "", str(body.get("name") or "").strip())
        content = body.get("content") or ""
        if not name or not content.strip():
            return self._send(400, {"error": "need name and content"})
        sdir = os.path.join(HERE, "skills")
        os.makedirs(sdir, exist_ok=True)
        target = os.path.join(sdir, name + ".md")
        # 如果已存在同名 skill，写回原文件
        crit = find_plugin("critic")
        if crit:
            for s in getattr(crit, "skills", []):
                if s.name == name:
                    target = s.path
                    break
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        skills_list = CFG["critic"].setdefault("skills", [])
        if target not in skills_list:
            skills_list.append(target)
        CFG["critic"].setdefault("skill_states", {})[name] = True
        save_config()
        load_plugins()
        try:
            os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
        except Exception:
            pass
        trace("-", "skill_save", name=name, file=target, chars=len(content))
        return self._send(200, {"ok": True, "name": name, "file": target})

    def _skill_delete(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        name = str(body.get("name") or "").strip()
        if not name:
            return self._send(400, {"error": "need name"})
        crit = find_plugin("critic")
        removed = None
        if crit:
            for s in getattr(crit, "skills", []):
                if s.name == name:
                    removed = s.path
                    break
        if removed:
            CFG["critic"]["skills"] = [p for p in (CFG["critic"].get("skills") or []) if p != removed]
            (CFG["critic"].get("skill_states") or {}).pop(name, None)
            save_config()
            load_plugins()
            trace("-", "skill_delete", name=name, file=removed)
        return self._send(200, {"ok": True, "removed": removed})

    def _probe_models(self, refresh=False):
        cache = os.path.join(CACHE_DIR, "models.json")
        if not refresh and os.path.exists(cache):
            try:
                with open(cache, "r", encoding="utf-8") as f:
                    obj = json.load(f)
                if obj.get("base") == CFG["upstream"]["base_url"]:
                    return self._send(200, obj)
            except Exception:
                pass
        models, err = probe_upstream_models()
        if err:
            trace("-", "models_probe_fail", err=err[:200])
            return self._send(200, {"ok": False, "error": err,
                                    "base": CFG["upstream"]["base_url"],
                                    "models": [], "enabled": CFG["server"].get("models") or []})
        out = {"ok": True, "base": CFG["upstream"]["base_url"],
               "models": [models[k] for k in sorted(models)],
               "enabled": CFG["server"].get("models") or [],
               "ts": int(time.time())}
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
        except Exception:
            pass
        trace("-", "models_probe_ok", n=len(out["models"]))
        return self._send(200, out)

    def _preset_apply(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        preset = str(body.get("preset") or "").strip()
        if preset not in ("work", "alice"):
            return self._send(400, {"error": "preset must be work or alice"})
        if preset == "work":
            CFG["name"] = "蔓桥·work"
            CFG["critic"]["enabled"] = True
            CFG["critic"].setdefault("skill_states", {})["tone"] = True
        else:
            CFG["name"] = "蔓桥·alice"
            CFG["critic"]["enabled"] = True
            CFG["critic"].setdefault("skill_states", {})["bone"] = True
            CFG["pipeline"]["recall_char_budget"] = 1600
            CFG["pipeline"]["recall_k"] = 8
        save_config()
        load_plugins()
        trace("-", "preset_apply", preset=preset)
        return self._send(200, {"ok": True, "preset": preset, "state": state_payload()})

    def _ping_upstream(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            body = {}
        model = str(body.get("model") or "").strip() or             (CFG.get("plan") or {}).get("model") or             (CFG["server"].get("models") or [""])[0]
        if not model:
            return self._send(400, {"ok": False, "error": "还没有模型名"})
        payload = {"model": model, "stream": False, "max_tokens": 8,
                   "messages": [{"role": "user", "content": "ping"}]}
        t0 = time.time()
        obj, err = call_upstream_json(payload, timeout=30)
        ms = int((time.time() - t0) * 1000)
        if err:
            trace("-", "ping_fail", model=model, ms=ms, err=err[:200])
            return self._send(200, {"ok": False, "ms": ms, "model": model, "error": err})
        got = ""
        try:
            got = (obj["choices"][0]["message"].get("content") or "")[:60]
        except Exception:
            pass
        trace("-", "ping_ok", model=model, ms=ms)
        return self._send(200, {"ok": True, "ms": ms, "model": model,
                                "reply": got, "upstream": CFG["upstream"]["base_url"]})

    def _models_set(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        act = str(body.get("action") or "enable")
        mid = str(body.get("model") or "").strip()
        cur = list(CFG["server"].get("models") or [])
        if act == "enable" and mid:
            if mid not in cur:
                cur.append(mid)
            else:
                return self._send(200, {"ok": True, "models": cur, "note": "already"})
        elif act == "disable" and mid:
            if len(cur) <= 1 and mid in cur:
                return self._send(200, {"ok": False, "models": cur,
                                        "error": "最后一个模型不能关——Operit 那边会没得选"})
            cur = [m for m in cur if m != mid]
        elif act == "enable_only" and mid:
            cur = [mid]
        elif act == "reset":
            cur = [m for m in (CFG["server"].get("models") or [])]
        else:
            return self._send(400, {"error": "need action enable/disable/enable_only"})
        CFG["server"]["models"] = cur
        save_config()
        trace("-", "models_set", action=act, model=mid, now=cur)
        return self._send(200, {"ok": True, "models": cur})

    def _plugin_toggle(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        name = str(body.get("name") or "")
        if not name:
            return self._send(400, {"error": "need name"})
        on = bool(body.get("enabled"))
        plugins = [p for p in (CFG.get("plugins") or []) if p != name]
        if on and name not in plugins:
            plugins.append(name)
        CFG["plugins"] = plugins
        save_config()
        load_plugins()
        trace("-", "plugin_toggle", name=name, enabled=on)
        return self._send(200, {"ok": True, "plugins": plugins,
                                "loaded": [getattr(p, "name", "?") for p in PLUGINS]})

    def _catalog_toggle(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        path = str(body.get("path") or "")
        if not path:
            return self._send(400, {"error": "need path"})
        on = bool(body.get("on"))
        skills = [x for x in (CFG["critic"].get("skills") or []) if x != path]
        if on:
            skills.append(path)
        CFG["critic"]["skills"] = skills
        save_config()
        load_plugins()
        trace("-", "catalog_toggle", path=path, on=on)
        return self._send(200, {"ok": True, "skills": skills})

    def _skill_toggle(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        name = str(body.get("name") or "")
        if not name:
            return self._send(400, {"error": "need name"})
        en = bool(body.get("enabled"))
        states = CFG["critic"].setdefault("skill_states", {})
        states[name] = en
        save_config()
        load_plugins()
        try:
            os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
        except Exception:
            pass
        trace("-", "skill_toggle", name=name, enabled=en)
        return self._send(200, {"ok": True, "states": states})

    def _config_set(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        pth = str(body.get("path") or "")
        if not pth:
            return self._send(400, {"error": "need path"})
        keys = pth.split(".")
        node = CFG
        for k in keys[:-1]:
            if k not in node or not isinstance(node[k], dict):
                return self._send(400, {"error": "bad path: " + pth})
            node = node[k]
        val = body.get("value")
        if pth == "upstream.api_key":
            if not str(val or "").strip():
                return self._send(200, {"ok": True, "path": pth, "skipped": "empty key"})
            val = str(val).strip()
        if pth == "upstream.base_url":
            val = str(val or "").strip().rstrip("/")
            if val and not val.endswith("/v1"):
                val = val + "/v1"
        node[keys[-1]] = val
        save_config()
        load_plugins()
        try:
            os.remove(os.path.join(LOG_DIR, "longterm.cache.json"))
        except Exception:
            pass
        trace("-", "config_set", path=pth, value=body.get("value"))
        return self._send(200, {"ok": True, "path": pth,
                                "value": node[keys[-1]]})

    def _skill_test(self, raw):
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        text = body.get("text") or ""
        if not text.strip():
            return self._send(400, {"error": "need text"})
        only = body.get("skill")
        crit = find_plugin("critic")
        if not crit:
            return self._send(400, {"error": "no critic plugin"})
        ctx = {"system": body.get("system") or "", "turn_id": "test", "force": True}
        saved = list(getattr(crit, "skills", []))
        try:
            if only:
                crit.skills = [s for s in saved if s.name == only]
            picked = [s.name for s in crit.select(text, ctx)]
            if not picked:
                return self._send(200, {"selected": [], "applied": [],
                                        "changed": False, "text": text,
                                        "note": "没有判据命中（被条件筛掉或全关）"})
            new_text, changed, applied = crit.review(text, ctx, call_upstream_json)
            return self._send(200, {
                "selected": picked, "applied": applied, "changed": changed,
                "before_chars": len(text), "after_chars": len(new_text or ""),
                "text": new_text or text,
            })
        except Exception as e:
            return self._send(500, {"error": "%s" % e})
        finally:
            crit.skills = saved


# --------------------------------------------------------------------------- #
# 日志读取
# --------------------------------------------------------------------------- #
def save_config():
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(CFG, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        trace("-", "config_save_fail", err="%s" % e)
        return False


def _mask_key(k):
    k = (k or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "****"
    return k[:3] + "…" + k[-4:]


def state_payload():
    crit = find_plugin("critic")
    return {
        "name": CFG.get("name") or "蔓桥",
        "mode": CFG["pipeline"]["mode"],
        "upstream": CFG["upstream"]["base_url"],
        "upstream_key_set": bool((CFG["upstream"].get("api_key") or "").strip()),
        "upstream_key_mask": _mask_key(CFG["upstream"].get("api_key") or ""),
        "upstream_timeout": CFG["upstream"].get("timeout", 180),
        "plan_model": (CFG.get("plan") or {}).get("model") or "",
        "critic_model": (CFG.get("critic") or {}).get("model") or "",
        "server_models": CFG["server"].get("models") or [],
        "enabled_models": CFG["server"].get("models") or [],
        "plugins": [getattr(p, "name", "?") for p in PLUGINS],
        "critic_enabled": bool(CFG["critic"].get("enabled")),
        "skills": crit.describe() if (crit and hasattr(crit, "describe")) else [],
        "pipeline": CFG["pipeline"],
        "plan": CFG.get("plan") or {},
        "longterm": CFG.get("longterm") or {},
        "critic": {k: v for k, v in (CFG.get("critic") or {}).items()
                   if k not in ("skills", "skill_states")},
        "skill_states": CFG["critic"].get("skill_states") or {},
        "recent": tail_trace(60),
    }


def tail_trace(n=30):
    p = os.path.join(LOG_DIR, "trace-%s.jsonl" % time.strftime("%Y%m%d"))
    if not os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            lines = f.readlines()[-n:]
        return [json.loads(x) for x in lines if x.strip()]
    except Exception:
        return []


def latest_raw():
    try:
        fs = sorted([os.path.join(RAW_DIR, f) for f in os.listdir(RAW_DIR)
                     if "-req-" in f])
        if not fs:
            return None
        with open(fs[-1], "r", encoding="utf-8", errors="replace") as f:
            return {"file": os.path.basename(fs[-1]), "body": f.read()[:20000]}
    except Exception as e:
        return {"error": "%s" % e}


def read_raw(turn_id):
    try:
        for f in os.listdir(RAW_DIR):
            if turn_id in f:
                with open(os.path.join(RAW_DIR, f), "r", encoding="utf-8", errors="replace") as fh:
                    return {"file": f, "body": fh.read()[:20000]}
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
def main():
    load_config()
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(RAW_DIR, exist_ok=True)
    load_plugins()
    host = CFG["server"]["host"]
    port = int(CFG["server"]["port"])
    cert = os.path.join(HERE, "tls", "cert.pem")
    key = os.path.join(HERE, "tls", "key.pem")
    tls_on = False
    if os.path.exists(cert) and os.path.exists(key):
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            Server.ssl_ctx = ctx
            tls_on = True
        except Exception as e:
            trace("-", "tls_load_fail", err="%s" % e)

    srv = Server((host, port), Handler)
    banner = ("[harness] %s:%s  http+%s  mode=%s  plugins=%s  upstream=%s"
              % (host, port, "https" if tls_on else "no-tls", CFG["pipeline"]["mode"],
                 ",".join(getattr(p, "name", "?") for p in PLUGINS) or "-",
                 CFG["upstream"]["base_url"] or "(未配置)"))
    print(banner, flush=True)
    trace("-", "boot", port=port, mode=CFG["pipeline"]["mode"])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[harness] bye", flush=True)


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    main()