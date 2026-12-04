"""CodeArts Web 登录（授权码 + PKCE + DPoP，纯 Python）。

功能对照 _backup/legacy-go-20261129/internal/codearts/oauth.go 与
internal/server/codearts_oauth.go（只读、不照抄实现）：
  GET /api/panel/codearts/login → {url}（华为统一登录页，service 内嵌 CodeArts authorize）
  → 用户登录 → 浏览器回调 http://127.0.0.1:<port>/oauth/callback?code=...
  → 用 code + code_verifier + DPoP 向 STS 换凭据 → 写回 vault（RefreshManager._write 同款）。

华为回调只带 code 不带 state，故照 Go 用「最近一次 pending + 5 分钟过期 + 用后失效」
单用户模型（不伪造 state 绑定）。port 必须=网关监听端口，回调路由免鉴权（浏览器无 Authorization）。
红线：不碰签到写；凭据明文不落日志/响应；写回走 vault 原子 0600；不重导 Cookie、不逆向签名。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode

from python_migration.unified_api.codearts_refresh import (
    CODEARTS_STS_ENDPOINT, _OAUTH_CLIENT_ID, sign_dpop)

__all__ = [
    "LoginExpired", "ExchangeError", "new_pkce", "generate_dpop_jwk",
    "authorize_url", "redirect_uri", "PendingLogin", "exchange_code",
    "build_oauth_handlers", "callback_html",
]

_UTC = timezone.utc
_AUTHORIZE_ENDPOINT = "https://codearts.huaweicloud.com/portal/authorize"
_LOGIN_ENTRY = "https://auth.huaweicloud.com/authui/login.html"
_CODE_CHALLENGE_METHOD = "SHA-256"  # 保真项：不是 OAuth 常见的 S256
_PENDING_TTL = 300  # 5 分钟（Go codearts_oauth.go:86）


class LoginExpired(Exception):
    """没有发起过授权 / 超过 5 分钟 / 已被用掉。"""


class ExchangeError(Exception):
    """换码请求失败或 STS 返回错误。"""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def new_pkce() -> tuple[str, str]:
    """Go NewPkcePair:37-48：verifier=48 字节 base64url，challenge=SHA-256 base64url。"""
    verifier = _b64url(os.urandom(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def generate_dpop_jwk() -> dict[str, str]:
    """Go GenerateDpopKey:144-156：P-256，x/y/d 各 base64url（32 字节定长）。"""
    from cryptography.hazmat.primitives.asymmetric import ec
    priv = ec.generate_private_key(ec.SECP256R1())
    num = priv.private_numbers()
    pub = priv.public_key().public_numbers()
    # 新版 cryptography 私钥标量在 private_value（旧版是 .d），兼容两者。
    d = getattr(num, "private_value", None) or getattr(num, "d")
    return {"kty": "EC", "crv": "P-256",
            "x": _b64url(pub.x.to_bytes(32, "big")),
            "y": _b64url(pub.y.to_bytes(32, "big")),
            "d": _b64url(d.to_bytes(32, "big"))}


def redirect_uri(port: int) -> str:
    return f"http://127.0.0.1:{port}/oauth/callback"


def _authorize_service_url(challenge: str, port: int) -> str:
    q = urlencode({"client_id": _OAUTH_CLIENT_ID, "uri_scheme": "codearts",
                   "port": str(port), "code_challenge": challenge,
                   "code_challenge_method": _CODE_CHALLENGE_METHOD,
                   "theme": "2", "locale": "zh-cn"})
    return f"{_AUTHORIZE_ENDPOINT}?{q}"


def authorize_url(challenge: str, port: int) -> str:
    """Go AuthorizeURL:60-76：登录入口 = login.html?service=<authorize>&...#/login。"""
    return _LOGIN_ENTRY + "?service=" + quote(_authorize_service_url(challenge, port), safe="") + "#/login"


@dataclass
class PendingLogin:
    """一次进行中的授权（Go pendingLogin:26-34）；进程内单例用模块级 _PENDING。"""
    verifier: str = ""
    jwk: dict[str, str] | None = None
    port: int = 0
    created_at: float = 0.0
    mutex: threading.Lock = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.mutex is None:
            self.mutex = threading.Lock()

    def start(self, verifier: str, jwk: dict[str, str], port: int,
              *, now_fn: Callable[[], float] | None = None) -> None:
        now = (now_fn or time.time)()
        with self.mutex:
            self.verifier, self.jwk, self.port, self.created_at = verifier, jwk, port, now

    def take(self, *, now_fn: Callable[[], float] | None = None) -> tuple[str, dict[str, str], int]:
        """取出并作废旧 pending（用后失效）；过期/未发起抛 LoginExpired。"""
        now = (now_fn or time.time)()
        with self.mutex:
            if (not self.verifier or self.jwk is None
                    or now - self.created_at > _PENDING_TTL):
                raise LoginExpired("这次授权超过 5 分钟或没有发起过，请回到面板重新点「Web 登录」")
            verifier, jwk, port = self.verifier, self.jwk, self.port
            self.verifier, self.jwk = "", None
        return verifier, jwk, port


_PENDING = PendingLogin()


def get_pending() -> PendingLogin:
    return _PENDING


def exchange_code(code: str, verifier: str, port: int, jwk: dict[str, str],
                  *, transport: Any, cred_path: str | Path,
                  key_path: str = "data/.vaultkey") -> dict[str, Any]:
    """Go ExchangeCode:84-141：code + PKCE + DPoP → STS 凭据 → 写回 vault。"""
    if not code:
        raise ExchangeError("回调里没有 code")
    dpop = sign_dpop(jwk, "POST", CODEARTS_STS_ENDPOINT)
    form = urlencode({"client_id": _OAUTH_CLIENT_ID, "grant_type": "authorization_code",
                      "code": code, "code_verifier": verifier,
                      "redirect_uri": redirect_uri(port)})
    from python_migration.unified_api.relay import Request
    try:
        resp = transport.send(Request(url=CODEARTS_STS_ENDPOINT, method="POST",
                                      headers={"Content-Type": "application/x-www-form-urlencoded",
                                               "DPoP": dpop}, body=form.encode()))
    except Exception as exc:
        raise ExchangeError(f"换码请求失败: {type(exc).__name__}") from exc
    raw = getattr(resp, "body", resp)
    try:
        obj = json.loads(raw) if isinstance(raw, (bytes, str)) else raw
    except Exception as exc:
        raise ExchangeError("换码响应不是 JSON") from exc
    if not isinstance(obj, dict):
        raise ExchangeError("换码响应不是 JSON")
    creds = obj.get("credentials") or {}
    sts = creds.get("security_token") if isinstance(creds, dict) else None
    if not sts:
        msg = str(obj.get("error_msg") or obj.get("error") or f"HTTP {getattr(resp, 'status', '?')}")
        raise ExchangeError(f"换码失败: {msg}")
    cred: dict[str, Any] = {
        "access_key_id": creds.get("access_key_id", ""),
        "secret_access_key": creds.get("secret_access_key", ""),
        "security_token": sts,
        "refresh_token": obj.get("refresh_token", ""),
        "code_verifier": verifier,
        "dpop_private_key_jwk": jwk,
        "name": str(creds.get("user_name") or obj.get("name") or "codearts"),
    }
    if creds.get("expiration"):
        cred["expires_at"] = creds["expiration"]
    # 写回走 RefreshManager._write 同款（vault 原子 0600，同名覆盖，保留其他账号）
    from python_migration.unified_api.codearts_refresh import RefreshManager
    RefreshManager(cred_path=cred_path, key_path=key_path)._write(cred)
    return cred


def callback_html(title: str, msg: str, *, status: int = 200) -> str:
    """极简结果页（Go writeOpenAIHTML:116-122 同款转义，回调是浏览器页面非 JSON）。"""
    from html import escape
    return ("<!doctype html><meta charset=\"utf-8\"><title>" + escape(title) +
            "</title><div style=\"font:15px/1.7 system-ui;max-width:560px;margin:80px auto;padding:0 20px\">"
            "<h2 style=\"font-size:20px;margin:0 0 12px\">" + escape(title) +
            "</h2><p style=\"color:#555\">" + escape(msg) + "</p></div>")


def build_oauth_handlers(*, port: int, transport: Any, cred_path: str | Path,
                         key_path: str = "data/.vaultkey",
                         pending: PendingLogin | None = None) -> tuple[Callable[[], dict[str, Any]],
                                                                        Callable[[str], tuple[int, str]]]:
    """产出 (start, callback)：start→{url,redirect_uri,expires_in}；callback(code)→(status,html)。

    端口必须=网关监听端口（回调地址 http://127.0.0.1:<port>/oauth/callback 要能命中本 app）。
    """
    state = pending or _PENDING

    def start() -> dict[str, Any]:
        if not port:
            raise LoginExpired("未配置 codearts 登录回调端口")
        verifier, challenge = new_pkce()
        jwk = generate_dpop_jwk()
        state.start(verifier, jwk, port)
        return {"url": authorize_url(challenge, port),
                "redirect_uri": redirect_uri(port), "expires_in": _PENDING_TTL}

    def callback(code: str) -> tuple[int, str]:
        if not code:
            return 400, callback_html("登录失败", "回调里没有 code")
        try:
            verifier, jwk, cb_port = state.take()
        except LoginExpired as exc:
            return 400, callback_html("登录已过期", str(exc) + "请回到面板重新点「Web 登录」。")
        try:
            cred = exchange_code(code, verifier, cb_port, jwk,
                                 transport=transport, cred_path=cred_path, key_path=key_path)
        except ExchangeError as exc:
            return 502, callback_html("登录失败", str(exc))
        name = str(cred.get("name") or "codearts")
        expires = str(cred.get("expires_at") or "未知")
        return 200, callback_html("登录成功",
                                  f"账号 {name} 已导入，STS 到期 {expires}。可以关闭这个页面，回到面板。")

    return start, callback
