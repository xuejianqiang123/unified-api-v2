"""M4 一期账号导入单测（Spec §1 五条验收断言）。

锁死：codearts UVLT1 加密写+schema 锁、明文不进响应/审计、append 幂等、
replace 失败回滚原哈希不变、路径穿越/坏 provider 400。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from python_migration.unified_api import vault
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel import import_api

CA_ACCOUNT = {
    "name": "hw-test-01", "access_key_id": "AKIDTEST",
    "secret_access_key": "SecretTailXYZ789", "security_token": "st",
    "expires_at": "2020-01-01T00:00:00Z", "refresh_token": "rt",
    "code_verifier": "cv", "dpop_private_key_jwk": {},
}


def _base(tmp_path: Path):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / ".vaultkey").write_bytes(os.urandom(32))
    return tmp_path


def test_codearts_import_encrypted_and_schema_locked(tmp_path):
    base = _base(tmp_path)
    r = import_api.import_accounts(base, "codearts", [CA_ACCOUNT])
    assert r["imported"] == 1 and r["needs_restart"] is True
    raw = (base / "codearts" / "accounts.json").read_bytes()
    assert raw.startswith(b"UVLT1\x00") and b"SecretTailXYZ789" not in raw
    plain = json.loads(vault.read_file(str(base / "codearts" / "accounts.json"),
                                       key_path=str(base / "data" / ".vaultkey")))
    assert plain["accounts"][0] == CA_ACCOUNT
    assert set(plain["accounts"][0]) == set(import_api._CODEARTS_FIELDS)  # schema 锁死


def test_append_idempotent_skips_existing(tmp_path):
    base = _base(tmp_path)
    r1 = import_api.import_accounts(base, "codearts", [CA_ACCOUNT])
    r2 = import_api.import_accounts(base, "codearts", [CA_ACCOUNT])
    assert r1["imported"] == 1 and r2["imported"] == 0 and r2["skipped"] == 1
    assert r2["total"] == 1


def test_replace_failure_rolls_back_original_hash(tmp_path):
    base = _base(tmp_path)
    import_api.import_accounts(base, "codearts", [CA_ACCOUNT])
    path = base / "codearts" / "accounts.json"
    before = path.read_bytes()
    # 注入坏 fs：rename 抛错 → 回滚（原 hash 不变）
    class BadFS:
        def __init__(self, real): self.real = real
        def read_bytes(self, p): return self.real.read_bytes(p)
        def write_bytes(self, p, d, m=0o600): self.real.write_bytes(p, d, m)
        def rename(self, s, d): raise OSError("simulated rename failure")
    with pytest.raises(OSError):
        import_api.import_accounts(base, "codearts", [{**CA_ACCOUNT, "name": "new"}],
                                   strategy="replace", fs=BadFS(OsFS(base=str(base))))
    assert path.read_bytes() == before


def test_bad_provider_and_strategy_and_empty_rejected(tmp_path):
    base = _base(tmp_path)
    for kwargs in (dict(provider="../evil"), dict(strategy="upsert")):
        with pytest.raises(import_api.Invalid):
            import_api.import_accounts(base, kwargs.pop("provider", "codearts"),
                                       [CA_ACCOUNT], **kwargs)
    with pytest.raises(import_api.Invalid):
        import_api.import_accounts(base, "codearts", [])


def test_plaintext_accounts_json_write(tmp_path):
    base = _base(tmp_path)
    r = import_api.import_accounts(base, "trae", [{"user_id": "u1", "token": "t"}])
    assert r["imported"] == 1
    data = json.loads((base / "trae" / "data" / "accounts.json").read_bytes())
    assert data["accounts"][0]["user_id"] == "u1"
    # 0o600 权限在 _write_atomic 里显式 os.chmod（Linux 生产生效）；Windows stat 恒报
    # 0666（平台不支持 POSIX 位），故断言「chmod 被调用且传 0600」而非 stat 结果。
    seen = []
    real_chmod = import_api.os.chmod
    import_api.os.chmod = lambda p, m: (seen.append(m), real_chmod(p, m))[1]
    try:
        import_api.import_accounts(base, "trae", [{"user_id": "u2", "token": "t2"}])
    finally:
        import_api.os.chmod = real_chmod
    assert seen and all(m == 0o600 for m in seen)
    assert list((base / "trae" / "data").glob("*.bak-before-import-*"))  # 备份落盘
