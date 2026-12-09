"""Trae CN 本机凭据只读解密（Go internal/traecn 确定化平移）回归。

核心判据：用**本机真实 storage.json** 解密必须成功且 SHA512 校验通过——
这是唯一能证明 salt/算法逐字节正确的测试（伪造向量无法验证这点）。

红线：只读、不写客户端、无签到写、token 不落日志。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from python_migration.unified_api import traecn


def test_real_local_storage_decrypts():
    """本机真凭据：解密成功 + token 非空（SHA512 内部已校验）。"""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return  # 非 Windows CI：跳过本机条件
    p = Path(appdata) / "Trae CN" / "User" / "globalStorage" / "storage.json"
    if not p.is_file():
        return
    cred = traecn.decrypt_from_dir(p.parent.parent)
    assert cred.token
    assert cred.user_id
    assert isinstance(cred.raw, dict)


def test_auto_discover_finds_valid_credential():
    appdata = os.environ.get("APPDATA")
    if not appdata or not (Path(appdata) / "Trae CN" / "User").is_dir():
        return
    cred, ed = traecn.auto_discover(appdata=appdata)
    assert ed in traecn._ORDER
    assert cred.token and cred.edition == ed


def test_corrupt_ciphertext_rejected():
    """篡改密文 → SHA512 校验必失败，不返回不可信明文。"""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return
    p = Path(appdata) / "Trae CN" / "User" / "globalStorage" / "storage.json"
    if not p.is_file():
        return
    raw = json.loads(p.read_text(encoding="utf-8"))
    value = raw[traecn.STORAGE_KEY]
    if value.startswith("{"):
        return
    buf = bytearray(base64.b64decode(value))
    buf[-1] ^= 0xFF
    try:
        traecn.decrypt_storage_value(base64.b64encode(bytes(buf)).decode())
    except ValueError as exc:
        assert "哈希校验失败" in str(exc)
    else:
        raise AssertionError("篡改密文竟通过校验")


def test_synthetic_plaintext_and_bad_format():
    """明文 JSON 直解；缺 token / 非 JSON / 短密文均明确拒绝。"""
    c = traecn._decode_credentials('{"token":"t1","userId":"u1"}')
    assert c.token == "t1" and c.user_id == "u1"
    for bad in ('{"no":"token"}', "not-json", "[]"):
        try:
            traecn._decode_credentials(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(bad)
    try:
        traecn.decrypt_storage_value(base64.b64encode(b"short").decode())
    except ValueError as exc:
        assert "长度异常" in str(exc)
    else:
        raise AssertionError("短密文未拒绝")


def test_edition_dirs_cover_four_editions():
    dirs = traecn.edition_dirs(appdata="C:/appdata")
    assert set(dirs) == {"cn", "solo_cn", "sg", "solo_sg"}
    assert dirs["cn"].endswith("Trae CN/User") or dirs["cn"].endswith("Trae CN\\User")


def test_no_checkin_and_no_write(tmp_path):
    """红线：模块无签到写、无写 storage.json 代码。"""
    src = Path(traecn.__file__).read_text(encoding="utf-8")
    assert "checkin" not in src.lower()
    assert "write_text" not in src and "open(" not in src
