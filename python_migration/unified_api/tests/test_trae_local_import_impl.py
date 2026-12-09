"""trae_local_import 生产装配单测：解密→web-auth→积分刷新，凭据不回显。"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.unified_api import trae_local_import as tli


class _Cred:
    token = "SECRET-TOKEN-XYZ"
    refresh_token = "SECRET-REFRESH"
    user_id = "u-123"
    expired_at = "2026-12-31T00:00:00Z"
    refresh_expired_at = "2027-01-01T00:00:00Z"
    host = "https://trae.example"


def _admin(status=200, *, refresh_status=200):
    calls = []

    def admin(method, path, body):
        calls.append((method, path, json.loads(body) if body else None))
        if path == "/api/web-auth":
            return status, json.dumps({"ok": True, "userId": "u-123"}).encode()
        if path == "/api/checkin/credits/accounts":
            return refresh_status, b"{}"
        return 404, b"{}"

    return admin, calls


def test_local_import_posts_web_auth_and_refreshes():
    admin, calls = _admin()
    fn = tli.build_local_import(admin, discover=lambda: (_Cred(), "cn"))
    status, body = fn()
    assert status == 200
    d = json.loads(body)
    assert d["ok"] is True and d["edition"] == "cn" and d["credits_refresh"] == "ok"
    assert [c[1] for c in calls] == ["/api/web-auth", "/api/checkin/credits/accounts"]
    payload = calls[0][2]
    assert payload["token"] == _Cred.token and payload["userId"] == "u-123"
    assert payload["label"] == "本机 cn · u-123"


def test_token_never_in_response():
    admin, _ = _admin()
    fn = tli.build_local_import(admin, discover=lambda: (_Cred(), "cn"))
    _, body = fn()
    assert _Cred.token not in body.decode() and _Cred.refresh_token not in body.decode()


def test_discover_failure_honest_and_no_upstream_call():
    admin, calls = _admin()

    def boom():
        raise RuntimeError("storage.json 损坏 token=SECRET")

    fn = tli.build_local_import(admin, discover=boom)
    status, body = fn()
    assert status == 400
    d = json.loads(body)
    assert d["ok"] is False and d["error"]["code"] == "trae_local_auth_failed"
    assert "SECRET" not in body.decode() and calls == []  # 异常细节与凭据都不回显


def test_web_auth_failure_skips_refresh():
    admin, calls = _admin(status=500)
    fn = tli.build_local_import(admin, discover=lambda: (_Cred(), "cn"))
    status, body = fn()
    assert status == 500
    assert "credits_refresh" not in json.loads(body)
    assert len(calls) == 1


def test_accounts_add_token_required_and_filtered():
    admin, calls = _admin()
    fn = tli.build_accounts_add(admin)
    st, body = fn(json.dumps({"evil": "drop", "token": "JWT"}).encode())
    assert st == 200
    assert calls[0][2] == {"token": "JWT"}  # 白名单过滤，extra 字段不透传
    st2, body2 = fn(json.dumps({"label": "no token"}).encode())
    assert st2 == 400 and json.loads(body2)["error"]["code"] == "bad_request"


def test_no_checkin_write():
    src = Path(tli.__file__).read_text(encoding="utf-8")
    assert "checkin" not in src.lower() or "/api/checkin/credits/accounts" in src
    assert 'POST", "/api/checkin' not in src
