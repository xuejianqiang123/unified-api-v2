"""L4 /admin 急救端点契约测试（revive/refresh，任务 #102）。

覆盖：闸门（admin 关/未接线→503 树）、鉴权（401 token_required/token_expired）、
uid 守卫（400）、revive（404/200 双位回显/手动位不动）、refresh（404/409 凭证真死·
无 refresh token/502 瞬态 vs 凭证真死/500 落盘失败/200 成功+disabled 跳过保活诊断）、
Go 头集（X-Refresh-Token 只在 refresh、无 X-Device-Token）、审计接线、
pool last_success/last_err 落盘往返（L4 落盘不丢字段回归）。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import (
    admin_api, admin_errors, auth, pool, prod_config, prod_gateway, relay, shadow_auth,
)

TEST_KEY = "sk-test"


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    # 鉴权在 prod_gateway.withAuth 中间件层（Go handler.go:397 h.withAuth 同形态）；
    # 钥匙表按 shadow_auth 纪律从 config 读，测试面注入固定钥（同 test_prod_gateway）。
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


# ---- 夹具 ----

class _MemFS:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.write_calls: list[str] = []
        self.fail_write = False

    def exists(self, path: str) -> bool:
        return path in self.files

    def read_bytes(self, path: str) -> bytes:
        return self.files[path]

    def write_bytes(self, path: str, data: bytes, mode: int = 0o600) -> None:
        if self.fail_write:
            raise OSError("disk full")
        self.files[path] = bytes(data)
        self.write_calls.append(path)

    def rename(self, src: str, dst: str) -> None:
        self.files[dst] = self.files.pop(src)

    def makedirs(self, path: str, mode: int = 0o755) -> None:
        pass

    def chmod(self, path: str, mode: int) -> None:
        pass


class _Audit:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def write(self, *, action, target, status, remote, key) -> bool:
        self.rows.append({"action": action, "target": target, "status": status})
        return True


AUTH_FILE = "auths/workbuddy-u1.json"


def _auth_doc(uid="u1", refresh_token="rt-1", expires_at=1_700_000_000) -> bytes:
    return json.dumps({
        "account": {"uid": uid, "enterpriseId": "ent1", "nickname": "n1"},
        "auth": {"accessToken": "at-1", "refreshToken": refresh_token,
                 "expiresAt": expires_at, "domain": "www.codebuddy.cn", "realm": "cn"},
    }).encode()


def _mk(auth_files: dict[str, bytes] | None = None, *, uid="u1", disabled=False,
        manual=False, session_dead=0, send=None, global_enabled=False):
    fs = _MemFS({AUTH_FILE: _auth_doc(uid)} if auth_files is None else auth_files)
    p = pool.Pool("data/state.json", clock=FakeClock(), fs=fs)
    p.add(uid)
    e = p.by_uid[uid]
    e.disabled, e.reason = disabled, ("session dead" if disabled else "")
    e.manual_disabled, e.manual_reason = manual, ("ops" if manual else "")
    e.session_dead_fails = session_dead
    calls: list[relay.Request] = []

    def _send(req: relay.Request) -> relay.Response:
        calls.append(req)
        return (send or (lambda r: relay.Response(
            200, json.dumps({"data": {"accessToken": "at-2", "refreshToken": "rt-2",
                                      "expiresIn": 3600, "domain": "www.codebuddy.cn"}}).encode())))(req)

    svc = admin_api.AdminService(
        accounts=p, auth_dir="auths", transport_send=_send, auth_fs=fs,
        glob_fn=lambda pattern: sorted(fs.files) if pattern.endswith(".json") else [],
        audit=None, global_enabled=global_enabled, now_fn=lambda: 1_700_000_500.0)
    return svc, p, fs, calls


def _app(service, enabled=True, key="sk-test"):
    from fastapi import FastAPI
    from python_migration.unified_api import admin_api as aa
    app = FastAPI()
    app.include_router(aa.build_admin_router(service, enabled=enabled))
    return TestClient(app, headers={"Authorization": "Bearer " + key} if key else {})


def _prod_app(service, *, admin_enabled=True):
    """穿真实 build_prod_app 的 withAuth 中间件（鉴权分支的唯一生产落点）。"""
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": {"m": {"providers": ["trae"]}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      "relay": {"enabled": True, "state_file": "./data/relay.json",
                                "selection_mode": "sticky"}},
        "pool": {"selection_mode": "priority"},
        "admin": {"enabled": admin_enabled},
    }).encode()
    cfg = prod_config.load_prod_config(raw)
    st = {"endpoints": [{"name": "up", "base_url": "https://up.example.com/v1",
                         "model_map": {},
                         "keys": [{"fingerprint": relay.fingerprint("sk-up"), "key": "sk-up",
                                   "cool_until": "", "consec_fails": 0}]}]}
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(), fs=_MemFS(), state=st),
        transport=relay.FakeTransport())
    return prod_gateway.build_prod_app(cfg, client, _MemFS(), trae_transport=relay.FakeTransport(),
                                       admin_service=service)


# ---- 闸门与鉴权（可诊断树）----

def test_admin_disabled_by_config_is_503_tree():
    st = _app(None, enabled=False).post("/admin/accounts/u1/revive")
    assert st.status_code == 503
    assert st.json()["error"]["code"] == "admin_disabled"
    assert st.json()["error"]["diagnosis"] == {"service": "workbuddy2api", "realm": "-", "reason": "admin_disabled"}
    assert st.headers["Retry-After"] == "60"


def test_admin_not_wired_shadow_is_503_tree():
    st = _app(None, enabled=True).post("/admin/accounts/u1/refresh")
    assert st.status_code == 503
    assert "not wired" in st.json()["error"]["message"]


def test_missing_bearer_is_401_token_required():
    svc, *_ = _mk()
    st = TestClient(_prod_app(svc)).post("/admin/accounts/u1/revive")
    assert st.status_code == 401
    body = st.json()
    assert body["error"]["code"] == "token_required"
    assert body["error"]["diagnosis"] == {"service": "workbuddy2api", "realm": "-",
                                          "reason": "token_required"}
    assert st.headers["Retry-After"] == "60"


def test_bad_bearer_is_401_token_expired():
    svc, *_ = _mk()
    st = TestClient(_prod_app(svc),
                    headers={"Authorization": "Bearer sk-wrong"}).post("/admin/accounts/u1/revive")
    assert st.status_code == 401
    assert st.json()["error"]["code"] == "token_expired"
    assert st.json()["error"]["diagnosis"]["reason"] == "token_expired"


def test_prod_wiring_revive_end_to_end():
    # 组装回归：withAuth 放行合法钥 → 路由挂载 → service 生效（200）。一跳全走。
    svc, p, _, _ = _mk(disabled=True)
    st = TestClient(_prod_app(svc),
                    headers={"Authorization": "Bearer " + TEST_KEY}).post("/admin/accounts/u1/revive")
    assert st.status_code == 200
    assert st.json()["changed"] is True
    assert p.by_uid["u1"].disabled is False


def test_blank_uid_is_400_invalid_request():
    svc, *_ = _mk()
    st = _app(svc).post("/admin/accounts/%20/revive")
    assert st.status_code == 400
    assert st.json()["error"]["code"] == "invalid_request"


# ---- revive（Go adminAccountRevive 同形）----

def test_revive_unknown_uid_404_openai_shape():
    svc, *_ = _mk()
    st = _app(svc).post("/admin/accounts/nope/revive")
    assert st.status_code == 404
    assert st.json() == {"error": {"message": "account not found: nope", "type": "api_error",
                                   "code": "not_found", "diagnosis": {"service": "workbuddy2api",
                                                                      "realm": "-", "reason": "not_found"}}}


def test_revive_clears_auto_bit_keeps_manual():
    svc, p, fs, _ = _mk(disabled=True, manual=True, session_dead=2)
    st = _app(svc).post("/admin/accounts/u1/revive")
    assert st.status_code == 200
    body = st.json()
    # Go adminAccountRevive：disabled 回显 accountAutoDisabled（**自动位**，admin.go:214）
    # —— revive 清自动位后为 False；manual_disabled 不碰（号仍在选号池外），双位分立。
    assert body == {"uid": "u1", "manual_disabled": True, "manual_reason": "ops",
                    "disabled": False, "changed": True}
    e = p.by_uid["u1"]
    assert e.disabled is False and e.reason == "" and e.session_dead_fails == 0
    assert e.manual_disabled is True and e.manual_reason == "ops"   # 手动位不动
    assert "data/state.json.tmp" in fs.write_calls            # tmp+rename 纪律：先写暂存
    assert "data/state.json" in fs.files and "data/state.json.tmp" not in fs.files  # rename 收尾


def test_revive_idempotent_changed_false():
    svc, *_ = _mk(disabled=False)
    st = _app(svc).post("/admin/accounts/u1/revive")
    assert st.status_code == 200
    assert st.json()["changed"] is False


# ---- refresh（Go adminAccountRefresh 同形 + 树诊断）----

def test_refresh_unknown_uid_404():
    svc, *_ = _mk()
    st = _app(svc).post("/admin/accounts/nope/refresh")
    assert st.status_code == 404
    assert st.json()["error"]["code"] == "not_found"


def test_refresh_no_token_is_409_needs_relogin_token_required():
    svc, p, _, calls = _mk(auth_files={AUTH_FILE: _auth_doc(refresh_token="")})
    st = _app(svc).post("/admin/accounts/u1/refresh")
    assert st.status_code == 409
    body = st.json()
    assert body["ok"] is False and body["needs_relogin"] is True
    assert body["detail"] == ("no refresh token — must re-login (OAuth device flow) "
                              "to obtain a new one")
    assert body["diagnosis"]["reason"] == "token_required"
    assert calls == []                                   # 省一次注定失败的上游往返
    assert p.by_uid["u1"].refresh_fail_streak == 1       # NoteRefreshFail 台账（进程内）


def test_refresh_upstream_transient_502_without_needs_relogin():
    def boom(req):
        return relay.Response(502, b'{"error": "upstream boom"}')
    svc, p, _, _ = _mk(send=boom)
    st = _app(svc).post("/admin/accounts/u1/refresh")
    assert st.status_code == 502
    body = st.json()
    assert body["ok"] is False and body["needs_relogin"] is False   # 瞬态 ≠ 凭证真死
    assert "diagnosis" not in body
    e = p.by_uid["u1"]
    assert e.refresh_fail_streak == 1 and e.fails == 0    # 不喂 NoteError/熔断（Go 边界）


def test_refresh_credential_dead_is_502_needs_relogin_token_expired():
    def dead(req):
        return relay.Response(401, b'{"error": "invalid refresh token"}')
    svc, p, _, _ = _mk(send=dead)
    st = _app(svc).post("/admin/accounts/u1/refresh")
    assert st.status_code == 502
    body = st.json()
    assert body["needs_relogin"] is True                    # 凭证真死（Go 字段注释原意）
    assert body["diagnosis"]["reason"] == "token_expired"


def test_refresh_success_writes_credential_and_clears_session_dead():
    svc, p, fs, calls = _mk(disabled=True, session_dead=2)
    st = _app(svc).post("/admin/accounts/u1/refresh")
    assert st.status_code == 200
    body = st.json()
    assert body["ok"] is True and body["token_expires_at"] == 1_700_000_500 + 3600
    assert body["needs_relogin"] is False
    # disabled 跳过保活：凭证活、账号禁用 → 可判原因 + revive 提示
    assert body["diagnosis"]["reason"] == "account_disabled"
    assert "call revive" in body["detail"]
    assert p.by_uid["u1"].session_dead_fails == 0           # ClearSessionDead 同 keepalive 口径
    assert p.by_uid["u1"].disabled is True                  # 不动禁用位（Go 边界：只证明凭证活）
    saved = json.loads(fs.files[AUTH_FILE])
    assert saved["auth"]["accessToken"] == "at-2"           # SaveAtomic 写回新凭证
    assert saved["auth"]["refreshToken"] == "rt-2"


def test_refresh_success_on_enabled_account_is_plain_go_shape():
    svc, *_ = _mk(disabled=False)
    st = _app(svc).post("/admin/accounts/u1/refresh")
    assert st.status_code == 200
    assert st.json() == {"uid": "u1", "ok": True,
                         "token_expires_at": 1_700_000_500 + 3600, "needs_relogin": False}


def test_refresh_persist_fail_is_500_with_revert_warning():
    def ok(req):
        return relay.Response(200, json.dumps({"data": {"accessToken": "at-2",
                                                        "refreshToken": "rt-2", "expiresIn": 3600}}).encode())
    svc, p, fs, _ = _mk(send=ok)
    fs.fail_write = True
    st = _app(svc).post("/admin/accounts/u1/refresh")
    assert st.status_code == 500
    body = st.json()
    assert body["ok"] is False
    assert body["detail"].startswith("refreshed in memory but persist failed (will revert on restart): ")
    assert body["token_expires_at"] == 1_700_000_500 + 3600


def test_refresh_sends_go_header_set_without_device_token():
    svc, _, _, calls = _mk()
    _app(svc).post("/admin/accounts/u1/refresh")
    assert len(calls) == 1
    h = calls[0].headers
    assert calls[0].method == "POST" and calls[0].url.endswith("/v2/plugin/auth/token/refresh")
    assert h["X-Refresh-Token"] == "rt-1"                  # X-Refresh-Token 只在 refresh
    assert h["X-Auth-Refresh-Source"] == "plugin"
    assert h["X-Enterprise-Id"] == "ent1"
    assert h["X-CodeBuddy-Request"] == "1" and h["Accept-Language"] == "zh-CN"
    assert h["Origin"] == "https://www.codebuddy.cn"
    assert h["User-Agent"] == "WorkBuddy/5.5.4 WorkBuddy/5.5.4 CLI/2.137.1"
    assert h["X-Machine-ID"] and h["X-Session-ID"]          # Go CommonHeaders 全覆盖
    assert "X-Device-Token" not in h                        # Go 注释：refresh 不注入设备头


# ---- 审计接线 ----

def test_audit_records_both_actions_and_statuses():
    svc, *_ = _mk(disabled=True)
    audit = _Audit()
    svc.audit = audit
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from python_migration.unified_api import admin_api as aa
    app = TestClient(FastAPI(), headers={"Authorization": "Bearer sk-test"})
    app.app.include_router(aa.build_admin_router(svc, enabled=True))
    app.post("/admin/accounts/u1/revive")
    app.post("/admin/accounts/nope/refresh")
    assert audit.rows == [{"action": "account.revive", "target": "u1", "status": 200},
                          {"action": "account.refresh", "target": "nope", "status": 404}]


# ---- pool 落盘往返（L4 前置缺口回归）----

def test_pool_state_roundtrips_last_success_and_last_err():
    fs = _MemFS()
    p = pool.Pool("data/state.json", clock=FakeClock(), fs=fs)
    p.add("u1")
    e = p.by_uid["u1"]
    e.last_success = pool.ZERO.replace(year=2026, month=11, day=28, hour=10)
    e.last_err = pool.ZERO.replace(year=2026, month=11, day=28, hour=11)
    p.save(forced=True)
    doc = json.loads(fs.files["data/state.json"])
    assert doc["accounts"]["u1"]["last_success"].startswith("2026-11-28T10:00:00")
    assert doc["accounts"]["u1"]["last_err"].startswith("2026-11-28T11:00:00")
    p2 = pool.Pool("data/state.json", clock=FakeClock(), fs=fs)
    p2.load()
    assert p2.by_uid["u1"].last_success == e.last_success
    assert p2.by_uid["u1"].last_err == e.last_err
