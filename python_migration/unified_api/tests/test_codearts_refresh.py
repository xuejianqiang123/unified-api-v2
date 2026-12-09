"""codearts 续期单测（Go refresh.go:20-124 / takeover.go / dpop.go 逐字语义）。

锁死：lead 30m 触发/未知到期不打扰、退避 1/5/30m + 终态 24h、单飞二次检查、
文件锁 O_EXCL 互斥 + stale 2m 接管、失败保留旧凭据、DPoP ES256 R||S 64B、写回合并。
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from python_migration.unified_api import codearts_refresh as cr, vault
from python_migration.unified_api.relay import Response

_UTC = timezone.utc
_T0 = datetime(2026, 12, 3, 9, 0, tzinfo=_UTC)
_KEY = "data/.vaultkey"


def _cred(exp):
    return {"name": "hw", "access_key_id": "AK", "secret_access_key": "SK",
            "security_token": "STS", "expires_at": exp, "refresh_token": "RT",
            "code_verifier": "CV",
            "dpop_private_key_jwk": {"kty": "EC", "crv": "P-256", "x": "", "y": "", "d": ""}}


def _setup(tmp_path, cred):
    base = tmp_path
    (base / "data").mkdir(exist_ok=True)
    (base / "data" / ".vaultkey").write_bytes(os.urandom(32))
    (base / "codearts").mkdir(exist_ok=True)
    path = base / "codearts" / "accounts.json"  # 与生产同形：cred 在 codearts/，key 在 data/
    vault.write_file(str(path), json.dumps({"accounts": [cred]}).encode(), key_path=str(base / _KEY))
    return path


def test_needs_refresh_lead_and_unknown():
    assert cr.needs_refresh({"expires_at": "2026-12-03T09:20:00Z"}, now_fn=lambda: _T0) is True  # <30m
    assert cr.needs_refresh({"expires_at": "2026-12-03T09:31:00Z"}, now_fn=lambda: _T0) is False  # >30m
    assert cr.needs_refresh({"expires_at": ""}, now_fn=lambda: _T0) is False  # 未知不打扰
    assert cr.needs_refresh({"expires_at": "bad"}, now_fn=lambda: _T0) is False
    assert cr.needs_refresh({"expires_at": "2026-12-03T08:00:00Z"}, now_fn=lambda: _T0) is True  # 已过期


def test_backoff_ladder_and_terminal_24h():
    m = cr.RefreshManager("x.json", now_fn=lambda: _T0)
    for failures, expected in ((1, 60), (2, 300), (3, 1800), (4, 1800)):
        m._failures = failures  # 第 N 次失败后 _failures=N（Go refreshFailures++ 语义）
        m._apply_backoff(cr.RefreshError("x"))
        assert m._refresh_after == _T0 + timedelta(seconds=expected)
    m._apply_backoff(cr.RefreshTerminal("x"))
    assert m._refresh_after == _T0 + timedelta(seconds=86400)


def test_file_lock_exclusive_and_stale_takeover(tmp_path):
    path = tmp_path / "c.json"
    m = cr.RefreshManager(path, sleep_fn=lambda s: None)
    rel = m._acquire_file_lock()
    assert rel is not None and (tmp_path / "c.json.refresh.lock").exists()
    # 第二把锁：非 stale 时 None（轮询被 sleep_fn 立即返回会死循环，直接测独占态）
    lock_path = tmp_path / "c.json.refresh.lock"
    with pytest.raises(FileExistsError):
        os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    # stale 2m → 接管成功
    import time
    lock_path.write_text(str(int((time.time() - 200) * 1e9)))
    rel2 = m._acquire_file_lock()
    assert rel2 is not None
    rel2()


def test_ensure_fresh_skips_when_not_near_expiry(tmp_path):
    p = _setup(tmp_path, _cred("2026-12-03T09:31:00Z"))
    m = cr.RefreshManager(p, now_fn=lambda: _T0, ide_loader=lambda: pytest.fail("不应续期"))
    assert m.ensure_fresh()["expires_at"] == "2026-12-03T09:31:00Z"


def test_ensure_fresh_failure_keeps_old_credential(tmp_path):
    p = _setup(tmp_path, _cred("2026-12-03T09:10:00Z"))
    def boom():
        raise cr.RefreshError("IDE 未开")
    m = cr.RefreshManager(p, now_fn=lambda: _T0, ide_loader=boom)
    got = m.ensure_fresh()
    assert got["security_token"] == "STS" and got["expires_at"] == "2026-12-03T09:10:00Z"
    assert m._failures == 1 and m._refresh_after == _T0 + timedelta(seconds=60)


def test_ensure_fresh_success_ide_writes_back(tmp_path):
    p = _setup(tmp_path, _cred("2026-12-03T09:10:00Z"))
    fresh = _cred("2026-12-04T09:10:00Z")
    fresh["security_token"] = "NEWSTS"
    m = cr.RefreshManager(p, now_fn=lambda: _T0, ide_loader=lambda: fresh)
    got = m.ensure_fresh()
    assert got["security_token"] == "NEWSTS"
    plain = vault.read_file(str(p), key_path=str(tmp_path / _KEY))
    assert "NEWSTS" in plain.decode()
    disk = p.read_bytes()  # 磁盘须为 UVLT1 密文、无明文子串
    assert disk.startswith(b"UVLT1\x00") and b"NEWSTS" not in disk


def test_ensure_fresh_backoff_window_skips_refresh(tmp_path):
    p = _setup(tmp_path, _cred("2026-12-03T09:10:00Z"))
    m = cr.RefreshManager(p, now_fn=lambda: _T0, ide_loader=lambda: pytest.fail("退避期内不应续期"))
    m._refresh_after = _T0 + timedelta(seconds=60)
    got = m.ensure_fresh()
    assert got["security_token"] == "STS"


def test_sign_dpop_es256_raw_rs():
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    n = k.private_numbers()
    b64 = lambda i: base64.urlsafe_b64encode(i.to_bytes(32, "big")).decode().rstrip("=")
    jwk = {"kty": "EC", "crv": "P-256", "x": b64(n.public_numbers.x),
           "y": b64(n.public_numbers.y), "d": b64(n.private_value)}
    tok = cr.sign_dpop(jwk, "POST", cr.CODEARTS_STS_ENDPOINT, now_fn=lambda: _T0)
    parts = tok.split(".")
    assert len(parts) == 3
    header = json.loads(base64.urlsafe_b64decode(parts[0] + "=="))
    assert header["alg"] == "ES256" and header["typ"] == "dpop+jwt"
    sig = base64.urlsafe_b64decode(parts[2] + "==")
    assert len(sig) == 64  # R||S 原始形式，非 DER(70)


def test_refresh_own_terminal_detection():
    # invalid_grant + 无 InvalidDPoPHeader → 终态；InvalidDPoPHeader → 可重试
    class FakeTransport:
        def __init__(self, obj): self.obj = obj
        def send(self, req):
            return Response(400, json.dumps(self.obj).encode())
    import base64
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1()); n = k.private_numbers()
    b64 = lambda i: base64.urlsafe_b64encode(i.to_bytes(32, "big")).decode().rstrip("=")
    jwk = {"kty": "EC", "crv": "P-256", "x": b64(n.public_numbers.x),
           "y": b64(n.public_numbers.y), "d": b64(n.private_value)}
    cred = {**_cred("2026-12-03T09:10:00Z"), "dpop_private_key_jwk": jwk}
    m = cr.RefreshManager("x", transport=FakeTransport({"error": "invalid_grant"}))
    with pytest.raises(cr.RefreshTerminal):
        m.refresh_own(cred)
    m2 = cr.RefreshManager("x", transport=FakeTransport({"error_msg": "InvalidDPoPHeader"}))
    with pytest.raises(cr.RefreshError) as ei:
        m2.refresh_own(cred)
    assert not isinstance(ei.value, cr.RefreshTerminal)


# --- 2026-12-09 401 签名失败修复：续期响应 AK/SK/STS 自洽校验（路线 B）---

def _cred_with_real_jwk(exp="2026-12-03T09:10:00Z"):
    """带真实可还原 DPoP 私钥的凭据（refresh_own 会 sign_dpop，空 jwk 会先失败）。"""
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    n = k.private_numbers()
    b64 = lambda i: base64.urlsafe_b64encode(i.to_bytes(32, "big")).decode().rstrip("=")
    jwk = {"kty": "EC", "crv": "P-256", "x": b64(n.public_numbers.x),
           "y": b64(n.public_numbers.y), "d": b64(n.private_value)}
    return {**_cred(exp), "dpop_private_key_jwk": jwk}


@pytest.mark.parametrize("creds", [
    {"security_token": "NEWSTS"},                                # 缺 AK/SK
    {"security_token": "NEWSTS", "access_key_id": "NEWAK"},      # 缺 SK
    {"security_token": "NEWSTS", "secret_access_key": "NEWSK"},  # 缺 AK
    {"access_key_id": "NEWAK", "secret_access_key": "NEWSK"},    # 缺 STS
])
def test_refresh_own_rejects_incomplete_credentials(tmp_path, creds):
    """续期响应 AK/SK/STS 任一缺失 → 失败保旧档，绝不写回"新 token + 旧 AK/SK"拼接凭据。"""
    cred = _cred_with_real_jwk()
    p = _setup(tmp_path, cred)

    class FakeTransport:
        def send(self, req):
            return Response(200, json.dumps({"credentials": creds}).encode())

    m = cr.RefreshManager(p, transport=FakeTransport())
    with pytest.raises(cr.RefreshError):
        m.refresh_own(cred)
    disk = json.loads(vault.read_file(str(p), key_path=str(tmp_path / _KEY)))
    row = disk["accounts"][0]
    assert row["security_token"] == "STS" and row["access_key_id"] == "AK"
    assert "NEWSTS" not in json.dumps(disk) and "NEWAK" not in json.dumps(disk)


def test_refresh_own_full_credentials_write_back(tmp_path):
    """续期响应 AK/SK/STS 齐全 → 无条件覆盖写回（防回归，对齐 Go takeover.go:104-106）。"""
    cred = _cred_with_real_jwk()
    p = _setup(tmp_path, cred)
    full = {"security_token": "NEWSTS", "access_key_id": "NEWAK",
            "secret_access_key": "NEWSK", "expiration": "2026-12-04T09:10:00Z"}

    class FakeTransport:
        def send(self, req):
            return Response(200, json.dumps({"credentials": full,
                                             "refresh_token": "NEWRT"}).encode())

    m = cr.RefreshManager(p, transport=FakeTransport())
    got = m.refresh_own(cred)
    assert got["access_key_id"] == "NEWAK" and got["secret_access_key"] == "NEWSK"
    assert got["security_token"] == "NEWSTS" and got["refresh_token"] == "NEWRT"
    disk = json.loads(vault.read_file(str(p), key_path=str(tmp_path / _KEY)))
    row = disk["accounts"][0]
    assert row["access_key_id"] == "NEWAK" and row["security_token"] == "NEWSTS"
    assert row["expires_at"] == "2026-12-04T09:10:00Z"
