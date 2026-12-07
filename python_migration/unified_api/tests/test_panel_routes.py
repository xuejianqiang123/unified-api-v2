"""面板路由组测试（契约 §1.3/§1.6/§9）：登录门、两套鉴权互不串、五池聚合对 fixture、审计。

fixture 全部落临时目录（含 UVLT1 加密的 codearts 档），不碰仓库 data/；
会话时钟注入 FakeNow，防爆破锁不等真实时间。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from starlette.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import relay, vault
from python_migration.unified_api.panel.audit import AuditLog
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.panel.router import PANEL_BUILD_STAMP
from python_migration.unified_api.panel.session import SessionStore, token_fp
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS

_PW = "pw-good-123"
_ISO_S = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")


class FakeNow:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _write_pools(base: Path) -> None:
    (base / "trae" / "data").mkdir(parents=True)
    (base / "data").mkdir(parents=True)
    (base / "doubao2api").mkdir(parents=True)
    (base / "loomy").mkdir(parents=True)
    (base / "codearts").mkdir(parents=True)
    (base / "trae" / "data" / "accounts.json").write_text(json.dumps({
        "accounts": {
            "1001": {"user_id": "1001", "label": "本机 · 1001",
                     "token": "traetok-ABCDEF0123456789", "model_enabled": True,
                     "expired_at": "2099-01-01T00:00:00.000Z",
                     "credits_updated_at": 1795967587.4358132,
                     "checkin": {"account_credits": {"total_limit": 2800, "used": 200,
                                                     "remaining": 2600}}},
            "1002": {"user_id": "1002", "label": "本机 · 1002",
                     "token": "traetok-EXPIRED999", "model_enabled": True,
                     "expired_at": "2020-01-01T00:00:00.000Z",
                     "checkin": {"account_credits": {"remaining": 50}}},
        }, "active": "1001"}, ensure_ascii=False), encoding="utf-8")
    (base / "data" / "relay.json").write_text(json.dumps({"endpoints": [
        {"name": "epA", "base_url": "https://a.example.com/v1", "model_map": {}, "priority": 1,
         "keys": [
             {"fingerprint": "fp1fp1fp1fp1fp1a", "key": "sk-AAAABBBBCCCCDDDD",
              "priority": 0, "disabled": True, "cool_until": "", "cool_kind": "",
              "consec_fails": 3, "success_count": 10, "err_total": 3, "last_err": "auth failed",
              "last_success": "2026-11-29T10:00:00+08:00", "last_used": "2026-11-29T10:05:00+08:00"},
             {"fingerprint": "fp2fp2fp2fp2fp2b", "key": "sk-EEEEFFFFGGGGHHHH",
              "disabled": False, "cool_until": "2099-01-01T00:00:00+08:00", "cool_kind": "transient",
              "success_count": 5, "err_total": 1, "last_err": "timeout",
              "last_used": "2026-11-29T11:00:00+08:00"}]},
        {"name": "epB", "base_url": "https://b.example.com/v1", "model_map": {}, "priority": 2,
         "keys": [
             {"fingerprint": "fp3fp3fp3fp3fp3c", "key": "sk-IIIIJJJJKKKKLLLL",
              "disabled": False, "cool_until": "",
              "last_err": "[insufficient_user_quota] 当前余额为负 2.3 元",
              "success_count": 1, "err_total": 1, "last_used": "2026-11-29T12:00:00+08:00"},
             {"fingerprint": "fp4fp4fp4fp4fp4d", "key": "sk-MMMMNNNNOOOOPPPP",
              "disabled": False, "cool_until": "", "success_count": 7, "err_total": 0,
              "last_err": "", "last_success": "2026-11-29T12:30:00+08:00",
              "last_used": "2026-11-29T12:30:00+08:00"}]}]}),
        encoding="utf-8")
    (base / "doubao2api" / "accounts.json").write_text(json.dumps({"accounts": [
        {"name": "doubao-1", "cookie": "sessionid=xyz123456789", "device_id": "d1",
         "web_id": "w1", "local_app_id": "a1", "note": "测试"}]}, ensure_ascii=False),
        encoding="utf-8")
    (base / "loomy" / "accounts.json").write_text(json.dumps({"accounts": [
        {"name": "loomy-1", "cookie": "c=LOOMYCOOKIE999", "note": "", "created_at": 1795967587}]},
        ensure_ascii=False), encoding="utf-8")
    plain = json.dumps({"accounts": [{
        "name": "hw-test-01", "access_key_id": "AKIDTEST",
        "secret_access_key": "SecretTailXYZ789", "security_token": "st",
        "expires_at": "2020-01-01T00:00:00Z", "refresh_token": "rt",
        "code_verifier": "cv", "dpop_private_key_jwk": {}}]}).encode("utf-8")
    (base / "data" / ".vaultkey").write_bytes(os.urandom(32))
    vault.write_file(str(base / "codearts" / "accounts.json"), plain,
                     key_path=str(base / "data" / ".vaultkey"))


def _make_app(tmp_path: Path, *, panel: dict | None = None, clock: FakeNow | None = None,
              audit=None, shell: Path | None = None) -> TestClient:
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="test-api-key",
                     panel=panel if panel is not None
                     else {"enabled": True, "auth": "admin:" + _PW})
    client = relay.Client(relay.Pool(relay.Options(state_file=""),
                                     clock=FakeClock(), state={"endpoints": []}))
    state = build_panel_state(
        cfg, audit=audit, base=tmp_path, shell_path=shell, now=clock,
        # 显式旧口径 TTL 锁过期机制（test_idle_expiry_rejects_session 依赖；
        # 默认值已改长期有效——产品决策，机制锁与默认值解耦）。
        store=SessionStore(now=clock, idle_s=7200.0, absolute_s=86400.0)
        if clock is not None else None)
    app = build_prod_app(cfg, client, ReadOnlyOsFS(base=None), panel_state=state)
    return TestClient(app, base_url="http://127.0.0.1:8900")


def _login(c: TestClient, pw: str = _PW):
    return c.post("/api/panel/login", json={"username": "admin", "password": pw})


# ---- 登录门（契约 §9.1）----

def test_unauthenticated_gate_302_and_401(tmp_path):
    c = _make_app(tmp_path)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    r = c.get("/api/panel/accounts")
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


def test_login_success_sets_httponly_cookie(tmp_path):
    c = _make_app(tmp_path)
    r = _login(c)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert _ISO_S.match(r.json()["data"]["expires_at"])
    sc = r.headers["set-cookie"]
    assert sc.startswith("wb2api_panel=") and "HttpOnly" in sc
    assert "SameSite=strict" in sc and "Path=/" in sc and "Secure" not in sc


def test_wrong_password_uniform_message(tmp_path):
    c = _make_app(tmp_path)
    r = _login(c, "wrong-pw")
    assert r.status_code == 401
    assert r.json()["error"] == {"code": "invalid_credentials", "message": "用户名或密码错误"}


def test_five_failures_lock_429_with_retry_after_in_data(tmp_path):
    c = _make_app(tmp_path)
    for _ in range(5):
        assert _login(c, "wrong-pw").status_code == 401
    r = _login(c, "wrong-pw")
    body = r.json()
    assert r.status_code == 429 and body["error"]["code"] == "login_locked"
    assert body["data"]["retry_after_seconds"] >= 1  # §1.2 原文：data.retry_after_seconds
    # 契约 v1.1：另补标准 Retry-After 头，与 data 槽同值
    assert r.headers["Retry-After"] == str(body["data"]["retry_after_seconds"])


def test_session_endpoint_reports_username_and_expiry(tmp_path):
    c = _make_app(tmp_path)
    _login(c)
    r = c.get("/api/panel/session")
    assert r.status_code == 200
    assert r.json()["data"]["username"] == "admin"
    assert _ISO_S.match(r.json()["data"]["expires_at"])


def test_logout_revokes_token_and_clears_cookie(tmp_path):
    c = _make_app(tmp_path)
    _login(c)
    r = c.post("/api/panel/logout")
    assert r.status_code == 200 and r.json()["data"] == {"revoked": True}
    # Starlette delete_cookie 输出带引号空值：wb2api_panel=""; expires=...; Max-Age=0
    sc = r.headers["set-cookie"].replace(" ", "")
    assert re.match(r'wb2api_panel=("")?;', sc) and "Max-Age=0" in sc
    assert c.get("/api/panel/session").status_code == 401  # 旧 token 真失效


def test_idle_expiry_rejects_session(tmp_path):
    clock = FakeNow()
    c = _make_app(tmp_path, clock=clock)
    _login(c)
    assert c.get("/api/panel/session").status_code == 200
    clock.t += 7201  # 空闲 2h 过期
    assert c.get("/api/panel/session").status_code == 401
    assert c.get("/", follow_redirects=False).status_code == 302


# ---- 两套鉴权互不串（契约 §1.6 / §9.2）----

def test_cookie_does_not_auth_v1_bearer_routes(tmp_path):
    c = _make_app(tmp_path)
    _login(c)  # 只带 cookie、无 Bearer
    r = c.get("/v1/models")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


def test_bearer_does_not_auth_panel_routes(tmp_path):
    c = _make_app(tmp_path)
    c.cookies.clear()
    r = c.get("/api/panel/accounts",
              headers={"Authorization": "Bearer test-api-key"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


def test_healthz_stays_public(tmp_path):
    c = _make_app(tmp_path)
    # 拍板②A 一次翻转（G2 healthz 恢复 Go 503 语义）：_make_app 无账号池注入 =
    # 空号池不可受理 → 503；「公开」判据=不带 cookie 也放行（非 401/302）。
    r = c.get("/healthz")
    assert r.status_code == 503


def test_shell_renders_panel_build_stamp(tmp_path):
    # G5：{{PANEL_BUILD}} 占位由 shell() 渲染替换为构建 stamp 真值；pill 保留不删。
    shell = Path(__file__).resolve().parents[1] / "panel" / "index.html"
    c = _make_app(tmp_path, shell=shell)
    r = c.get("/login")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "{{PANEL_BUILD}}" not in r.text
    assert PANEL_BUILD_STAMP in r.text


# ---- Host 白名单 / 面板停用（契约 §2 / §1.2）----

def test_foreign_host_is_404_dns_rebinding(tmp_path):
    c = _make_app(tmp_path)
    for path in ("/", "/login", "/api/panel/accounts"):
        r = c.get(path, follow_redirects=False, headers={"Host": "evil.example.com"})
        assert r.status_code == 404 and r.json()["error"]["code"] == "endpoint_not_found", path


def test_panel_disabled_or_bad_auth_is_503(tmp_path):
    for panel in ({"enabled": False, "auth": "admin:" + _PW},
                  {"enabled": True, "auth": "malformed-no-colon"},
                  {"enabled": True, "auth": "admin:"}):
        c = _make_app(tmp_path, panel=panel)
        r = c.get("/api/panel/accounts")
        assert r.status_code == 503 and r.json()["error"]["code"] == "panel_disabled", panel
        assert _login(c).status_code == 503


# ---- 五池聚合对 fixture（契约 §1.3 / §5 / 实现注记）----

def test_accounts_aggregates_five_pools_against_fixture(tmp_path):
    _write_pools(tmp_path)
    c = _make_app(tmp_path)
    _login(c)
    data = c.get("/api/panel/accounts").json()["data"]["pools"]
    # M4 一期：workbuddy 读面接入（Spec §3②），由五池扩为六池；fixture 无 auths/ 故该池 exists:false。
    assert [p["pool"] for p in data] == ["trae", "relay", "doubao", "loomy", "codearts", "workbuddy"]
    assert all(p["exists"] for p in data[:5])
    assert data[-1]["exists"] is False and data[-1]["rows"] == []
    by = {p["pool"]: p for p in data}

    t = by["trae"]
    assert t["status"] == "failed" and t["status_reason"] == "token_expired"
    assert t["summary"] == {"count": 2, "enabled": 2, "healthy": 1}
    assert t["quota"] == {"value": 2650, "unit": "点"}
    assert _ISO_S.match(t["updated_at"])
    rows = {r["id"]: r for r in t["rows"]}
    assert rows["1001"]["status"] == "healthy" and rows["1001"]["quota"] == {"value": 2600, "unit": "点"}
    assert rows["1001"]["masked_credential"] == "***456789"  # token 后 6 位
    assert rows["1001"]["credits_expiring"] is None and rows["1001"]["cool_until"] is None
    assert rows["1002"]["status"] == "failed" and rows["1002"]["status_reason"] == "token_expired"

    rel = by["relay"]
    assert rel["status"] == "failed" and rel["status_reason"] == "negative_balance"
    assert rel["quota"] == {"value": 1, "unit": "个 key"}  # 只有 fp4 当下健康
    rr = {r["id"]: r for r in rel["rows"]}
    assert rr["fp1fp1fp1fp1fp1a"]["status"] == "failed"
    assert rr["fp1fp1fp1fp1fp1a"]["status_reason"] == "disabled"
    assert rr["fp1fp1fp1fp1fp1a"]["label"] == "epA / sk-***DDDD"
    assert rr["fp1fp1fp1fp1fp1a"]["masked_credential"] == "sk-***DDDD"  # maskKey 口径
    assert rr["fp1fp1fp1fp1fp1a"]["success_count"] == 10
    assert rr["fp1fp1fp1fp1fp1a"]["err_total"] == 3
    assert rr["fp2fp2fp2fp2fp2b"]["status"] == "cooling"
    assert rr["fp2fp2fp2fp2fp2b"]["cool_until"] == "2099-01-01T00:00:00+08:00"
    assert rr["fp3fp3fp3fp3fp3c"]["status"] == "failed"
    assert rr["fp3fp3fp3fp3fp3c"]["status_reason"] == "negative_balance"
    assert rr["fp4fp4fp4fp4fp4d"]["status"] == "healthy"
    assert rr["fp4fp4fp4fp4fp4d"]["updated_at"] == "2026-11-29T12:30:00+08:00"

    assert by["doubao"]["status"] == "unknown"
    assert by["doubao"]["rows"][0]["masked_credential"] == "***456789"
    assert by["loomy"]["rows"][0]["updated_at"] is not None  # created_at(epoch) → ISO
    ca = by["codearts"]
    assert ca["rows"][0]["masked_credential"] == "***XYZ789"  # secret 后 6 位
    assert ca["rows"][0]["status"] == "failed"
    assert ca["rows"][0]["status_reason"] == "token_expired"


def test_accounts_all_disabled_reason_and_missing_pools(tmp_path):
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "relay.json").write_text(json.dumps({"endpoints": [
        {"name": "ep", "base_url": "https://x.example.com/v1", "keys": [
            {"fingerprint": "fp", "key": "sk-AAAAAAAA1111", "disabled": True}]}]}),
        encoding="utf-8")
    c = _make_app(tmp_path)
    _login(c)
    data = {p["pool"]: p for p in c.get("/api/panel/accounts").json()["data"]["pools"]}
    assert data["relay"]["status"] == "failed"
    assert data["relay"]["status_reason"] == "all_disabled"
    assert data["relay"]["quota"] == {"value": 0, "unit": "个 key"}
    for name in ("trae", "doubao", "loomy", "codearts"):
        assert data[name]["exists"] is False and data[name]["rows"] == []
        assert data[name]["status"] == "unknown"


# ---- 审计（契约 §3.4）----

def test_login_logout_audit_lines_have_no_plaintext(tmp_path):
    audit_path = tmp_path / "admin_audit.log"
    c = _make_app(tmp_path, audit=AuditLog(audit_path))
    r = _login(c)
    token = r.headers["set-cookie"].split("wb2api_panel=")[1].split(";")[0]
    c.post("/api/panel/logout")
    lines = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines()]
    assert [x["action"] for x in lines] == ["panel.login", "panel.logout"]
    for row in lines:
        assert set(row) == {"ts", "action", "target", "status", "remote", "key"}
        assert _ISO_S.match(row["ts"]) and row["status"] == 200 and row["target"] == "admin"
    assert lines[0]["key"] == token_fp(token)[:8]
    raw = audit_path.read_text(encoding="utf-8")
    assert token not in raw and _PW not in raw  # 绝不落明文 token/口令


def test_broken_audit_never_blocks_login(tmp_path):
    class BrokenAudit:
        def write(self, **kw):
            raise RuntimeError("disk full")

    c = _make_app(tmp_path, audit=BrokenAudit())
    assert _login(c).status_code == 200
    assert c.get("/api/panel/session").status_code == 200


# ---- SPA 壳（契约 §1.5）----

def test_shell_placeholder_404_then_serves_html(tmp_path):
    shell = tmp_path / "index.html"
    c = _make_app(tmp_path, shell=shell)
    r = c.get("/login")
    assert r.status_code == 404 and r.json()["error"]["code"] == "endpoint_not_found"
    shell.write_text("<!doctype html><html><body>panel</body></html>", encoding="utf-8")
    r = c.get("/login")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
