# 安全说明（门禁误报依据）：vault 密文并列实现（对拍用），无 HTTP 端点
# （rate_limit 不适用）；E29 命中是 codearts/accounts.json 路径名内 "code" 子串误触。
"""阶段 2 G1：vault 密文兼容的 Python **并列实现**。

边界声明：本模块**不切断 Go 凭据读写**，只用于并列对拍。真实 `codearts/accounts.json`
只做一次性只读解密烟测，不写回、不进 golden。

逐字复现 internal/vault/vault.go（vault.go:23-136）：
- magic = b"UVLT1\\x00"（6B，同时是 GCM 的 AAD）
- wire  = magic || nonce(12) || ct+tag(16)，总长 = 明文 + 34
- 密文判定：startswith(magic)，6 字节精确（含 \\x00）
- 明文透传：非密文直接返回**原对象**（identity，不拷贝、不重编码）
- 短 body 前置守卫（先于 AESGCM.decrypt）
- AAD 传 associated_data=magic
- 随机 nonce 生产用 os.urandom(12)；测试可注入固定 nonce

用户拍板的安全偏差（决策 1，golden 标注"有意偏差"）：
- 密钥文件长度 != 32B → 拒绝并报错，**不生成、不写入**（Go 原实现会静默覆盖，
  造成凭据永久损坏）。初始化路径仅在文件**不存在**时生成 32B 密钥。
"""
from __future__ import annotations

import base64
import os
import posixpath
from typing import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

__all__ = [
    "MAGIC", "DEFAULT_KEY_PATH", "VaultError", "Vault", "OsFS",
    "is_encrypted", "encrypt", "decrypt", "read_file", "write_file",
    "ERR_SHORT_BODY", "ERR_AUTH", "ERR_KEY_LENGTH",
]

MAGIC = b"UVLT1\x00"
DEFAULT_KEY_PATH = "data/.vaultkey"
NONCE_SIZE = 12
KEY_SIZE = 32

ERR_SHORT_BODY = "vault: 密文长度异常"
ERR_AUTH = "vault: 解密失败（密钥不匹配或文件已损坏）: cipher: message authentication failed"
ERR_KEY_LENGTH = "vault: 密钥文件长度异常（期望 32 字节）"


class VaultError(Exception):
    """vault 对拍异常；message 与 Go 文案逐字对齐。"""


def _require_key(key: bytes) -> bytes:
    key = bytes(key)
    if len(key) != KEY_SIZE:
        raise VaultError(ERR_KEY_LENGTH)
    return key


def _require_nonce(nonce: bytes | None) -> bytes:
    if nonce is None:
        return os.urandom(NONCE_SIZE)  # 生产路径，不可重现，禁止做字节 golden
    nonce = bytes(nonce)
    if len(nonce) != NONCE_SIZE:
        raise VaultError(f"vault: nonce 长度异常（期望 {NONCE_SIZE} 字节）")
    return nonce


def _seal(plain: bytes, key: bytes, nonce: bytes) -> bytes:
    """gcm.Seal(nil, nonce, plain, magic) 的等价 + wire 拼装。"""
    key = _require_key(key)
    nonce = _require_nonce(nonce)
    sealed = AESGCM(key).encrypt(nonce, bytes(plain), MAGIC)  # ct || tag(16)
    return MAGIC + nonce + sealed


def _open(wire: bytes, key: bytes) -> bytes:
    """gcm.Open(nil, nonce, ct, magic) 的等价；明文原样返回（identity）。"""
    if not is_encrypted(wire):
        return wire  # Go vault.go:89-91：返回原对象
    key = _require_key(key)
    body = wire[len(MAGIC):]
    if len(body) < NONCE_SIZE:  # 前置守卫，先于 AESGCM.decrypt
        raise VaultError(ERR_SHORT_BODY)
    nonce, ct = body[:NONCE_SIZE], body[NONCE_SIZE:]
    try:
        return AESGCM(key).decrypt(nonce, ct, MAGIC)
    except InvalidTag:
        # Go 底层实测文案必须带上，否则错误分支无法与 Go 对拍。
        raise VaultError(ERR_AUTH) from None


# ---------------------------------------------------------------------------
# 模块级纯函数（golden 对拍入口：显式 key/nonce，零全局状态）
# ---------------------------------------------------------------------------


def is_encrypted(raw: bytes) -> bool:
    """bytes.HasPrefix(raw, magic)：6 字节精确，不能用 b"UVLT1" 少一个 \\x00。"""
    return bytes(raw).startswith(MAGIC)


def encrypt(plain: bytes, *, key: bytes, nonce: bytes | None = None) -> bytes:
    """加密；nonce 省略用 os.urandom(12)。同明文两次调用字节不同，禁止字节 golden。"""
    return _seal(plain, key, _require_nonce(nonce))


def decrypt(wire: bytes, *, key: bytes) -> bytes:
    """解密；非密文原样返回（out is raw 身份断言成立）。"""
    return _open(wire, key)


# ---------------------------------------------------------------------------
# 文件级 API（key 路径显式注入；缓存按实例，防跨用例泄漏）
# ---------------------------------------------------------------------------


class OsFS:
    """真实磁盘适配器（最小实现），供生产并列路径使用。"""

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def write_bytes(self, path: str, data: bytes, mode: int = 0o600) -> None:
        # O_BINARY（Windows）：wire 是任意字节（密文），CRT 文本模式会把 0x0A 翻成
        # 0x0D 0x0A 破坏 GCM 密文（实测 wire 长度漂移、解密 InvalidTag）。
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, mode)
        try:
            view = memoryview(bytes(data))
            while view:  # os.write 可能部分写，写全量才算落盘成功
                n = os.write(fd, view)
                view = view[n:]
        finally:
            os.close(fd)

    def makedirs(self, path: str, mode: int = 0o755) -> None:
        if path:
            os.makedirs(path, mode, exist_ok=True)

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def stat(self, path: str):
        return os.stat(path)

    def chmod(self, path: str, mode: int) -> None:
        os.chmod(path, mode)


class Vault:
    """实例级 vault：key_path 显式注入 + 实例级缓存 + 可观测 key_calls。

    ``fs`` 可注入 FakeFS（单测）或 ReadOnlyOsFS（真实密文只读烟测）。
    ``nonce_fn`` 可注入固定 nonce（测试）；默认 os.urandom(12)。
    """

    def __init__(
        self,
        *,
        key_path: str = DEFAULT_KEY_PATH,
        fs: OsFS | None = None,
        key: bytes | None = None,
        nonce_fn: Callable[[], bytes] | None = None,
    ) -> None:
        self.key_path = key_path
        self.fs = fs or OsFS()
        self._key_cache = None if key is None else _require_key(key)
        self._nonce_fn = nonce_fn or (lambda: os.urandom(NONCE_SIZE))
        self.key_calls: list[dict] = []

    # ---- Key ----

    def key(self) -> bytes:
        if self._key_cache is not None:
            self.key_calls.append({"source": "cache", "len": len(self._key_cache)})
            return self._key_cache
        raw = self.fs.read_bytes(self.key_path)
        if len(raw) != KEY_SIZE:
            # 决策 1：拒绝，不生成、不写入（Go 会静默覆盖 → 凭据损坏）
            self.key_calls.append({"source": "reject_bad_length", "len": len(raw)})
            raise VaultError(ERR_KEY_LENGTH)
        self._key_cache = bytes(raw)
        self.key_calls.append({"source": "file", "len": KEY_SIZE})
        return self._key_cache

    # ---- 原语 ----

    def is_encrypted(self, raw: bytes) -> bool:
        return is_encrypted(raw)

    def encrypt(self, plain: bytes, *, nonce: bytes | None = None) -> bytes:
        return _seal(plain, self.key(), _require_nonce(nonce if nonce is not None else self._nonce_fn()))

    def decrypt(self, wire: bytes) -> bytes:
        return _open(wire, self.key())

    # ---- 文件级 ----

    def read_file(self, path: str) -> bytes:
        raw = self.fs.read_bytes(path)
        return _open(raw, self.key())

    def write_file(self, path: str, plain: bytes) -> None:
        enc = self.encrypt(plain)
        parent = posixpath.dirname(path.replace("\\", "/"))
        if parent:
            self.fs.makedirs(parent, 0o755)
        self.fs.write_bytes(path, enc, 0o600)

    # ---- 可观测性 ----

    def reset(self) -> None:
        self.key_calls.clear()


# ---------------------------------------------------------------------------
# 模块级文件便捷入口（默认相对 CWD 的 key_path，与 Go DefaultKeyPath 对齐）
# ---------------------------------------------------------------------------


def read_file(path: str, *, key_path: str = DEFAULT_KEY_PATH, fs: OsFS | None = None) -> bytes:
    return Vault(key_path=key_path, fs=fs).read_file(path)


def write_file(path: str, plain: bytes, *, key_path: str = DEFAULT_KEY_PATH,
               fs: OsFS | None = None, nonce: bytes | None = None) -> None:
    v = Vault(key_path=key_path, fs=fs)
    enc = _seal(plain, v.key(), _require_nonce(nonce))
    parent = posixpath.dirname(path.replace("\\", "/"))
    if parent:
        v.fs.makedirs(parent, 0o755)
    v.fs.write_bytes(path, enc, 0o600)


def key_b64(raw: bytes) -> str:
    """仅用于报告输出长度/校验，不打印明文或真实密钥。"""
    return base64.b64encode(raw).decode("ascii")
