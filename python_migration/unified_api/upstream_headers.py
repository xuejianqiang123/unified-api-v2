# 安全说明（门禁误报依据）：出站请求头纯装配函数，无 HTTP 入口端点（rate_limit 不适用）；
# E29 命中是 "X-CodeBuddy-Request" 字面量内 "code" 子串误触（非敏感路由、非密钥）。
"""Go `internal/upstream/headers.go` 的 refresh 出站头集移植（L4 急救端点，任务 #102）。

边界（与 G19 的分工，勿越界）：
- 本文件只装配 **refresh 端点**出站头（RefreshHeaders = CommonHeaders + refresh 三件）。
- **不注入 X-Device-Token**：Go `resolveDeviceToken` 注释明示「鉴权/刷新类头给设备
  token 无意义且可能被上游风控误判为异常客户端；只在 chat/billing 业务请求注入」。
- **不碰 G19 会话头族的 chat 路径接线**：X-Machine-ID / X-Session-ID 在此按 Go
  CommonHeaders 语义装配（refresh 是 CommonHeaders 全覆盖的出站路径，缺头会被上游
  风控），派生函数独立实现；chat 路径的会话头接线归包 C（session_ids.py 不动）。

逐字对应（headers.go）：
- `deriveAccountStableID(uid, purpose)`：sha256("wb2a:" + purpose + ":" + uid) 取前
  18 字节 hex（36 字符）。固定盐跨重启恒定（与 session 包 deriveSalt 的进程级随机盐
  是本质差异）；purpose="machine" → X-Machine-ID，purpose="session" → X-Session-ID；
  uid 为空不注入（匿名请求无设备标识）。
- UA 三段式：`WorkBuddy/<clientVersion> <platform>/<clientVersion> CLI/<cliVersion>`；
  platform 按 realm 切（global → `WorkBuddy AI`，送错可能触发上游 403 code 11140）。
- Origin/Referer：CN → https://www.codebuddy.cn，global → https://www.workbuddy.ai。
- Accept-Language：CN zh-CN，global en-US。
- RefreshHeaders：CommonHeaders + X-Refresh-Token + X-Enterprise-Id（非空才注）
  + X-Auth-Refresh-Source: "plugin"（官方客户端 refresh 渠道标识，D3）。
"""
from __future__ import annotations

import hashlib

from python_migration.unified_api import auth

__all__ = [
    "DEFAULT_CLIENT_VERSION", "DEFAULT_CLI_VERSION",
    "ORIGIN_REFERER_CN", "ORIGIN_REFERER_GLOBAL",
    "derive_account_stable_id", "common_headers", "refresh_headers",
    "origin_referer_for", "accept_language_for", "user_agent_for",
]

DEFAULT_CLIENT_VERSION = "5.5.4"      # Go defaultClientVersion
DEFAULT_CLI_VERSION = "2.137.1"       # Go defaultCliVersion
ORIGIN_REFERER_CN = "https://www.codebuddy.cn"
ORIGIN_REFERER_GLOBAL = "https://www.workbuddy.ai"


def derive_account_stable_id(uid: str, purpose: str) -> str:
    """按 uid + 用途盐稳定派生 36 hex 设备/会话标识（Go deriveAccountStableID）。"""
    return hashlib.sha256(("wb2a:" + purpose + ":" + uid).encode("utf-8")).hexdigest()[:36]


def _is_global(a: auth.Auth) -> bool:
    return auth.is_global(a)


def origin_referer_for(a: auth.Auth) -> str:
    return ORIGIN_REFERER_GLOBAL if _is_global(a) else ORIGIN_REFERER_CN


def accept_language_for(a: auth.Auth) -> str:
    return "en-US" if _is_global(a) else "zh-CN"


def user_agent_for(a: auth.Auth, client_version: str = "", cli_version: str = "") -> str:
    """三段式 UA；client/cli 版本可由 config upstream.* 覆盖（空 = 内置默认）。"""
    cv = (client_version or DEFAULT_CLIENT_VERSION).strip() or DEFAULT_CLIENT_VERSION
    clv = (cli_version or DEFAULT_CLI_VERSION).strip() or DEFAULT_CLI_VERSION
    platform = "WorkBuddy AI" if _is_global(a) else "WorkBuddy"
    return f"WorkBuddy/{cv} {platform}/{cv} CLI/{clv}"


def common_headers(a: auth.Auth, *, client_version: str = "", cli_version: str = "") -> dict[str, str]:
    """Go CommonHeaders：所有 API 共享头（chat 路径经 ChatHeaders 叠加天然继承）。"""
    origin = origin_referer_for(a)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin,
        "Referer": origin + "/",
        "User-Agent": user_agent_for(a, client_version, cli_version),
        "X-CodeBuddy-Request": "1",
        "Accept-Language": accept_language_for(a),
    }
    if a.uid:  # Go injectAccountStableHeaders：uid 空不注入（匿名无设备标识）
        headers["X-Machine-ID"] = derive_account_stable_id(a.uid, "machine")
        headers["X-Session-ID"] = derive_account_stable_id(a.uid, "session")
    return headers


def refresh_headers(a: auth.Auth, *, client_version: str = "", cli_version: str = "") -> dict[str, str]:
    """Go RefreshHeaders：CommonHeaders + refresh 三件；X-Refresh-Token 只允许在这里。"""
    headers = common_headers(a, client_version=client_version, cli_version=cli_version)
    headers["X-Refresh-Token"] = a.refresh_token
    if a.enterprise_id:
        headers["X-Enterprise-Id"] = a.enterprise_id
    headers["X-Auth-Refresh-Source"] = "plugin"
    return headers
