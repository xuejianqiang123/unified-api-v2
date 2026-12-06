# 安全说明（门禁误报依据）：出站请求头装配纯单测，零 HTTP 入口端点（rate_limit
# 语义由 panel/session 防爆破锁定落地）；E29 命中是 X-CodeBuddy-Request / X-Session-ID
# 等头名字面量内 "code"/"session" 子串误触，非敏感路由。
"""G19-B 设备头三件（方案 §3.5 判据 1-5）跨语言/装配单测。

同名不同物断言：X-Session-ID（账号设备头，大写 D）vs X-Session-Id（内部入参，
任何形状都不作出站头）——分别检查，不许混。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import auth, prod_dispatch, relay  # noqa: E402
from python_migration.unified_api import upstream_headers as uh  # noqa: E402
from python_migration.unified_api import workbuddy_client as wc  # noqa: E402


def _acc(**kw):
    return auth.Auth(**kw)


def test_device_stable_ids_match_go_vectors_and_shape():
    # Go headers.go:134-137 逐字：sha256("wb2a:"+purpose+":"+uid)[:18] hex=36
    assert uh.derive_account_stable_id("u1", "machine") == uh.derive_account_stable_id(
        "u1", "machine")
    for uid in ("u1", "u2"):
        for purpose in ("machine", "session"):
            assert re.fullmatch(r"[0-9a-f]{36}", uh.derive_account_stable_id(uid, purpose))
    assert uh.derive_account_stable_id("u1", "machine") != uh.derive_account_stable_id(
        "u1", "session")
    assert uh.derive_account_stable_id("u1", "machine") != uh.derive_account_stable_id(
        "u2", "machine")


def test_common_headers_device_twins_anonymous_absent():
    named = uh.common_headers(_acc(uid="u1"))
    assert re.fullmatch(r"[0-9a-f]{36}", named["X-Machine-ID"])
    assert re.fullmatch(r"[0-9a-f]{36}", named["X-Session-ID"])
    anon = uh.common_headers(_acc(uid=""))
    assert "X-Machine-ID" not in anon and "X-Session-ID" not in anon
    # 同名不同物：内部入参 session_id 不出现任何出站头（大小写都不发）。
    assert not any(k.lower() == "x-session-id" for k in wc.chat_headers_for(
        _acc(uid="u1"), conversation_request_id="r1").keys() if k != "X-Session-ID")


def test_business_headers_common_family_and_device_token_priority():
    h = uh.business_headers(_acc(uid="u1", realm="global"), global_enabled=True)
    assert h["X-CodeBuddy-Request"] == "1"
    assert h["Accept-Language"] == "en-US" and " AI/" in h["User-Agent"]
    assert "X-Device-Token" not in h  # 三档皆空不发（判据 4）
    per = uh.business_headers(_acc(uid="u1", device_token="acct"),
                              client_token="client")
    assert per["X-Device-Token"] == "acct"          # 账号 > 全局
    glob = uh.business_headers(_acc(uid="u1"), client_token="client")
    assert glob["X-Device-Token"] == "client"       # 全局 > 文件


def test_device_token_file_fallback_and_cache(tmp_path):
    token_file = tmp_path / "device_token"
    token_file.write_text("  file-tok  \n", encoding="utf-8")
    now = [0.0]
    kw = dict(token_file=str(token_file), now_fn=lambda: now[0])
    assert uh.business_headers(_acc(uid="u1"), **kw)["X-Device-Token"] == "file-tok"
    token_file.write_text("changed", encoding="utf-8")
    now[0] = 100.0  # TTL 内复用缓存
    assert uh.business_headers(_acc(uid="u1"), **kw)["X-Device-Token"] == "file-tok"
    now[0] = 301.0  # 过期重读
    assert uh.business_headers(_acc(uid="u1"), **kw)["X-Device-Token"] == "changed"
    token_file.write_text("x" * 1025, encoding="utf-8")
    now[0] = 700.0
    assert "X-Device-Token" not in uh.business_headers(_acc(uid="u1"), **kw)


def test_billing_headers_go_field_fidelity_and_boundaries():
    # Go BillingHeaders（headers.go:406-432）逐字：Authorization Bearer 首位 +
    # Accept + Content-Type + X-CodeBuddy-Request + Accept-Language + 单段 billingUA
    # + X-User-Id + X-Enterprise-Id/X-Tenant-Id + X-Domain + 设备 token；
    # **不走 CommonHeaders**：无 Origin/Referer/X-Requested-With/X-Machine-ID/X-Session-ID。
    h = uh.billing_headers(_acc(uid="u1", realm="global", access_token="tok",
                                enterprise_id="ent-1", domain="www.workbuddy.ai"),
                           global_enabled=True)
    assert h["Authorization"] == "Bearer tok"
    assert h["Accept"] == "application/json" and h["Content-Type"] == "application/json"
    assert h["X-CodeBuddy-Request"] == "1"
    assert h["Accept-Language"] == "en-US"
    assert h["User-Agent"] == "WorkBuddy/5.5.4"  # billingUA 单段（无 CLI 段、无平台段）
    assert h["X-User-Id"] == "u1"
    assert h["X-Enterprise-Id"] == "ent-1" and h["X-Tenant-Id"] == "ent-1"
    assert h["X-Domain"] == "www.workbuddy.ai"
    assert "Origin" not in h and "X-Requested-With" not in h
    assert "X-Machine-ID" not in h and "X-Session-ID" not in h
    # 设备 token 三档与 business 同源（Go injectDeviceToken billing 域同样注入）。
    per = uh.billing_headers(_acc(uid="u1", device_token="acct"), client_token="c")
    assert per["X-Device-Token"] == "acct"
    # uid 空不注 X-User-Id（Go :418）；enterprise 空不注双头（Go :421-425）。
    anon = uh.billing_headers(_acc(uid=""))
    assert "X-User-Id" not in anon and "X-Enterprise-Id" not in anon


def test_refresh_headers_never_carries_device_token():
    h = uh.refresh_headers(_acc(uid="u1", device_token="acct", refresh_token="rt"))
    assert "X-Device-Token" not in h
    assert h["X-Refresh-Token"] == "rt"


def test_chat_headers_conversation_family_and_no_internal_session_id():
    h = wc.chat_headers_for(_acc(uid="u1"), conversation_request_id="req-1")
    assert h["X-Conversation-ID"] == "req-1"
    assert h["X-Conversation-Request-ID"] == "req-1"
    assert h["X-Root-Request-ID"] == "req-1" and h["X-Trace-ID"] == "req-1"
    assert not any(k.lower() == "x-session-id" for k in h if k != "X-Session-ID")


class _Transport:
    def __init__(self):
        self.sent = []

    def send(self, req):
        self.sent.append(req)
        return relay.Response(status=200, headers={}, body=b'{"ok":true}')


def test_workbuddy_client_chat_base_escape_hatch_and_outbound():
    tr = _Transport()
    client = wc.WorkBuddyClient(tr, global_enabled=False)
    assert client.chat_base(_acc(realm="global")) == "https://copilot.tencent.com"
    client.chat(_acc(uid="u1", realm="global"), b"{}", conversation_request_id="r1",
                conversation_id="c1")
    req = tr.sent[0]
    assert req.url.endswith("/v2/chat/completions")
    assert req.headers["X-Conversation-ID"] == "c1"
    assert req.headers["X-CodeBuddy-Request"] == "1"
    assert not any(k.lower() == "x-session-id" for k in req.headers if k != "X-Session-ID")
    gp = wc.WorkBuddyClient(_Transport(), global_enabled=True)
    assert gp.chat_base(_acc(realm="global")) == "https://www.workbuddy.ai"


def test_dispatch_workbuddy_branch_only_when_injected():
    # 未注入：保留未接线 None（现役零行为变化，守卫表 workbuddy=False 不动）。
    out = prod_dispatch._call_provider("workbuddy", b"{}", "accept", "m", "a", cfg=None,
                                       trae_transport=None, relay_client=None)
    assert out is None
    tr = _Transport()
    client = wc.WorkBuddyClient(tr)
    out = prod_dispatch._call_provider(
        "workbuddy", b"{}", "accept", "m", "a", cfg=None,
        trae_transport=None, relay_client=None, workbuddy_client=client,
        workbuddy_account=_acc(uid="u1"))
    assert out is not None and out.status == 200 and tr.sent
    # 判据 5：X-Conversation-ID 恒在（body 无会话 id 时轮级兜底也要补）。
    assert any(k.lower() == "x-conversation-id" for k in tr.sent[0].headers)
