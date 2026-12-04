#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mock_upstream — 假上游，用来在没有真 API key 的情况下跑通全链路。

它按请求的 system 内容判断执行的是哪一趟：
  含「检索计划器」 → 回一个 retrieval plan
  含「校对/写作规范」 → 回一个 review JSON
  其它               → 回一段长回答（用来触发 review）
支持 stream=true 的 SSE。
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8799

LONG_ANSWER = (
    "这是一段用于测试的回答。它故意写得足够长，好让审查那一趟被触发。"
    "总之这件事可以从三个角度来看。首先，流程是代码强制的；其次，召回是有预算的；"
    "最后，缓存是看前缀的。希望对你有帮助。"
) * 4


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self._json({"ok": True, "mock": True, "port": PORT})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            body = {}

        msgs = body.get("messages") or []
        sys_txt = " ".join(
            m.get("content") or "" for m in msgs
            if m.get("role") == "system" and isinstance(m.get("content"), str)
        )
        user_txt = " ".join(
            m.get("content") or "" for m in msgs
            if m.get("role") == "user" and isinstance(m.get("content"), str)
        )

        if "检索计划器" in sys_txt:
            content = json.dumps(
                {"need": True, "queries": ["炉忆 记忆 结构", "harness 召回"],
                 "hops": 2, "k": 4}, ensure_ascii=False)
            kind = "plan"
        elif "校对" in sys_txt or "写作规范" in sys_txt or "判据" in sys_txt:
            src = user_txt[3:].lstrip("\n") if user_txt.startswith("原文：") else user_txt
            cleaned = (src.replace("总之这件事可以从三个角度来看。", "")
                          .replace("希望对你有帮助。", ""))
            content = json.dumps(
                {"changed": True, "text": "（审查模型改写后的版本）" + cleaned},
                ensure_ascii=False)
            kind = "review"
        else:
            content = LONG_ANSWER
            kind = "answer"

        model = body.get("model") or "mock-model"

        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            cid = "mock-stream-1"
            step = 40
            for i in range(0, len(content), step):
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": 0,
                         "model": model,
                         "choices": [{"index": 0,
                                      "delta": {"content": content[i:i + step]},
                                      "finish_reason": None}]}
                self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n")
                                 .encode("utf-8"))
                self.wfile.flush()
            fin = {"id": cid, "object": "chat.completion.chunk", "created": 0,
                   "model": model,
                   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            self.wfile.write(("data: " + json.dumps(fin, ensure_ascii=False) + "\n\n")
                             .encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        self._json({
            "id": "mock-1",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            "_mock_kind": kind,
        })


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    print("[mock] listening 127.0.0.1:%d" % PORT, flush=True)
    srv.serve_forever()