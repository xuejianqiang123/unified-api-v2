"""恢复豆包客户端导入与粘贴 Cookie（2026-12-09 用户授权照 Go 恢复）。

Go 真实现只读对照：panel_doubao_client.go（读客户端 profile 取 msToken）、
panel_accounts.go:293 panelDBCookie（name+cookie+note 落盘 accounts.json）。

本次在 `doubao_ide_import.make_doubao_profile_admin` 上扩两条路径：
- /admin/accounts/import-client → 复用 import_from_local_profile（只读已登录 profile）；
- /admin/accounts/cookie       → name+cookie+note 按 uid_tt 去重 upsert（单写者 + .trash）。

红线：只读 profile、不重导 Cookie、不逆向签名、不碰签到写；
login/remove 仍诚实 503（无 provider、无对应能力，不伪造成功）。

变异反证：
- import-client 分支退回 503 → 用例变红；
- cookie 分支不按 uid_tt 去重 → 覆盖用例变红；
- cookie 分支写出签到路径 → 红线用例变红。
"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.unified_api import doubao_ide_import as di

_FULL = {"sessionid": "sid-1", "msToken": "mst-1", "uid_tt": "uid1234567890",
         "web_id": "wid-1", "device_id": "dev-1"}
_READER = lambda d, p, h: _FULL if h == "doubao.com" else {}


def _acc(tmp_path: Path, rows=None):
    p = tmp_path / "accounts.json"
    p.write_text(json.dumps({"accounts": rows if rows is not None else []}))
    return p


def _admin(tmp_path: Path, acc=None, reader=_READER):
    return di.make_doubao_profile_admin(
        accounts_path=acc or _acc(tmp_path), profile_dir=str(tmp_path / "profile"),
        cookie_reader=reader)


# ---------------------------------------------------------------- import-client ----------------------------------------------------------------
def test_import_client_reads_local_profile(tmp_path):
    (tmp_path / "profile").mkdir()
    acc = _acc(tmp_path)
    status, body = _admin(tmp_path, acc)("POST", "/admin/accounts/import-client", b"")
    assert status == 200
    d = json.loads(body)
    assert d["ok"] is True and d["has_mstoken"] is True
    assert d["imported"] and d["imported"][0]["profile"] == "doubao-profile"
    out = json.loads(acc.read_text())["accounts"]
    assert len(out) == 1 and "msToken=mst-1" in out[0]["cookie"]


def test_import_client_missing_profile_honest(tmp_path):
    # profile 不存在 → 明确 400，不伪造账号。
    acc = _acc(tmp_path)
    status, body = _admin(tmp_path, acc)("POST", "/admin/accounts/import-client", b"")
    assert status == 400
    assert json.loads(body)["code"] == "doubao_profile_missing"
    assert json.loads(acc.read_text())["accounts"] == []


# ---------------------------------------------------------------- 粘贴 Cookie ----------------------------------------------------------------
def test_paste_cookie_appends_and_persists(tmp_path):
    acc = _acc(tmp_path)
    payload = json.dumps({"name": "my-doubao",
                          "cookie": "sessionid=s1; uid_tt=uidABC123; msToken=m1",
                          "note": "手动粘贴"}).encode()
    status, body = _admin(tmp_path, acc)("POST", "/admin/accounts/cookie", payload)
    assert status == 200
    d = json.loads(body)
    assert d["ok"] is True and d["persisted"] is True and d["name"] == "my-doubao"
    out = json.loads(acc.read_text())["accounts"]
    assert len(out) == 1
    assert out[0]["name"] == "my-doubao"
    assert "uid_tt=uidABC123" in out[0]["cookie"] and out[0]["note"] == "手动粘贴"
    assert list((tmp_path / ".trash").glob("accounts.json.*"))  # 单写者备份


def test_paste_cookie_replaces_same_uid(tmp_path):
    acc = _acc(tmp_path, [{"name": "old", "cookie": "sessionid=OLD; uid_tt=uidABC123",
                           "note": "old"}])
    payload = json.dumps({"name": "new", "cookie": "sessionid=NEW; uid_tt=uidABC123",
                          "note": "updated"}).encode()
    status, _ = _admin(tmp_path, acc)("POST", "/admin/accounts/cookie", payload)
    assert status == 200
    out = json.loads(acc.read_text())["accounts"]
    assert len(out) == 1  # 按 uid_tt 覆盖，不追加
    assert "sessionid=NEW" in out[0]["cookie"] and out[0]["note"] == "updated"


def test_paste_cookie_rejects_empty(tmp_path):
    acc = _acc(tmp_path)
    for payload in (b'{"name":"","cookie":"x"}', b'{"name":"n","cookie":"  "}', b"{}"):
        status, body = _admin(tmp_path, acc)("POST", "/admin/accounts/cookie", payload)
        assert status == 400
        assert json.loads(body)["error"]["code"] == "bad_request"
    assert json.loads(acc.read_text())["accounts"] == []  # 未写坏


# ---------------------------------------------------------------- 诚实 503 与红线 ----------------------------------------------------------------
def test_login_and_remove_still_honest_503(tmp_path):
    acc = _acc(tmp_path)
    admin = _admin(tmp_path, acc)
    for path in ("/admin/login", "/admin/accounts/remove"):
        status, body = admin("POST", path, b"")
        assert status == 503
        assert json.loads(body)["error"]["code"] == "provider_unavailable"


def test_no_checkin_endpoint_touched(tmp_path):
    src = Path(di.__file__).read_text(encoding="utf-8")
    assert "/checkin" not in src and "checkin" not in src.lower()
