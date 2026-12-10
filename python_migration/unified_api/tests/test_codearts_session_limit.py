"""D′-1/D′-2 判据：TM.00001041 并发会话上限精准识别与 180s 专用冷却（2026-12-10）。

取证闭环（见 docs/plans/切换风暴诊断-20261210.md 补充三/四）：
- 上游 TM.00001041 =「并发会话数已达上限(3个)」，非 TPM 限流；会话滞留 TTL 1~3 分钟；
- 每 chat 请求新建上游会话（body 无会话标识，session_id 字段实测无效）；
- 与真限流（TPM/频率）混在同一 rate_limit 分类 + 60s 窗，语义混淆且窗口错配。

本文件锁定：
- V1 TM.00001041 → failclass.SESSION_LIMIT（单一真值源 _HUAWEI_SSE_CODE_MAP）；
- V2 dispatch 端到端：SESSION_LIMIT 触发 session_cool（180s），真限流闸不动；
- V3 真限流（ModelArts.81114 → QUOTA 语义/429）只触发 codearts_cool，session_cool 不动；
- V4 session_limit 可切（failover 继续，防 21:49 五家不切重演）；
- V5 gateway 装配锚：默认构造 base_seconds=180；
- V6 面板锚：index.html 有 fcBadge 且 session_limit 独立措辞（D′-2）。

变异反证（QA 手工）：删 dispatch 的 session_limit 触发块 → V2 红；
gateway 改回无 base_seconds → V5 红。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    codearts_client, codearts_cooldown, failclass, prod_config, prod_dispatch, relay,
)

_UTC = timezone.utc
_T0 = datetime(2026, 12, 10, 19, 0, tzinfo=_UTC)
_CRED = {"access_key_id": "ak", "secret_access_key": "sk", "security_token": "sts",
         "name": "codearts"}
_TM1041 = ('{"error_code":"TM.00001041","error_msg":"并发会话数已达上限(3个)，'
           '请关闭部分会话后重试。"}').encode("utf-8")
_OK = (b'{"id":"c1","object":"chat.completion","model":"m",'
       b'"choices":[{"index":0,"message":{"role":"assistant","content":"OK"},'
       b'"finish_reason":"stop"}]}')


def _cfg(providers=("codearts", "trae")):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "k", "aliases": {},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
    })
    return prod_config.load_prod_config(raw.encode())


def _resolved(*providers):
    provs = list(providers) or ["codearts"]
    return {"model": "m", "providers": provs,
            "model_by_provider": {p: "m" for p in provs}}


class _StubRelay:
    def pool_ref(self):
        return None

    def health(self):
        return (1, 1)


def _dispatcher(ca_status, ca_body, *, trae_resp=None, **cool_kwargs):
    class FakeCA:
        def chat(self, cred, body, accept, model=""):
            return relay.Response(ca_status, ca_body,
                                  {"Content-Type": ["application/json"]})

    trae_transport = relay.FakeTransport(
        [relay.Response(*trae_resp, {"Content-Type": ["application/json"]})]
        if trae_resp else [])
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    d = prod_dispatch.ProviderDispatcher(
        _cfg(), trae_transport, rclient,
        codearts_client=FakeCA(), codearts_account=_CRED,
        codearts_loader=lambda: _CRED, **cool_kwargs)
    return d, trae_transport


# ---- V1 单一真值源 ----
def test_v1_tm1041_maps_to_session_limit():
    body = _TM1041
    assert failclass.classify_failure(400, body) == failclass.SESSION_LIMIT
    # 400 外壳与 2xx SSE 帧同分类（V12 双轨一致性延续）
    assert failclass.huawei_code_class("TM.00001041") == failclass.SESSION_LIMIT
    assert failclass.retryable(failclass.SESSION_LIMIT) is True, "必须可切（failover 继续）"


# ---- V2 dispatch 端到端：session_cool 打窗、真限流闸不动 ----
def test_v2_tm1041_triggers_session_cool_not_rate_cool():
    cool = codearts_cooldown.CodeArtsCooldown(now_fn=lambda: _T0)          # 真限流 60s
    session_cool = codearts_cooldown.CodeArtsCooldown(
        base_seconds=180, now_fn=lambda: _T0)
    d, _ = _dispatcher(400, _TM1041, codearts_cool=cool,
                       codearts_session_cool=session_cool)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved())
    assert out.status == 400 and out.cls == failclass.SESSION_LIMIT
    assert session_cool.cooling(_T0 + timedelta(seconds=179)) is True
    assert session_cool.cooling(_T0 + timedelta(seconds=181)) is False, "base=180s"
    assert cool.cooling(_T0) is False, "真限流闸不得被会话上限触发"


# ---- V3 真限流路径零跳变 ----
def test_v3_true_rate_limit_still_hits_rate_cool_only():
    cool = codearts_cooldown.CodeArtsCooldown(now_fn=lambda: _T0)
    session_cool = codearts_cooldown.CodeArtsCooldown(
        base_seconds=180, now_fn=lambda: _T0)
    # 429 上游限流（非 JSON body → 按 status 归 RATE_LIMIT）→ codearts_cool；session_cool 不动
    d, _ = _dispatcher(429, b"rate limited",
                       codearts_cool=cool, codearts_session_cool=session_cool)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved())
    assert out.cls == failclass.RATE_LIMIT
    assert cool.cooling(_T0 + timedelta(seconds=59)) is True
    assert session_cool.cooling(_T0) is False, "session_cool 不得被真限流触发"


# ---- V4 failover 继续 ----
def test_v4_session_limit_fails_over_to_next_provider():
    d, trae_transport = _dispatcher(400, _TM1041, trae_resp=(200, _OK))
    out = d.dispatch(b'{"model":"m"}', "application/json", "a",
                     _resolved("codearts", "trae"))
    assert out.status == 200 and out.provider == "trae", "会话上限必须切下一家"


# ---- V5 装配锚 ----
def test_v5_gateway_defaults_session_cool_180():
    src = (Path(_ROOT) / "python_migration/unified_api/prod_gateway.py").read_text(
        encoding="utf-8")
    pos = src.find("codearts_session_cool=(codearts_session_cool")
    assert pos >= 0, "build_prod_app 缺少 codearts_session_cool 默认构造"
    assert "base_seconds=180" in src[pos:pos + 300], \
        "session_cool 必须 180s 起步（对齐会话滞留 TTL 1~3 分钟）"


# ---- V6 面板锚 ----
def test_v6_panel_has_fcbadge_and_session_limit_wording():
    src = (Path(_ROOT) / "python_migration/unified_api/panel/index.html").read_text(
        encoding="utf-8")
    assert "function fcBadge" in src, "面板缺失败分类徽章渲染"
    assert "fcBadge(e.failclass)" in src, "请求行未接 failclass 徽章"
    assert "session_limit" in src and "TM.00001041" in src, \
        "session_limit 必须有独立措辞（外部占用提示）"
