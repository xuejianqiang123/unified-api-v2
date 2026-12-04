"""Chromium 系浏览器（Edge/Chrome/Electron）profile 只读 cookie 提取（纯 Python）。

功能对照 _backup/legacy-go-20261129/internal/browsercookie/cookie_windows.go（只读、不照抄实现）：
  Local State 的 os_crypt.encrypted_key --DPAPI--> AES-256 key
  Network/Cookies 的 encrypted_value --v10/v11 + AES-GCM--> 明文
  Chromium 130+ 的 GCM 明文前有 32 字节完整性头（strip_hash_prefix 剥掉）

前置：目标 profile 必须已退出。Windows 对 sqlite 文件加独占锁，进程运行期间打不开。
只读纪律：**绝不写 profile**（sqlite mode=ro）；不重导 Cookie、不逆向签名；明文不落日志。
DPAPI 用 stdlib ctypes（64 位指针 argtypes 已按 codearts_ide_import 的修复版声明），
AES-GCM 用既有 cryptography；sqlite 用 stdlib。非 Windows → 明确报错。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from pathlib import Path
from typing import Any

__all__ = [
    "CookieError", "chromium_user_data_dir", "read_chromium_cookie",
    "decrypt_value", "strip_hash_prefix", "all_printable_ascii", "join_header",
]

# 供端点翻译的 lock 错误特征（Go translateLockErr:244 同款）
_LOCK_HINTS = ("unable to open database file", "database is locked",
               "sharing violation", "access is denied", "database is busy")


class CookieError(Exception):
    """profile 不存在 / 未登录 / 被独占 / 解密链不匹配的统一异常。"""


def chromium_user_data_dir(app: str) -> str:
    """专用登录 profile 位置（Go loomyProfileDir/doubaoProfileDir 同款）。

    %LOCALAPPDATA%/unified-api-v2/<app>-profile；LOCALAPPDATA 缺失时回退
    USERPROFILE/AppData/Local（Go panel_doubao_login.go:70-77）。env 覆盖：
    LOOMY_PROFILE_DIR / DOUBAO_PROFILE_DIR（便于测试与专用路径）。
    """
    env_key = f"{app.upper()}_PROFILE_DIR"
    if os.environ.get(env_key, ""):
        return os.environ[env_key]
    base = os.environ.get("LOCALAPPDATA", "")
    if not base:
        home = os.environ.get("USERPROFILE", "")
        base = str(Path(home) / "AppData" / "Local") if home else ""
    return str(Path(base) / "unified-api-v2" / f"{app}-profile") if base else ""


def _dpapi_unprotect(blob: bytes) -> bytes:
    """crypt32 CryptUnprotectData（stdlib ctypes，与 codearts_ide_import 同款 64 位安全声明）。"""
    if not blob:
        raise CookieError("DPAPI 输入为空")
    if sys.platform != "win32":
        raise CookieError("本机 cookie 导入仅在 Windows 可用")

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    # HLOCAL / DATA_BLOB* 都是指针，必须显式声明，否则 LocalFree 把 64 位指针按
    # 32 位 int 转换 → OverflowError: int too long to convert（codearts 同款根因）。
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB), ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    in_blob = DATA_BLOB(len(blob), ctypes.cast(ctypes.create_string_buffer(blob), ctypes.c_void_p))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 1,
                                      ctypes.byref(out_blob)):
        raise CookieError("DPAPI 解密失败（是否换了 Windows 用户？）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _load_aes_key(user_data_dir: Path) -> bytes:
    """Go loadAESKey:67-91：Local State → base64 → DPAPI 前缀 → unprotect。"""
    try:
        raw = (user_data_dir / "Local State").read_bytes()
    except Exception as exc:
        raise CookieError(f"读取 Local State 失败（profile 是否启动过？）: {exc}") from exc
    try:
        st = json.loads(raw)
    except Exception as exc:
        raise CookieError(f"Local State 不是合法 JSON: {exc}") from exc
    enc_b64 = ((st.get("os_crypt") or {}).get("encrypted_key") or "") if isinstance(st, dict) else ""
    if not enc_b64:
        raise CookieError("Local State 中没有 os_crypt.encrypted_key")
    try:
        key = base64.b64decode(enc_b64)
    except Exception as exc:
        raise CookieError(f"encrypted_key base64 解码失败: {exc}") from exc
    if len(key) < 5 or key[:5] != b"DPAPI":
        raise CookieError("加密密钥不是 DPAPI 格式（可能与当前 Windows 用户不匹配）")
    aes = _dpapi_unprotect(key[5:])
    if len(aes) != 32:
        raise CookieError(f"AES key 长度应为 32，实际 {len(aes)}")
    return aes


def decrypt_value(enc: bytes, key: bytes) -> str:
    """Go decryptValue:119-151：v10/v11 = 前缀3 + nonce12 + 密文+tag16 → AES-GCM。

    v20（app-bound）明确不支持 → 抛错由调用方跳过；其它前缀当明文（早期版本）。
    """
    if len(enc) < 3:
        raise CookieError("密文过短")
    prefix = enc[:3]
    if prefix in (b"v10", b"v11"):
        payload = enc[3:]
        if len(payload) < 12 + 16:
            raise CookieError("密文长度不足（缺 nonce 或 tag）")
        if len(key) != 32:
            raise CookieError(f"AES key 长度应为 32，实际 {len(key)}")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            plain = AESGCM(key).decrypt(payload[:12], payload[12:], None)
        except Exception as exc:
            raise CookieError(f"GCM 解密失败（key 与数据不匹配）: {exc}") from exc
        # latin-1 是字节↔字符一一映射：GCM 明文前 32 字节是二进制完整性头，
        # 用 utf-8/replace 会把非 UTF-8 字节换成 U+FFFD（3 字节），重新编码后
        # 头长度错位 → strip_hash_prefix 剥切失败。这里保留原始字节序列。
        return plain.decode("latin-1")
    if prefix == b"v20":
        raise CookieError("该 cookie 使用 app-bound 加密（v20），暂不支持")
    return enc.decode("latin-1")


def all_printable_ascii(b: bytes) -> bool:
    """Go allPrintableASCII:153-160：0x20..0x7e 才算可打印。"""
    return all(0x20 <= c <= 0x7E for c in b)


def strip_hash_prefix(v: bytes) -> bytes:
    """Go stripHashPrefix:162-174：头含非可打印 + 后段全可打印才剥 32 字节。

    判据保守：旧格式（整段纯 ASCII）不会被误切。宁可少剥也不能把值切断。
    """
    if len(v) <= 32:
        return v
    if not all_printable_ascii(v[:32]) and all_printable_ascii(v[32:]):
        return v[32:]
    return v


def _read_values(cookies_path: Path, key: bytes, host_suffix: str) -> dict[str, str]:
    """Go readValues:176-223：只读 sqlite 查询 + 逐条解密；单条失败不影响整体。"""
    try:
        import sqlite3
        dsn = "file:" + cookies_path.as_posix() + "?mode=ro"
        con = sqlite3.connect(dsn, uri=True, timeout=2)
        try:
            rows = con.execute(
                "select host_key, name, value, encrypted_value from cookies where host_key like ?",
                (f"%{host_suffix}%",),
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:
        msg = str(exc).lower()
        if any(h in msg for h in _LOCK_HINTS):
            raise CookieError("目标浏览器正在运行并独占 Cookies 文件，请完全关闭该窗口后重试") from exc
        raise CookieError(f"查询 cookies 表失败: {exc}") from exc

    out: dict[str, str] = {}
    for host, name, plain, encrypted in rows:
        if not name:
            continue
        if plain:
            out[name] = str(plain)
            continue
        if not encrypted:
            continue
        try:
            val = decrypt_value(bytes(encrypted), key)
        except Exception:
            continue  # 单条解不出不影响整体（v20 / key 不匹配）
        raw = strip_hash_prefix(val.encode("latin-1"))
        if not all_printable_ascii(raw):
            continue  # 剥完仍不可打印 → 格式未知，宁可不导入也不写垃圾
        out[name] = raw.decode("ascii")
    return out


def read_chromium_cookie(user_data_dir: str | Path, profile: str, host_suffix: str) -> dict[str, str]:
    """Go Read:54-64：读 profile 里 hostSuffix 域的 cookie（只读，绝不写 profile）。"""
    directory = Path(user_data_dir)
    if not directory.is_dir():
        raise CookieError(f"未找到登录 profile（{directory}）")
    key = _load_aes_key(directory)
    cookies_path = directory / profile / "Network" / "Cookies"
    if not cookies_path.is_file():
        raise CookieError(f"未找到 Cookies 库（{cookies_path}）：该 profile 可能还没打开过或路径不对")
    return _read_values(cookies_path, key, host_suffix)


def join_header(values: dict[str, str], prefer: list[str] | None = None) -> str:
    """Go JoinHeader:252-273：prefer 里的键排前，其余字典序；拼成 k=v; 串。"""
    seen: set[str] = set()
    parts: list[str] = []
    for k in prefer or []:
        if k in values and k not in seen:
            parts.append(f"{k}={values[k]}")
            seen.add(k)
    for k in sorted(values):
        if k not in seen:
            parts.append(f"{k}={values[k]}")
    return "; ".join(parts)
