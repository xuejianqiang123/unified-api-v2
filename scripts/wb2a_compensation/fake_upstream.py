#!/usr/bin/env python3
"""本地假端点：仅用于「失败路径」演练，绝不指向真账号。

把 wb2a_compensate.py 的 WB2A_COMP_* base 全部指到本进程后：
  - 豆包详情返回「未签」-> 脚本按红线打一次 sidecar /checkin -> 本端回 710010702 -> 脚本停不重试
  - workbuddy 签到 / 刷新一律业务失败 -> 脚本如实报 fail、零重试
所有命中以 JSONL 追加到 hits 文件，供演练记录断言「写尝试恰好 N 次」。

用法：
  python fake_upstream.py --port 18099 --hits <hits.jsonl> [--checked] [--refresh-ok]
    --checked     详情返回 checked_in_today=true（验证只读守卫拦下写）
    --refresh-ok  刷新返回成功信封（验证 token 轮换落盘路径；默认失败）
仅监听 127.0.0.1。演练专用，不属于运行时依赖。
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

ARGS = None
HITS = None


def record(method: str, path: str) -> None:
    row = {"method": method, "path": path}
    line = json.dumps(row, ensure_ascii=False)
    print("[fake] " + line, flush=True)
    if HITS:
        with open(HITS, "a", encoding="utf-8") as f:
            f.write(line + "\n")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, doc: dict) -> None:
        raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        record("GET", self.path)
        if self.path.startswith("/healthz"):
            self._send(200, {"ok": True})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        record("POST", self.path)
        length = int(self.headers.get("Content-Length") or 0)
        _ = self.rfile.read(length) if length else b""
        if self.path.startswith("/checkin"):
            # 豆包 710010702 未根治场景：业务拒绝、data 空（红线：不重试）
            self._send(200, {"account": "fake", "status": 200, "data": None,
                             "error": "上游业务码 710010702: 系统错误"})
            return
        if "daily-checkin" in self.path:
            self._send(200, {"code": 7, "msg": "fake upstream boom", "data": None})
            return
        if "get-user-resource" in self.path:
            self._send(200, {"code": 7, "msg": "fake resource boom", "data": None})
            return
        if "token/refresh" in self.path:
            if ARGS.refresh_ok:
                self._send(200, {"code": 0, "msg": "ok", "data": {
                    "accessToken": "fake-at-" + "x" * 16,
                    "refreshToken": "fake-rt-" + "y" * 16,
                    "expiresIn": 5184000, "domain": "www.codebuddy.cn"}})
            else:
                self._send(200, {"code": 9, "msg": "fake refresh denied", "data": None})
            return
        if "campaign/v3/detail" in self.path:
            checked = bool(ARGS.checked)
            self._send(200, {"code": 0, "msg": "ok", "data": {"tasks": [
                {"campaign_code": "select_work_fields", "task_status": 3},
                {"campaign_code": "daily_signin", "task_status": 1, "daily_checkin": {
                    "checked_in_today": checked, "continuous_days": 3,
                    "reward": {"reward_amount": 200}}},
            ]}})
            return
        self._send(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志（hits 文件是权威）
        pass


def main() -> int:
    global ARGS, HITS
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18099)
    ap.add_argument("--hits", default="")
    ap.add_argument("--checked", action="store_true")
    ap.add_argument("--refresh-ok", action="store_true")
    ARGS = ap.parse_args()
    HITS = ARGS.hits or None
    server = HTTPServer(("127.0.0.1", ARGS.port), Handler)
    print("[fake] listening on 127.0.0.1:%d checked=%s refresh_ok=%s" % (
        ARGS.port, ARGS.checked, ARGS.refresh_ok), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
