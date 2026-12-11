"""L1 账号级 failover 判据（2026-12-11 用户切换优先级铁律）。

铁律：同一平台内先把账号用尽（L1 账号级 failover），只有该平台全部账号都
积分耗尽或彻底不可用时，才切换到另一个平台（L2 provider 级 failover）。

本文件锁定：
- V1 账号级冷却组件语义（独立键/窗口/成功清窗/匿名 no-op）；
- V2 账号池内换号：首账号 SESSION_LIMIT → 换第二个账号成功，零跨平台（不出站 trae）；
- V3 全账号耗尽才跨平台：两账号都失败 → 落到 trae；
- V4 单账号/无账号池零跳变（未注入 → 原单选路径，账号级冷却不动）；
- V5 bad_request 铁律例外：不可重试 → 不换号直接回放；
- V6 账号成功清该账号冷却窗；
- V7 装配锚：prod_gateway 默认构造注入 account_cool + 账号池缝（待测装配）。

变异反证（QA 手工）：删 dispatch 的 L1 换号块（continue）→ V2 红（出现跨平台）；
把 account_cool.note_failure 换成 no-op → V6 红。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    account_cooldown, failclass, prod_config, prod_dispatch, relay,
)

_UTC = timezone.utc
_T0 = datetime(2026, 12, 11, 12, 0, tzinfo=_UTC)
_TM1041 = ('{"error_code":"TM.00001041","error_msg":"并发会话数已达上限(3个)"}').encode()
_BADREQ = ('{"error_code":"InferHub.001001020","error_msg":"参数错误"}').encode()
_OK_BODY = (b'{"id":"c1","object":"chat.completion","model":"m",'
            b'"choices":[{"index":0,"message":{"role":"assistant","content":"OK"},'
            b'"finish_reason":"stop"}]}')
_A1 = {"name": "acct-A", "access_key_id": "akA", "secret_access_key": "skA", "security_token": "stsA"}
_A2 = {"name": "acct-B", "access_key_id": "akB", "secret_access_key": "skB", "security_token": "stsB"}


def _cfg():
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


class _FakeCA:
    """按账号 name 映射返回（akA→400 会话上限 / akB→200 / bad→400 参数错）。"""

    def __init__(self, mode: str):
        self.mode = mode
        self.calls: list[str] = []

    def chat(self, cred, body, accept, model=""):
        name = str((cred or {}).get("name") or "")
        self.calls.append(name)
        if self.mode == "swap":
            if name == "acct-A":
                return relay.Response(400, _TM1041, {"Content-Type": ["application/json"]})
            return relay.Response(200, _OK_BODY, {"Content-Type": ["application/json"]})
        if self.mode == "allfail":
            return relay.Response(400, _TM1041, {"Content-Type": ["application/json"]})
        if self.mode == "badreq":
            return relay.Response(400, _BADREQ, {"Content-Type": ["application/json"]})
        return relay.Response(200, _OK_BODY, {"Content-Type": ["application/json"]})


def _dispatcher(ca: _FakeCA, *, pools=None, acool=None, trae_ok=True):
    trae_resp = relay.Response(200, _OK_BODY, {"Content-Type": ["application/json"]}) if trae_ok else None
    trae_transport = relay.FakeTransport([trae_resp] if trae_resp else [])
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    d = prod_dispatch.ProviderDispatcher(
        _cfg(), trae_transport, rclient,
        codearts_client=ca, codearts_account=_A1,
        account_pools=pools, account_cool=acool)
    return d, trae_transport


# ---- V1 账号级冷却组件 ----
def test_v1_account_cooldown_semantics():
    cool = account_cooldown.AccountCooldown(now_fn=lambda: _T0, base_seconds=180)
    assert cool.cooling("acct-A") is False
    assert cool.note_failure("acct-A") == 180
    assert cool.cooling("acct-A", _T0.replace()) is True
    assert cool.cooling("acct-A", datetime(2026, 12, 11, 12, 3, 1, tzinfo=_UTC)) is False
    assert cool.cooling("acct-B") is False, "账号独立窗口"
    cool.note_success("acct-A")
    assert cool.cooling("acct-A") is False
    assert cool.note_failure("") == 0 and cool.cooling("") is False, "匿名账号 no-op"


def test_v1b_account_identity_no_secret():
    assert account_cooldown.account_identity(_A1) == "acct-A"
    assert account_cooldown.account_identity({"uid": "u123", "name": "n"}) == "u123"
    assert account_cooldown.account_identity({"access_key_id": "AKIA123456789"}) == "ak:AKIA1234"
    assert account_cooldown.account_identity(None) == ""


# ---- V2 账号池内换号：首账号失败换第二个，零跨平台 ----
def test_v2_account_swap_without_cross_platform():
    ca = _FakeCA("swap")
    cool = account_cooldown.AccountCooldown(now_fn=lambda: _T0)
    d, trae_t = _dispatcher(ca, pools={"codearts": [_A1, _A2]}, acool=cool)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.ok is True and out.provider == "codearts", "同平台换号成功，未跨平台"
    assert ca.calls == ["acct-A", "acct-B"], f"应先 A 失败再换 B，实际 {ca.calls}"
    assert len(trae_t.calls) == 0, "不得出站 trae（L1 铁律）"
    assert cool.cooling("acct-A") is True, "失败账号 A 被冷却"
    assert cool.cooling("acct-B") is False, "成功账号 B 未冷却"


# ---- V3 全账号耗尽才跨平台 ----
def test_v3_exhausted_accounts_then_cross_platform():
    ca = _FakeCA("allfail")
    d, trae_t = _dispatcher(ca, pools={"codearts": [_A1, _A2]},
                            acool=account_cooldown.AccountCooldown(now_fn=lambda: _T0))
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.ok is True and out.provider == "trae", "全账号耗尽才落 trae"
    assert ca.calls == ["acct-A", "acct-B"], f"两账号都试过，实际 {ca.calls}"
    assert len(trae_t.calls) == 1, "跨平台仅一次"


# ---- V4 单账号/无账号池零跳变 ----
def test_v4_single_no_pool_zero_change():
    ca = _FakeCA("allfail")
    cool = account_cooldown.AccountCooldown(now_fn=lambda: _T0)
    d, trae_t = _dispatcher(ca, pools=None, acool=cool)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.provider == "trae", "无账号池：原单选路径照常跨平台"
    assert ca.calls == ["acct-A"] or ca.calls == [""], f"仅一次尝试，实际 {ca.calls}"
    assert cool.snapshot() == {}, "未走账号池：账号级冷却不动"


# ---- V5 bad_request 铁律例外：不换号 ----
def test_v5_bad_request_no_account_swap():
    ca = _FakeCA("badreq")
    cool = account_cooldown.AccountCooldown(now_fn=lambda: _T0)
    d, trae_t = _dispatcher(ca, pools={"codearts": [_A1, _A2]}, acool=cool)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.cls == failclass.BAD_REQUEST, "参数错回放"
    assert ca.calls == ["acct-A"], f"参数错不换号，实际 {ca.calls}"
    assert len(trae_t.calls) == 0, "参数错不跨平台"
    assert cool.snapshot() == {}, "不可重试不打账号冷却"


# ---- V6 账号成功清冷却窗 ----
def test_v6_success_clears_account_cooldown():
    cool = account_cooldown.AccountCooldown(now_fn=lambda: _T0)
    cool.note_failure("acct-B")
    assert cool.cooling("acct-B") is True
    ca = _FakeCA("swap")
    d, _ = _dispatcher(ca, pools={"codearts": [_A2]}, acool=cool)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.ok is True
    assert cool.cooling("acct-B") is False, "账号成功清该号冷却窗"


# ---- V7 codearts 账号池 loader：全量、过滤停用、expires 降序 ----
def test_v7_active_credentials_returns_all():
    import tempfile
    from python_migration.unified_api import codearts_account_admin as adm, vault
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        (base / "codearts").mkdir()
        (base / "data").mkdir()
        kp = base / "data" / ".vaultkey"
        kp.write_bytes(b"0" * 32)
        accs = [
            {"name": "old", "access_key_id": "a1", "secret_access_key": "s1",
             "security_token": "t1", "expires_at": "2026-12-11T01:00:00Z"},
            {"name": "new", "access_key_id": "a2", "secret_access_key": "s2",
             "security_token": "t2", "expires_at": "2026-12-11T05:00:00Z"},
            {"name": "disabled", "access_key_id": "a3", "secret_access_key": "s3",
             "security_token": "t3", "expires_at": "2026-12-11T09:00:00Z"},
        ]
        vault.write_file(str(base / "codearts" / "accounts.json"),
                         json.dumps({"accounts": accs}).encode(), key_path=str(kp))
        # read_disabled 口径：{"names": [name...]}；_cred_key 优先 name
        (base / "codearts" / "disabled.json").write_text(json.dumps({"names": ["disabled"]}))
        got = adm.active_credentials(base, key_path=kp)
        assert [a["name"] for a in got] == ["new", "old"], "全量+expires 降序+过滤停用"
        single = adm.active_credential(base, key_path=kp)
        assert single["name"] == "new", "单数语义仍取最晚（零回归）"


# ---- V8 生产装配形态：注入 callable loader（不是静态 list）----
def test_v8_callable_pool_loader():
    """生产 prod_gateway 注入的是 loader 函数；dispatch 必须调用它取列表，
    否则 TypeError: 'function' object is not iterable（2026-12-11 真机 500 根因）。"""
    ca = _FakeCA("swap")
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return [_A1, _A2]

    d, trae_t = _dispatcher(ca, pools={"codearts": loader},
                            acool=account_cooldown.AccountCooldown(now_fn=lambda: _T0))
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.ok is True and out.provider == "codearts"
    assert ca.calls == ["acct-A", "acct-B"], f"callable 池应换号，实际 {ca.calls}"
    assert calls["n"] >= 1, "loader 必须被调用"
    assert len(trae_t.calls) == 0


def test_v8b_callable_pool_broken_failsoft():
    """loader 抛异常 → fail-soft 空池 → 原单选路径（不 500）。"""
    ca = _FakeCA("ok")

    def broken():
        raise RuntimeError("vault locked")

    d, _ = _dispatcher(ca, pools={"codearts": broken}, acool=None)
    out = d.dispatch(b'{"model":"m"}', "application/json", "a", _resolved("codearts", "trae"))
    assert out.ok is True and out.provider == "codearts", "loader 异常不炸请求"


# ---- V9 装配端到端：build_app_from_disk 注入 callable 池不 500（真机回归）----
def test_v9_gateway_assembly_no_500():
    """2026-12-11 真机：装配注入 function 池，dispatch 旧代码当 list 迭代 →
    TypeError → 500。本判据走真实 build_app_from_disk + TestClient 钉死装配形态。"""
    from fastapi.testclient import TestClient
    from python_migration.unified_api import prod_server
    app = prod_server.build_app_from_disk(prod=False, hotload=False)
    client = TestClient(app, raise_server_exceptions=True)
    cfg = json.load(open(_ROOT / "config.json", encoding="utf-8")) if (_ROOT / "config.json").is_file() else None
    # 测试环境无 config.json 时用任意 key：withAuth 只校验非空且匹配注入 cfg
    key = (cfg or {}).get("api_key", "k")
    body = {"model": "deepseek-v4-flash", "messages": [{"role": "user", "content": "hi"}]}
    r = client.post("/v1/chat/completions", json=body,
                    headers={"Authorization": "Bearer " + key})
    assert r.status_code != 500, f"装配形态错误导致 500: {r.text[:200]}"
