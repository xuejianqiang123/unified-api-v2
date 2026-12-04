"""CodeArts Web 登录单测（纯 Python；PKCE/DPoP/pending/换码，FakeTransport 不真打 STS）。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from python_migration.unified_api import codearts_oauth as oa
from python_migration.unified_api import relay, vault


def test_pkce_challenge_is_sha256_base64url():
    verifier, challenge = oa.new_pkce()
    assert verifier and challenge
    expect = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == expect
    assert len(verifier) > 40


def test_authorize_url_preserves_sha256_method_and_params():
    url = oa.authorize_url("CHALLENGE", 8900)
    assert url.startswith("https://auth.huaweicloud.com/authui/login.html?service=")
    assert url.endswith("#/login")
    service = unquote(parse_qs(urlparse(url).query)["service"][0])
    q = parse_qs(urlparse(service).query)
    assert q["code_challenge_method"] == ["SHA-256"]  # 保真：非 S256
    assert q["client_id"] == ["codearts"] and q["port"] == ["8900"]
    assert q["uri_scheme"] == ["codearts"] and q["code_challenge"] == ["CHALLENGE"]
    assert q["theme"] == ["2"] and q["locale"] == ["zh-cn"]
    assert oa.redirect_uri(8900) == "http://127.0.0.1:8900/oauth/callback"


def test_dpop_jwk_is_p256_32byte_fields():
    jwk = oa.generate_dpop_jwk()
    assert jwk["kty"] == "EC" and jwk["crv"] == "P-256"
    for k in ("x", "y", "d"):
        assert len(base64.urlsafe_b64decode(jwk[k] + "==")) == 32


def test_pending_expiry_and_single_use():
    p = oa.PendingLogin()
    clock = [1000.0]
    now = lambda: clock[0]
    p.start("ver", {"d": "x"}, 8900, now_fn=now)
    v, jwk, port = p.take(now_fn=now)
    assert (v, port) == ("ver", 8900)
    with pytest.raises(oa.LoginExpired):  # 用后失效
        p.take(now_fn=now)
    p.start("v2", {"d": "x"}, 8900, now_fn=now)
    clock[0] += 301
    with pytest.raises(oa.LoginExpired):  # 5 分钟过期
        p.take(now_fn=now)


def _sts_body(good=True):
    if good:
        return json.dumps({"credentials": {
            "access_key_id": "AK", "secret_access_key": "SK",
            "security_token": "STS-NEW", "expiration": "2099-01-01T00:00:00Z"},
            "refresh_token": "RT-NEW"}).encode()
    return json.dumps({"error_msg": "bad code"}).encode()


def test_exchange_code_writes_vault(tmp_path: Path):
    cred = tmp_path / "codearts" / "accounts.json"
    cred.parent.mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / ".vaultkey").write_bytes(os.urandom(32))
    tr = relay.FakeTransport([relay.Response(200, _sts_body())])
    verifier, _ = oa.new_pkce()
    jwk = oa.generate_dpop_jwk()
    out = oa.exchange_code("CODE", verifier, 8900, jwk,
                           transport=tr, cred_path=cred,
                           key_path=str(tmp_path / "data" / ".vaultkey"))
    assert out["security_token"] == "STS-NEW" and out["code_verifier"] == verifier
    # 凭据已加密落 vault（明文不裸存）
    raw = cred.read_bytes()
    assert b"STS-NEW" not in raw
    saved = json.loads(vault.read_file(str(cred), key_path=str(tmp_path / "data" / ".vaultkey")))
    assert saved["accounts"][0]["security_token"] == "STS-NEW"
    # 出站头族固定：DPoP + Content-Type，无 session_id（G19 保真）
    req = tr.calls[0]
    assert "DPoP" in req["headers"] and "application/x-www-form-urlencoded" in req["headers"]["Content-Type"]
    assert "session_id" not in json.dumps(req["headers"]).lower()


def test_exchange_failure_no_write(tmp_path: Path):
    cred = tmp_path / "codearts" / "accounts.json"
    cred.parent.mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / ".vaultkey").write_bytes(os.urandom(32))
    tr = relay.FakeTransport([relay.Response(400, _sts_body(good=False))])
    verifier, _ = oa.new_pkce()
    with pytest.raises(oa.ExchangeError):
        oa.exchange_code("BAD", verifier, 8900, oa.generate_dpop_jwk(),
                         transport=tr, cred_path=cred,
                         key_path=str(tmp_path / "data" / ".vaultkey"))
    assert not cred.exists()  # 失败不写凭据、不伪造成功


def test_callback_html_escapes():
    html = oa.callback_html("t", "<script>")
    assert "&lt;script&gt;" in html and "<script>" not in html
