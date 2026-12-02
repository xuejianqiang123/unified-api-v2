# -*- coding: utf-8 -*-
"""B 半点亮前置探针：登录会话 + GET /api/panel/runtime + POST /api/panel/provider-order 形状核对。
只打副本实例（8948，QA_DATA_COPY 模式），不碰真账。
用法: python probe-runtime.py [--post]
"""
import json
import sys
import urllib.request
import base64

BASE = "http://127.0.0.1:8948"
USER, PWD = "admin", "8093252e88aefe8358293b10"

opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())


def call(path, data=None):
    req = urllib.request.Request(BASE + path)
    if data is not None:
        body = json.dumps(data).encode()
        req.data = body
        req.add_header("Content-Type", "application/json")
    try:
        r = opener.open(req, timeout=8)
        return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


st0, login = call("/api/panel/login", {"username": USER, "password": PWD})
print("login:", st0, json.dumps(login, ensure_ascii=False)[:160])

st, rt = call("/api/panel/runtime")
print("runtime:", st)
print(json.dumps(rt, ensure_ascii=False, indent=1))

d = rt.get("data") or {}
po = d.get("provider_order") or {}
checks = {
    "in_flight 六键": sorted((d.get("in_flight") or {}).keys())
    == sorted(["trae", "relay", "doubao", "loomy", "codearts", "workbuddy"]),
    "last5m 三键": sorted((d.get("last5m") or {}).keys())
    == sorted(["requests", "ok", "by_provider"]),
    "selection_mode 枚举": d.get("selection_mode") in ("priority", "weighted"),
    "order 全枚举 6": sorted(po.get("order") or [])
    == sorted(["trae", "relay", "doubao", "loomy", "codearts", "workbuddy"]),
    "source 枚举": po.get("source") in ("override", "config"),
}
print("checks:", json.dumps(checks, ensure_ascii=False))
print("bad =", sum(1 for v in checks.values() if not v))

if "--restore" in sys.argv:
    # 终拍前把副本序还原为真账同款（Go 时代 override），让截图集与换壳后用户所见一致。
    go_era = ["trae", "loomy", "codearts", "workbuddy", "doubao", "relay"]
    st9, r9 = call("/api/panel/provider-order", {"order": go_era})
    print("restore Go-era:", st9, json.dumps(r9, ensure_ascii=False)[:200])
    st10, r10 = call("/api/panel/runtime")
    print("还原回读:", json.dumps((r10.get("data") or {}).get("provider_order"), ensure_ascii=False))

if "--post" in sys.argv:
    # 幂等形状探针：用当前 order 原样回写（不改内容，只验 POST 形状/回读）
    st2, r2 = call("/api/panel/provider-order", {"order": po.get("order", [])})
    print("POST provider-order(原样回写):", st2, json.dumps(r2, ensure_ascii=False)[:200])
    st3, r3 = call("/api/panel/runtime")
    print("回读 source:", json.dumps((r3.get("data") or {}).get("provider_order"), ensure_ascii=False))
    # 空数组应 400
    st4, r4 = call("/api/panel/provider-order", {"order": []})
    print("POST 空数组:", st4, json.dumps(r4, ensure_ascii=False)[:120])
    # 子集合法（:221 消歧）
    st5, r5 = call("/api/panel/provider-order", {"order": ["doubao", "workbuddy"]})
    print("POST 子集2:", st5, json.dumps(r5, ensure_ascii=False)[:200])
    st6, r6 = call("/api/panel/runtime")
    print("子集回读:", json.dumps((r6.get("data") or {}).get("provider_order"), ensure_ascii=False))
