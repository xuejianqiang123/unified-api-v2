"""豆包本机 profile 只读导入单测（纯 Python；cookie_reader 注入，验 upsert/备份/红线）。"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.unified_api import doubao_ide_import as di

_FULL = {"sessionid": "sid-1", "msToken": "mst-1", "uid_tt": "uid1234567890",
         "web_id": "wid-1", "device_id": "dev-1", "odin_tt": "odin"}
_READER = lambda d, p, h: _FULL if h == "doubao.com" else {}


def test_import_appends_new_account(tmp_path: Path):
    acc = tmp_path / "accounts.json"
    acc.write_text(json.dumps({"accounts": [{"name": "existing", "cookie": "uid_tt=other"}]}))
    prof = tmp_path / "profile"
    prof.mkdir()
    r = di.import_from_local_profile(accounts_path=acc, profile_dir=str(prof), cookie_reader=_READER)
    assert r["imported"] == [{"name": "web-uid12345", "profile": "doubao-profile"}]
    out = json.loads(acc.read_text())["accounts"]
    assert len(out) == 2
    new = [a for a in out if a["name"] == "web-uid12345"][0]
    assert "uid_tt=uid1234567890" in new["cookie"] and "msToken=mst-1" in new["cookie"]
    assert new["web_id"] == "wid-1" and new["device_id"] == "dev-1"
    assert [a for a in out if a["name"] == "existing"]  # 其他账号保留
    assert list((tmp_path / ".trash").glob("accounts.json.*"))  # 备份


def test_import_replaces_same_uid_not_append(tmp_path: Path):
    acc = tmp_path / "accounts.json"
    acc.write_text(json.dumps({"accounts": [
        {"name": "web-uid12345", "cookie": "sessionid=OLD; uid_tt=uid1234567890", "note": "old"}]}))
    prof = tmp_path / "profile"
    prof.mkdir()
    di.import_from_local_profile(accounts_path=acc, profile_dir=str(prof), cookie_reader=_READER)
    out = json.loads(acc.read_text())["accounts"]
    assert len(out) == 1 and "sessionid=sid-1" in out[0]["cookie"]
    assert out[0]["note"] == "本机 profile 导入"


def test_import_rejects_incomplete_cookie(tmp_path: Path):
    acc = tmp_path / "accounts.json"
    acc.write_text(json.dumps({"accounts": []}))
    prof = tmp_path / "profile"
    prof.mkdir()
    r = di.import_from_local_profile(accounts_path=acc, profile_dir=str(prof),
                                     cookie_reader=lambda d, p, h: {"sessionid": "only"})
    assert r["imported"] == [] and r["error"]["code"] == "doubao_profile_incomplete"
    assert json.loads(acc.read_text())["accounts"] == []  # 未写坏


def test_import_missing_profile_honest(tmp_path: Path):
    r = di.import_from_local_profile(accounts_path=tmp_path / "a.json",
                                     profile_dir=str(tmp_path / "nope"), cookie_reader=_READER)
    assert r["error"]["code"] == "doubao_profile_missing"


def test_injected_admin_signatures(tmp_path: Path):
    acc = tmp_path / "accounts.json"
    acc.write_text(json.dumps({"accounts": []}))
    prof = tmp_path / "profile"
    prof.mkdir()
    status, body = di.make_doubao_admin(accounts_path=acc, profile_dir=str(prof),
                                        cookie_reader=_READER)()
    assert status == 200 and json.loads(body)["imported"]
    # ext 签名：import-profile / import-client 都接本机只读 profile（见 test_doubao_ext_restore）；
    # 2026-12-09 用户授权恢复 import-client，故从 503 列表移出——需求变更，非放宽判据。
    ext = di.make_doubao_profile_admin(accounts_path=acc, profile_dir=str(prof),
                                       cookie_reader=_READER)
    st2, b2 = ext("POST", "/admin/accounts/import-profile", b"")
    assert st2 == 200 and json.loads(b2)["ok"] is True
    stc, bc = ext("POST", "/admin/accounts/import-client", b"")
    assert stc == 200 and json.loads(bc)["ok"] is True
    for path in ("/admin/login", "/admin/accounts/remove"):
        stx, bx = ext("POST", path, b"")
        assert stx == 503 and json.loads(bx)["error"]["code"] == "provider_unavailable"


def test_no_checkin_endpoint_touched(tmp_path: Path):
    """红线：导入模块绝不出现任何签到写路径。"""
    src = Path(di.__file__).read_text(encoding="utf-8")
    assert "/checkin" not in src and "checkin" not in src.lower()
