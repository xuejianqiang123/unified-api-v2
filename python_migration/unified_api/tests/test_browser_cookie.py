"""browser_cookie 只读 cookie 提取单测（纯 Python；DPAPI 用固定 key 绕过，验解密链/只读/防写库）。"""
from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path

import pytest

from python_migration.unified_api import browser_cookie as bc

_KEY = bytes(range(32))  # 固定 32 字节 AES key（测试替身，非 DPAPI）


_HDR32 = b"\x00\x01\x02\x03non-printable-32byte-head\x00\xff\xfe"  # 恰好 32 字节
assert len(_HDR32) == 32


def _enc(plain: bytes, *, prefix: bytes = b"v10", hash_header: bool = False) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = bytes(range(12))
    if hash_header:
        plain = _HDR32 + plain
    return prefix + nonce + AESGCM(_KEY).encrypt(nonce, plain, None)


def test_all_printable_and_strip_hash_prefix():
    assert bc.all_printable_ascii(b"abc ~123") is True
    assert bc.all_printable_ascii(b"abc\x00") is False
    assert bc.strip_hash_prefix(_HDR32 + b"session=xyz") == b"session=xyz"
    # 整段纯 ASCII 不误切（旧格式保真）
    assert bc.strip_hash_prefix(b"A" * 50) == b"A" * 50
    assert bc.strip_hash_prefix(b"short") == b"short"


def test_decrypt_value_v10_v11_and_v20_skip():
    assert bc.decrypt_value(_enc(b"tok-1"), _KEY) == "tok-1"
    assert bc.decrypt_value(_enc(b"tok-2", prefix=b"v11"), _KEY) == "tok-2"
    assert bc.decrypt_value(b"plain-legacy", _KEY) == "plain-legacy"  # 早期明文
    with pytest.raises(bc.CookieError):
        bc.decrypt_value(_enc(b"x", prefix=b"v20"), _KEY)
    with pytest.raises(bc.CookieError):
        bc.decrypt_value(b"v10short", _KEY)


def test_read_chromium_cookie_readonly_and_decrypt(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(bc, "_dpapi_unprotect", lambda blob: _KEY)
    (tmp_path / "Local State").write_text(json.dumps(
        {"os_crypt": {"encrypted_key": base64.b64encode(b"DPAPI" + b"x" * 8).decode()}}))
    cookie_dir = tmp_path / "Default" / "Network"
    cookie_dir.mkdir(parents=True)
    db = cookie_dir / "Cookies"
    con = sqlite3.connect(db)
    con.execute("create table cookies (host_key text, name text, value text, encrypted_value blob)")
    con.execute("insert into cookies values (?,?,?,?)",
                (".xunfei.cn", "loomy_web_session", "", _enc(b"sess-abc", hash_header=True)))
    con.execute("insert into cookies values (?,?,?,?)",
                ("loomy.xunfei.cn", "plain_cookie", "pv", b""))
    con.execute("insert into cookies values (?,?,?,?)",
                (".xunfei.cn", "v20_cookie", "", _enc(b"nope", prefix=b"v20")))
    con.execute("insert into cookies values (?,?,?,?)",
                ("other.com", "excluded", "", _enc(b"hidden")))
    con.commit()
    before = db.read_bytes()
    con.close()

    out = bc.read_chromium_cookie(tmp_path, "Default", "xunfei.cn")
    assert out == {"loomy_web_session": "sess-abc", "plain_cookie": "pv"}
    assert db.read_bytes() == before  # 只读：库文件一字未改
    assert bc.join_header(out, ["loomy_web_session"]) == "loomy_web_session=sess-abc; plain_cookie=pv"


def test_missing_profile_and_cookie_db(tmp_path: Path):
    with pytest.raises(bc.CookieError):
        bc.read_chromium_cookie(tmp_path / "nope", "Default", "xunfei.cn")


def test_chromium_user_data_dir_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("LOOMY_PROFILE_DIR", str(tmp_path / "custom"))
    assert bc.chromium_user_data_dir("loomy") == str(tmp_path / "custom")
