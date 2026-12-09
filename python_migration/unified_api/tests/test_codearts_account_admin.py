"""CodeArts 账号删除/停用写口机制测试（Validation-First V1-V10）。

判据全部落临时目录，不碰仓库 codearts/accounts.json。
凭据档为 UVLT1 加密；断言解密后的 names，绝不打印密钥。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from python_migration.unified_api import codearts_account_admin as adm
from python_migration.unified_api import codearts_client, vault


def _acct(name: str, exp: str, ak: str = "AK") -> dict:
    return {"name": name, "access_key_id": ak, "secret_access_key": "SK" + name,
            "security_token": "ST" + name, "expires_at": exp,
            "refresh_token": "RT" + name, "code_verifier": "CV" + name,
            "dpop_private_key_jwk": {}}


@pytest.fixture()
def base(tmp_path: Path):
    (tmp_path / "codearts").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".vaultkey").write_bytes(os.urandom(32))
    raw = json.dumps({"accounts": [_acct("older", "2026-12-09T10:00:00Z"),
                                   _acct("newer", "2026-12-09T12:00:00Z")]}).encode()
    vault.write_file(str(tmp_path / "codearts" / "accounts.json"), raw,
                     key_path=str(tmp_path / "data" / ".vaultkey"))
    return tmp_path


def _names(base: Path) -> list[str]:
    raw = vault.read_file(str(base / "codearts" / "accounts.json"),
                          key_path=str(base / "data" / ".vaultkey"))
    return [a["name"] for a in json.loads(raw)["accounts"]]


def _raw_hash(base: Path) -> bytes:
    return (base / "codearts" / "accounts.json").read_bytes()


# ---- V1 删除基本 ----
def test_v1_remove_account(base):
    before = len(list((base / "codearts" / ".trash").glob("*"))) if (base / "codearts" / ".trash").exists() else 0
    result = adm.remove_account(base, "newer")
    assert result == {"removed": "newer", "total": 1}
    assert _names(base) == ["older"]
    after = len(list((base / "codearts" / ".trash").glob("*")))
    assert after == before + 1  # .trash 备份加密原档


# ---- V2 删除不存在 ----
def test_v2_remove_missing_keeps_file(base):
    h = _raw_hash(base)
    with pytest.raises(adm.NotFound):
        adm.remove_account(base, "ghost")
    assert _raw_hash(base) == h
    assert _names(base) == ["older", "newer"]


# ---- V3 删除非法名 ----
@pytest.mark.parametrize("bad", ["", "  ", "../x", "a/b", "a\\b", ".", ".."])
def test_v3_remove_invalid_name(base, bad):
    h = _raw_hash(base)
    with pytest.raises(adm.Invalid):
        adm.remove_account(base, bad)
    assert _raw_hash(base) == h


# ---- V4 删除唯一账号 ----
def test_v4_remove_last_account(base):
    adm.remove_account(base, "older")
    adm.remove_account(base, "newer")
    assert _names(base) == []
    assert adm.active_credential(base) is None


# ---- V5 停用基本：凭据档哈希不变 ----
def test_v5_disable_keeps_cred_file(base):
    h = _raw_hash(base)
    r = adm.set_disabled(base, "newer", True)
    assert r == {"name": "newer", "disabled": True, "found": True, "changed": True}
    assert _raw_hash(base) == h
    assert adm.read_disabled(base) == {"newer"}


# ---- V6 停用取消 + 幂等 + 不存在 ----
def test_v6_disable_toggle_idempotent(base):
    adm.set_disabled(base, "newer", True)
    r2 = adm.set_disabled(base, "newer", True)
    assert r2["changed"] is False
    r3 = adm.set_disabled(base, "newer", False)
    assert r3["disabled"] is False and r3["changed"] is True
    assert adm.read_disabled(base) == set()
    with pytest.raises(adm.NotFound):
        adm.set_disabled(base, "ghost", True)


# ---- V7 停用过滤分发：禁用最晚账号 → loader 返回次新；全停 → None ----
def test_v7_disable_filters_dispatch(base):
    cred = adm.active_credential(base)
    assert cred["name"] == "newer"
    adm.set_disabled(base, "newer", True)
    cred = adm.active_credential(base)
    assert cred["name"] == "older"  # 过滤掉最晚的 newer 后取次新
    adm.set_disabled(base, "older", True)
    assert adm.active_credential(base) is None


# ---- V8 视图 enabled 字段 ----
def test_v8_view_row_disabled(base):
    from python_migration.unified_api.panel import views
    rows = views.aggregate(str(base))["pools"]
    ca = next(p for p in rows if p["pool"] == "codearts")
    assert {r["name"] if "name" in r else r["id"]: r["enabled"] for r in ca["rows"]} == {
        "older": True, "newer": True}
    adm.set_disabled(base, "newer", True)
    ca = next(p for p in views.aggregate(str(base))["pools"] if p["pool"] == "codearts")
    row = next(r for r in ca["rows"] if r["id"] == "newer")
    assert row["enabled"] is False
    assert row["status_reason"] == "disabled"


# ---- V9 删除后 disabled.json 同步移除 ----
def test_v9_remove_clears_disabled(base):
    adm.set_disabled(base, "newer", True)
    assert "newer" in adm.read_disabled(base)
    adm.remove_account(base, "newer")
    assert adm.read_disabled(base) == set()


# ---- V10 坏 disabled.json fail-soft ----
def test_v10_corrupt_disabled_failsoft(base):
    p = base / "codearts" / "disabled.json"
    p.write_text("{bad json", encoding="utf-8")
    assert adm.read_disabled(base) == set()
    assert adm.active_credential(base)["name"] == "newer"


def test_v11_disabled_account_still_in_cred_file(base):
    """停用只影响分发，不删凭据：后台续期仍可续该账号（已知行为，不视为分发）。"""
    adm.set_disabled(base, "newer", True)
    assert adm.read_disabled(base) == {"newer"}
    assert _names(base) == ["older", "newer"]  # 凭据仍在，随时可启用
    assert adm.active_credential(base)["name"] == "older"
    adm.set_disabled(base, "newer", False)
    assert adm.active_credential(base)["name"] == "newer"  # 启用即恢复
