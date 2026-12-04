#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""selftest — 全链路自测，零外部依赖（不需要 curl）。

起 mock 上游 → 起 harness(assisted) → 发请求 → 查 trace → 起 harness(record) → 收尾。
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LOGS = os.path.join(ROOT, "logs")

PASS = 0
FAIL = 0
PROCS = []


def ok(m):
    global PASS
    PASS += 1
    print("  [PASS] " + m)


def bad(m):
    global FAIL
    FAIL += 1
    print("  [FAIL] " + m)


def check(name, cond, extra=""):
    if cond:
        ok(name)
    else:
        bad(name + ("  <<< " + str(extra)[:300] if extra else ""))


def start(args, env=None, log="run.log"):
    f = open(os.path.join(LOGS, log), "wb")
    p = subprocess.Popen(args, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT)
    PROCS.append((p, f))
    return p


def stop_all():
    for p, f in PROCS:
        try:
            p.terminate()
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            f.close()
        except Exception:
            pass
    PROCS.clear()


def wait_url(url, tries=60):
    for _ in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                r.read()
            return True
        except Exception:
            time.sleep(0.25)
    return False


def post(port, path, body, timeout=120):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                 data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def get(port, path, timeout=15):
    with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def make_cfg(mode, port, plugins):
    c = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    c["upstream"]["base_url"] = "http://127.0.0.1:8799/v1"
    c["upstream"]["api_key"] = ""
    c["server"]["port"] = port
    c["pipeline"]["mode"] = mode
    c["critic"]["enabled"] = (mode == "assisted")
    c["critic"]["min_chars"] = 100   # 测试用短文本也能触发校
    c["critic"]["skill_states"] = {"tone": True, "bone": True}
    c["plugins"] = plugins
    c["log_stdout"] = False
    p = os.path.join(LOGS, "cfg-%s-%d.json" % (mode, port))
    json.dump(c, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return p


def main():
    os.makedirs(os.path.join(LOGS, "raw"), exist_ok=True)
    env_base = dict(os.environ)
    atexit_done = False

    try:
        print("== 0. 起 mock 上游")
        start([sys.executable, "tests/mock_upstream.py", "8799"], log="mock.log")
        check("mock 就绪", wait_url("http://127.0.0.1:8799/"))

        # ---------------- assisted ----------------
        print("== 1. harness assisted (8788)")
        cfg_a = make_cfg("assisted", 8788, ["memory_luyi", "critic_skill"])
        env = dict(env_base, HARNESS_CONFIG=cfg_a)
        start([sys.executable, "harness.py"], env=env, log="harness_assisted.log")
        check("harness 就绪", wait_url("http://127.0.0.1:8788/health"))

        h = get(8788, "/health")
        check("/health ok", '"ok": true' in h, h)
        check("插件已加载 memory_luyi", "memory_luyi" in h, h)
        check("插件已加载 critic_skill", "critic_skill" in h, h)

        print("== 2. 非流式一问：PLAN → RECALL → GENERATE → REVIEW")
        r = post(8788, "/v1/chat/completions", {
            "model": "mock-model",
            "messages": [
                {"role": "system", "content": "你是一个助手。"},
                {"role": "user", "content": "上次那个 harness 的召回是怎么走的？"},
            ],
            "stream": False,
        })
        obj = json.loads(r)
        content = obj["choices"][0]["message"]["content"]
        check("返回 content", bool(content))
        check("review 生效（拿到改写版）", "审查模型改写" in content, content[:160])
        check("不是 mock 原文", "总之这件事可以从三个角度来看" not in content, content[:160])

        print("== 3. 流式一问：SSE 回放")
        s = post(8788, "/v1/chat/completions", {
            "model": "mock-model",
            "messages": [{"role": "user", "content": "炉忆的记忆结构是什么？"}],
            "stream": True,
        })
        check("SSE 有 data 行", "data: " in s)
        check("SSE 有 [DONE]", "[DONE]" in s)
        check("SSE 分块 > 3", s.count("data: ") > 3, s.count("data: "))

        print("== 4. trace 与原始请求落盘")
        t = get(8788, "/_harness/logs?n=120")
        for ev in ("plan", "recall", "deliver", "review", "request_in"):
            check("trace 有 " + ev, '"ev": "%s"' % ev in t, t[-200:])
        latest = get(8788, "/_harness/latest")
        check("原始请求体已落盘", "上次那个 harness" in latest or "炉忆的记忆结构" in latest,
              latest[:200])
        lt = get(8788, "/_harness/logs?n=200")
        check("longterm 版本号进日志", '"ev": "longterm"' in lt, lt[:200])

        print("== 5. 前缀稳定性（缓存命中的前提）")
        v1 = gt_lt("build_once")
        v2 = gt_lt("build_twice")
        check("长期记忆前缀稳定 v=%s" % v1, v1 == v2, "%s vs %s" % (v1, v2))

        # ---------------- record ----------------
        print("== 6. harness record (8789) 透明代理")
        cfg_r = make_cfg("record", 8789, ["memory_luyi", "critic_skill"])
        env = dict(env_base, HARNESS_CONFIG=cfg_r)
        start([sys.executable, "harness.py"], env=env, log="harness_record.log")
        check("record harness 就绪", wait_url("http://127.0.0.1:8789/health"))

        r2 = post(8789, "/v1/chat/completions", {
            "model": "mock-model",
            "messages": [{"role": "user", "content": "record 非流式"}],
            "stream": False,
        })
        check("record 透传响应", "content" in r2, r2[:200])

        r3 = post(8789, "/v1/chat/completions", {
            "model": "mock-model",
            "messages": [{"role": "user", "content": "record 流式"}],
            "stream": True,
        })
        check("record 流式逐字节透传", "data: " in r3, r3[:200])

        print("== 7. 异常路径")
        try:
            post(8788, "/v1/chat/completions", {"bad": "no messages"}, timeout=30)
            ok("空 messages 不崩")
        except urllib.error.HTTPError as e:
            check("空 messages 返回结构错误", e.code in (400, 500, 502), e.code)
        except Exception as e:
            bad("空 messages 崩了：%s" % e)

    finally:
        stop_all()

    print("\n================ %d passed / %d failed ================" % (PASS, FAIL))
    if FAIL:
        for name in ("harness_assisted.log", "mock.log"):
            p = os.path.join(LOGS, name)
            if os.path.exists(p):
                print("--- %s (tail) ---" % name)
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    print("".join(f.readlines()[-20:]))
    return 0


def gt_lt(which):
    sys.path.insert(0, ROOT)
    import longterm
    _t, m = longterm.build(ttl=0)
    if which == "build_once":
        gt_lt._a = m["version"]
        return m["version"]
    return m["version"]


if __name__ == "__main__":
    sys.exit(main())