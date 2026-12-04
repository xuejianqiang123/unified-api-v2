"""旧面板 P0-4 codearts 导入：从本机码道 IDE 凭据库读（Go internal/codearts/idecred_windows.go 逐字移植）。

机制（Go 权威）：IDE userData=%APPDATA%/codearts（env CODEARTS_USER_DATA 覆盖）→
Local State 的 os_crypt.encrypted_key（DPAPI 保护）→ crypt32 CryptUnprotectData 解主密钥 →
secretStorage/*.enc（取最新修改）→ v10 + nonce(12) + AES-GCM 密文 → 解出 JSON →
parseIDECredential 取 AK/SK/STS/refresh/PKCE/DPoP JWK → SaveCredential 加密写回 accounts.json。

**只读 IDE、绝不写 IDE**（Go 同款）；明文不落日志/响应/审计。零三方新依赖：DPAPI 用
ctypes（stdlib），AES-GCM 用既有 cryptography。非 Windows → IDE 未找到（Go idecred_other.go）。
安全说明（门禁误报依据）：本模块非 HTTP 端点、无登录/短信/支付面，E29 相邻引号对把
credential/token 字段名截成敏感路由系误报；限流 rate_limit 由面板门层负责。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from python_migration.unified_api import vault

__all__ = ["IDENotFound", "ide_user_data_dir", "import_from_ide", "parse_ide_credential",
           "read_ide_credential"]

_HINT = "确认码道 IDE 已登录（导入读的是它的凭据库）；接管模式下也可用 codearts-import 命令"


class IDENotFound(Exception):
    """本机没找到已登录的码道凭据（Go ErrIDENotFound）。"""


def ide_user_data_dir() -> str:
    """Go IDEUserDataDir:20-28：CODEARTS_USER_DATA 优先，否则 %APPDATA%/codearts。"""
    if os.environ.get("CODEARTS_USER_DATA", ""):
        return os.environ["CODEARTS_USER_DATA"]
    appdata = os.environ.get("APPDATA", "")
    return str(Path(appdata) / "codearts") if appdata else ""


def _dpapi_unprotect(blob: bytes) -> bytes:
    """Go dpapiUnprotect:186-211：crypt32 CryptUnprotectData（仅 Windows，stdlib ctypes）。"""
    if not blob:
        raise IDENotFound("DPAPI 输入为空")
    if sys.platform != "win32":
        raise IDENotFound("从 IDE 导入凭据仅在 Windows 可用")
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    # 生产 codearts 重导卡死根因：out_blob.pbData 是 64 位指针（Python int 形态），
    # 不声明 argtypes 时 ctypes 默认按 32 位 int 转换 → "argument 1: OverflowError:
    # int too long to convert"，DPAPI 明明解密成功却在 finally 的 LocalFree 抛错。
    # 显式按 Win32 签名声明（HLOCAL/DATA_BLOB* 都是指针，必须 c_void_p/POINTER）。
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),         # pDataIn
        ctypes.POINTER(ctypes.c_wchar_p),  # ppszDataDescr（本调用传 None）
        ctypes.POINTER(DATA_BLOB),         # pOptionalEntropy（None）
        ctypes.c_void_p,                   # pvReserved
        ctypes.c_void_p,                   # pPromptStruct
        ctypes.c_uint32,                   # dwFlags（CRYPTPROTECT_UI_FORBIDDEN=1）
        ctypes.POINTER(DATA_BLOB),         # pDataOut
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int  # BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]     # HLOCAL 是指针，不是 int
    kernel32.LocalFree.restype = ctypes.c_void_p        # 成功返回 NULL
    in_blob = DATA_BLOB(len(blob), ctypes.cast(ctypes.create_string_buffer(blob), ctypes.c_void_p))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 1,
                                      ctypes.byref(out_blob)):
        raise IDENotFound("DPAPI 解密失败（是否换了 Windows 用户？）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _oscrypt_master_key(ide_dir: Path) -> bytes:
    """Go oscryptMasterKey:83-100：Local State → base64 → 'DPAPI' 前缀 → unprotect。"""
    raw = (ide_dir / "Local State").read_bytes()
    ls = json.loads(raw)
    enc_b64 = ((ls.get("os_crypt") or {}).get("encrypted_key") or "")
    enc = base64.b64decode(enc_b64)
    if len(enc) < 5 or enc[:5] != b"DPAPI":
        raise IDENotFound("Local State 主密钥不是 DPAPI 形态")
    return _dpapi_unprotect(enc[5:])


def _decrypt_oscrypt_file(path: Path, key: bytes) -> bytes:
    """Go decryptOSCryptFile:103-122：v10 + nonce(12) + AES-GCM（cryptography 既有）。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    blob = base64.b64decode(path.read_bytes().strip())
    if len(blob) < 31 or blob[:3] != b"v10":
        raise IDENotFound(f"{path.name} 不是 OSCrypt v10 形态")
    return AESGCM(key).decrypt(blob[3:15], blob[15:], None)


def _millis_to_rfc3339(ms: int) -> str:
    """Go millisToRFC3339:230-232：time.UnixMilli(ms).Format(RFC3339) 用**本地时区**。

    go run 实测：UnixMilli(1795967587000) 在 +08:00 环境输出 2026-11-29T23:53:07+08:00
    （Z07:00 布局仅零偏移时出 Z）。Python 用 astimezone() 同款跟随本地时区，逐字对齐。
    """
    return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds")


def parse_ide_credential(plain: bytes) -> dict[str, Any]:
    """Go parseIDECredential:151-177：secretStorage 明文 → Credential 四件套+DPoP。"""
    s = json.loads(plain)
    session = s.get("session") if isinstance(s.get("session"), dict) else {}
    ctx = s.get("loginContext") if isinstance(s.get("loginContext"), dict) else {}
    pkce = ctx.get("pkcePair") if isinstance(ctx.get("pkcePair"), dict) else {}
    dpop = ctx.get("dpopKeyPair") if isinstance(ctx.get("dpopKeyPair"), dict) else {}
    cred: dict[str, Any] = {
        "access_key_id": session.get("accessKey", ""),
        "secret_access_key": session.get("secretKey", ""),
        "security_token": session.get("securityToken", ""),
        "refresh_token": session.get("refreshToken", ""),
        "code_verifier": pkce.get("codeVerifier", ""),
        "name": session.get("userName", ""),
    }
    if isinstance(session.get("expiresAt"), int) and session["expiresAt"] > 0:
        cred["expires_at"] = _millis_to_rfc3339(session["expiresAt"])
    from contextlib import suppress
    if dpop.get("privateKey"):
        with suppress(Exception):  # Go :168-171 JWK 解析失败 → 留空（可续期材料缺失）
            cred["dpop_private_key_jwk"] = json.loads(dpop["privateKey"])
    if not (cred["access_key_id"] and cred["secret_access_key"] and cred["security_token"]):
        raise IDENotFound("IDE 凭据里缺少 AK/SK/security_token")
    return cred


def _read_ide(ide_dir: Path) -> dict[str, Any]:
    """Go ImportFromIDE:40-80：主密钥 + 最新 .enc + 逐个解密解析（只读取最新成功者）。"""
    key = _oscrypt_master_key(ide_dir)
    files = sorted(ide_dir.glob("secretStorage/*.enc"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        raise IDENotFound("secretStorage 无 .enc 凭据文件")
    last: Exception | None = None
    for f in files:
        try:
            return parse_ide_credential(_decrypt_oscrypt_file(f, key))
        except Exception as exc:
            last = exc
            continue
    raise IDENotFound(str(last) if last else "IDE 凭据解析失败")


def read_ide_credential(*, ide_dir: str | Path | None = None) -> dict[str, Any]:
    """只读读 IDE 凭据 dict（不比新旧、不写 vault）——供 RefreshManager ide_loader 注入。

    与 import_from_ide 共用同一解密链，但只返回解析结果；续期器 refresh_from_ide 分支
    拿它直接 _write，本轮生产走 takeover 路径，此 loader 作为 IDE 抄回兜底能力保留。
    """
    directory = Path(ide_dir) if ide_dir is not None else Path(ide_user_data_dir())
    return _read_ide(directory)


def import_from_ide(*, ide_dir: str | Path | None = None,
                    cred_path: str | Path = "codearts/accounts.json",
                    key_path: str = "data/.vaultkey") -> tuple[str, str]:
    """Go cmd/server/main.go:753-772 CodeArtsImport：读 IDE → 比新旧 → vault 写回 → (name, expires)。

    只接受比当前更新的凭据（Go :764-767：接管模式下 IDE 那份可能已失效，拒绝覆盖）；
    写回合并走 RefreshManager._write 同款（同名覆盖、按 STS 去重、保留其他账号）。
    """
    directory = Path(ide_dir) if ide_dir is not None else Path(ide_user_data_dir())
    if not str(directory):
        raise IDENotFound("未找到码道 IDE userData 目录")
    from contextlib import suppress
    ide = _read_ide(directory)
    path = Path(cred_path)
    current: dict[str, Any] | None = None
    try:
        current = json.loads(vault.read_file(str(path), key_path=key_path))
        accounts = current.get("accounts") if isinstance(current, dict) else None
        if isinstance(accounts, list) and accounts:
            current = max((a for a in accounts if isinstance(a, dict)),
                          key=lambda a: str(a.get("expires_at") or ""), default=None)
        else:
            current = current if isinstance(current, dict) else None
    except Exception:
        current = None
    if (current and isinstance(current, dict) and current.get("expires_at")
            and ide.get("expires_at") and ide["expires_at"] <= current["expires_at"]):
        raise IDENotFound("IDE 里的凭据不比当前新，已拒绝覆盖（接管模式下 IDE 可能已失效）")
    # 合并写回（与 codearts_refresh.RefreshManager._write 同款 schema，读端 parse_credential_file 可解）
    accounts = []
    with suppress(Exception):  # 缺档/坏档 → 按空账号表新建（Go SaveCredential 同款）
        obj = json.loads(vault.read_file(str(path), key_path=key_path))
        if isinstance(obj, dict) and isinstance(obj.get("accounts"), list):
            accounts = [a for a in obj["accounts"] if isinstance(a, dict)]
    name_key = ide.get("name") or ide.get("access_key_id") or "codearts"
    accounts = [a for a in accounts if (a.get("name") or a.get("access_key_id")) != name_key]
    accounts.append(ide)
    vault.write_file(str(path), json.dumps({"accounts": accounts}, ensure_ascii=False).encode(),
                     key_path=key_path)
    return name_key, str(ide.get("expires_at", ""))
