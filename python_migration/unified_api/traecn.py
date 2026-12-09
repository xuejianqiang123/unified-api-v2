"""Trae CN 本机凭据只读解密（Go internal/traecn 的确定化 Python 平移）。

来源：_backup/legacy-go-20261129/internal/traecn/{decrypt.go,salts.go}（只读对照，
Go 全量封存、不执行、不复活）。四个 salt 与算法逐字节照搬——上游 storage.json
加密格式无文档，任何「顺手优化」都会让 SHA512 校验失败（Go decrypt.go:7-8 原注）。

红线：只读 storage.json（不写客户端）、不逆向签名（本模块不做任何逆向，只移植已有
Go 实现）、明文 token 绝不落日志/响应、不碰签到写。

算法（Go decrypt.go:183-221）：
- 密文 base64 → [6B 头][32B 随机][N 密文]
- 头判 encAES / encAESPrivate → salt = xor(saltA,saltB) 或 xor(saltC,saltD)
- key/iv = SHA512(SHA512(random)+salt) 的前 16B / 次 16B（AES-128-CBC）
- 明文 = PKCS7 unpad(CBC decrypt)；前 64B SHA512 必须与剩余 body 的 SHA512 相等
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["Credentials", "STORAGE_KEY", "decrypt_storage_value",
           "decrypt_from_dir", "auto_discover", "edition_dirs"]

STORAGE_KEY = "iCubeAuthInfo://icube.cloudide"

# salts.go:8-34 — 四个 64 字节常量，由 Go 脚本从 Trae2api-cn 导出，未手工转录。
_SALT_A = bytes([
    82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
    124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
    84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
    8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37,
])
_SALT_B = bytes([
    31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
    96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
    160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
    23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125,
])
_SALT_C = bytes([
    191, 192, 216, 250, 122, 246, 220, 97, 31, 254, 98, 27, 8, 72, 71, 176,
    135, 99, 96, 18, 127, 101, 203, 104, 211, 102, 191, 125, 37, 72, 150, 156,
    51, 229, 121, 35, 17, 153, 141, 177, 110, 131, 150, 128, 172, 255, 254, 6,
    18, 140, 55, 62, 236, 249, 135, 64, 135, 12, 117, 4, 89, 149, 168, 209,
])
_SALT_D = bytes([
    246, 204, 26, 232, 232, 70, 129, 109, 223, 146, 169, 242, 23, 241, 105, 145,
    50, 196, 165, 42, 254, 120, 3, 54, 244, 207, 209, 85, 53, 6, 138, 106,
    175, 148, 31, 204, 186, 186, 165, 182, 87, 142, 49, 10, 39, 110, 26, 154,
    86, 56, 173, 125, 18, 64, 198, 225, 99, 99, 83, 82, 191, 134, 76, 170,
])

_ENC_AES = "AES"
_ENC_PRIVATE = "AES_PRIVATE"
_ORDER = ("cn", "solo_cn", "sg", "solo_sg")


@dataclass
class Credentials:
    """解密得到的认证信息；token 等敏感字段只在内存，不落日志。"""
    token: str = ""
    refresh_token: str = ""
    user_id: str = ""
    expired_at: str = ""
    refresh_expired_at: str = ""
    host: str = ""
    edition: str = ""
    raw: dict[str, Any] | None = None


def _xor(a: bytes, b: bytes) -> bytes:
    n = min(len(a), len(b))
    return bytes(x ^ y for x, y in zip(a[:n], b[:n]))


def _detect_enc_type(header: bytes) -> str:
    if len(header) < 6:
        return ""
    if header[:2] == b"tc" and header[2:6] == bytes([0x05, 0x10, 0x00, 0x00]):
        return _ENC_AES
    if header[:6] == bytes([18, 57, 32, 32, 2, 3]):
        return _ENC_PRIVATE
    return ""


def _derive_key_iv(random_bytes: bytes, enc_type: str) -> tuple[bytes, bytes]:
    salt = _xor(_SALT_C, _SALT_D) if enc_type == _ENC_PRIVATE else _xor(_SALT_A, _SALT_B)
    h1 = hashlib.sha512(random_bytes).digest()
    h2 = hashlib.sha512(h1 + salt).digest()
    return h2[:16], h2[16:32]


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if pad < 1 or pad > 16 or pad > len(data):
        return data
    if any(b != pad for b in data[-pad:]):
        return data
    return data[:-pad]


def _eq(a: bytes, b: bytes) -> bool:
    if len(a) != len(b):
        return False
    diff = 0
    for x, y in zip(a, b):
        diff |= x ^ y
    return diff == 0


def decrypt_storage_value(b64: str) -> str:
    """解密单个 tc 格式密文值；哈希校验失败即拒绝（不可信）。"""
    try:
        buf = base64.b64decode(b64)
    except Exception as exc:
        raise ValueError(f"base64 解码失败: {type(exc).__name__}") from exc
    if len(buf) < 38 + 16:
        raise ValueError(f"密文长度异常: {len(buf)} 字节")
    header, random_bytes, encrypted = buf[:6], buf[6:38], buf[38:]
    enc_type = _detect_enc_type(header)
    if not enc_type:
        raise ValueError(f"未知的加密类型，header={header.hex()}")
    key, iv = _derive_key_iv(random_bytes, enc_type)
    if len(encrypted) % 16 != 0:
        raise ValueError("密文长度不是块大小的整数倍")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        decrypted = dec.update(encrypted) + dec.finalize()
    except ImportError as exc:
        raise ValueError("缺 cryptography，无法解密 Trae 凭据") from exc
    if len(decrypted) < 64:
        raise ValueError("解密结果过短")
    stored, body = decrypted[:64], _pkcs7_unpad(decrypted[64:])
    if not _eq(stored, hashlib.sha512(body).digest()):
        raise ValueError("哈希校验失败：解密结果不可信（salt 或算法与当前版本不匹配）")
    return body.decode("utf-8")


def _decode_credentials(plain: str) -> Credentials:
    try:
        obj = json.loads(plain)
    except ValueError as exc:
        raise ValueError("认证明文不是合法 JSON") from exc
    if not isinstance(obj, dict):
        raise ValueError("认证明文不是 JSON 对象")
    token = str(obj.get("token") or "")
    if not token:
        raise ValueError("认证信息里没有 token")
    return Credentials(
        token=token, refresh_token=str(obj.get("refreshToken") or ""),
        user_id=str(obj.get("userId") or ""), expired_at=str(obj.get("expiredAt") or ""),
        refresh_expired_at=str(obj.get("refreshExpiredAt") or ""),
        host=str(obj.get("host") or ""), raw=obj)


def edition_dirs(*, appdata: str | None = None) -> dict[str, str]:
    """Go EditionDirs：四版本 User 目录（存在性由调用方判断）。"""
    base = appdata or os.environ.get("APPDATA") or str(
        Path.home() / "AppData" / "Roaming")
    return {
        "cn": str(Path(base) / "Trae CN" / "User"),
        "solo_cn": str(Path(base) / "TRAE SOLO CN" / "User"),
        "sg": str(Path(base) / "Trae" / "User"),
        "solo_sg": str(Path(base) / "TRAE SOLO" / "User"),
    }


def decrypt_from_dir(user_dir: str | Path) -> Credentials:
    """从某版本 User 目录只读解出认证信息。"""
    path = Path(user_dir) / "globalStorage" / "storage.json"
    try:
        storage = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"读取 storage.json 失败: {path}") from exc
    except ValueError as exc:
        raise ValueError("storage.json 不是合法 JSON") from exc
    if not isinstance(storage, dict):
        raise ValueError("storage.json 不是 JSON 对象")
    value = storage.get(STORAGE_KEY)
    if not isinstance(value, str) or not value:
        raise ValueError(f"storage.json 中缺少 {STORAGE_KEY}（该版本可能未登录）")
    if value.startswith("{"):  # 国际版曾明文存储
        return _decode_credentials(value)
    return _decode_credentials(decrypt_storage_value(value))


def auto_discover(*, appdata: str | None = None,
                  now_fn: Any = None) -> tuple[Credentials, str]:
    """依次尝试各版本，返回首个 token 未过期的凭据；全过期则返回首个可解密的。"""
    dirs = edition_dirs(appdata=appdata)
    first: tuple[Credentials, str] | None = None
    last_err: Exception | None = None
    import datetime as _dt
    now = (now_fn or (lambda: _dt.datetime.now(_dt.timezone.utc)))()
    for ed in _ORDER:
        user_dir = dirs.get(ed)
        if not user_dir or not Path(user_dir).is_dir():
            continue
        try:
            cred = decrypt_from_dir(user_dir)
        except Exception as exc:
            last_err = exc
            continue
        cred.edition = ed
        exp = _parse_time(cred.expired_at)
        if exp is None or exp >= now:
            return cred, ed
        if first is None:
            first = (cred, ed)
    if first is not None:
        return first
    if last_err is not None:
        raise last_err
    raise ValueError("未找到可用的 Trae 登录凭证")


def _parse_time(s: str) -> Any:
    if not s:
        return None
    import datetime as _dt
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S"):
        try:
            t = _dt.datetime.strptime(s, fmt)
            return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)
        except ValueError:
            continue
    return None
