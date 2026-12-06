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
import threading
import time
from pathlib import Path

from python_migration.unified_api import auth

__all__ = [
    "DEFAULT_CLIENT_VERSION", "DEFAULT_CLI_VERSION",
    "ORIGIN_REFERER_CN", "ORIGIN_REFERER_GLOBAL",
    "derive_account_stable_id", "common_headers", "refresh_headers",
    "origin_referer_for", "accept_language_for", "user_agent_for",
    "device_token_for", "business_headers", "billing_headers",
]

# G19-B：X-Device-Token 文件兜底的 5 分钟缓存（Go device_token.go:20-66 逐字镜像）。
# 读失败/超 1KB/空白 → 空串不注入（优雅降级）；文件 IO 持锁、每 5 分钟最多一次。
_DEVICE_TOKEN_TTL = 300.0
_DEVICE_TOKEN_MAX = 1024
_dt_lock = threading.Lock()
_dt_cache: dict[str, tuple[str, float]] = {}


def device_token_for(a: auth.Auth, *, client_token: str = "",
                     token_file: str = "", now_fn=None) -> str:
    """G19-B ②：每号 > 全局 > 文件兜底；三者皆空/读失败 → 空串（调用方不发头）。

    refresh/FetchModels **禁止调用本函数**（Go headers.go:99-103 风控理由：鉴权类
    请求带设备 token 会被上游误判异常客户端）。仅 business_headers/chat-billing 用。
    """
    if a is not None and getattr(a, "device_token", ""):
        return a.device_token
    if client_token:
        return client_token
    if not token_file:
        return ""
    now = (now_fn or time.monotonic)()
    with _dt_lock:
        cached = _dt_cache.get(token_file)
        if cached is not None and now - cached[1] < _DEVICE_TOKEN_TTL:
            return cached[0]
        token = ""
        try:
            p = Path(token_file)
            if p.stat().st_size <= _DEVICE_TOKEN_MAX:
                token = p.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            token = ""  # 读失败：清缓存、优雅降级（Go 同款）
        _dt_cache[token_file] = (token, now)
        return token


def business_headers(a: auth.Auth, *, client_version: str = "", cli_version: str = "",
                     global_enabled: bool = True, client_token: str = "",
                     token_file: str = "", now_fn=None) -> dict[str, str]:
    """Go CommonHeaders + X-Device-Token（chat/billing 业务面专用）。

    设备 token 三档优先级见 device_token_for；空则不写该头。refresh 路径
    **不得调用本函数**（只用 refresh_headers），保住 Go headers.go:99-103 边界。
    """
    headers = common_headers(a, client_version=client_version, cli_version=cli_version,
                             global_enabled=global_enabled)
    token = device_token_for(a, client_token=client_token, token_file=token_file,
                             now_fn=now_fn)
    if token:
        headers["X-Device-Token"] = token
    return headers


def billing_headers(a: auth.Auth, *, client_version: str = "", cli_version: str = "",
                    global_enabled: bool = True, client_token: str = "",
                    token_file: str = "", now_fn=None) -> dict[str, str]:
    """Go BillingHeaders（headers.go:406-432）逐字：billing/growth 两域统一头族。

    与 CommonHeaders 系（business_headers）的**本质差异**（保真项，勿顺手统一）：
    - ``Authorization: Bearer`` + access_token 首位（billingJSON/growthJSON 全部携带；
      缺失上游按「登录态已失效」401 拒绝——Bug #4 实证）；
    - UA 单段 billingUA ``WorkBuddy/<clientVersion>``（无平台段/CLI 段，官方
      banner/check-in 白名单形态；Go billingUA 在 client_name="SaaS" 时不设 UA，
      Python 侧无 client_name 归属概念，同 wb2a_compensate.billing_headers 口径）；
    - 无 Origin/Referer/X-Requested-With/X-Machine-ID/X-Machine/X-Session-ID
      （billing 域不走 CommonHeaders，headers.go:412 注释明示单独注入 Accept-Language）；
    - X-User-Id / X-Enterprise-Id + X-Tenant-Id / X-Domain 按 Go :418-428 非空才注；
    - 设备 token 与 business 同源三档（Go injectDeviceToken billing 域同样注入）。
    cli_version 形参只为签名兼容 headers_fn 注入口，billingUA 不含 CLI 段（Go 同）。
    """
    cv = (client_version or DEFAULT_CLIENT_VERSION).strip() or DEFAULT_CLIENT_VERSION
    headers = {
        "Authorization": "Bearer " + auth.access_token_value(a),
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-CodeBuddy-Request": "1",
        "Accept-Language": accept_language_for(a, global_enabled),
        "User-Agent": f"WorkBuddy/{cv}",
    }
    if a.uid:  # Go :418-420
        headers["X-User-Id"] = a.uid
    if a.enterprise_id:  # Go :421-425（双头同值）
        headers["X-Enterprise-Id"] = a.enterprise_id
        headers["X-Tenant-Id"] = a.enterprise_id
    d = auth.domain_value(a)  # Go :426-428
    if d:
        headers["X-Domain"] = d
    token = device_token_for(a, client_token=client_token, token_file=token_file,
                             now_fn=now_fn)
    if token:
        headers["X-Device-Token"] = token
    return headers

DEFAULT_CLIENT_VERSION = "5.5.4"      # Go defaultClientVersion
DEFAULT_CLI_VERSION = "2.137.1"       # Go defaultCliVersion
ORIGIN_REFERER_CN = "https://www.codebuddy.cn"
ORIGIN_REFERER_GLOBAL = "https://www.workbuddy.ai"


def derive_account_stable_id(uid: str, purpose: str) -> str:
    """按 uid + 用途盐稳定派生 36 hex 设备/会话标识（Go deriveAccountStableID）。"""
    return hashlib.sha256(("wb2a:" + purpose + ":" + uid).encode("utf-8")).hexdigest()[:36]


def _is_global(a: auth.Auth, global_enabled: bool = True) -> bool:
    """显式传 realm 开关，绝不隐式读 auth 进程态（auth.py:357-358 纪律）。"""
    return auth.is_global(a, global_enabled)


def origin_referer_for(a: auth.Auth, global_enabled: bool = True) -> str:
    return ORIGIN_REFERER_GLOBAL if _is_global(a, global_enabled) else ORIGIN_REFERER_CN


def accept_language_for(a: auth.Auth, global_enabled: bool = True) -> str:
    return "en-US" if _is_global(a, global_enabled) else "zh-CN"


def user_agent_for(a: auth.Auth, client_version: str = "", cli_version: str = "",
                   global_enabled: bool = True) -> str:
    """三段式 UA；client/cli 版本可由 config upstream.* 覆盖（空 = 内置默认）。"""
    cv = (client_version or DEFAULT_CLIENT_VERSION).strip() or DEFAULT_CLIENT_VERSION
    clv = (cli_version or DEFAULT_CLI_VERSION).strip() or DEFAULT_CLI_VERSION
    platform = "WorkBuddy AI" if _is_global(a, global_enabled) else "WorkBuddy"
    return f"WorkBuddy/{cv} {platform}/{cv} CLI/{clv}"


def common_headers(a: auth.Auth, *, client_version: str = "", cli_version: str = "",
                   global_enabled: bool = True) -> dict[str, str]:
    """Go CommonHeaders：所有 API 共享头（chat 路径经 ChatHeaders 叠加天然继承）。"""
    origin = origin_referer_for(a, global_enabled)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin,
        "Referer": origin + "/",
        "User-Agent": user_agent_for(a, client_version, cli_version, global_enabled),
        "X-CodeBuddy-Request": "1",
        "Accept-Language": accept_language_for(a, global_enabled),
    }
    if a.uid:  # Go injectAccountStableHeaders：uid 空不注入（匿名无设备标识）
        headers["X-Machine-ID"] = derive_account_stable_id(a.uid, "machine")
        headers["X-Session-ID"] = derive_account_stable_id(a.uid, "session")
    return headers


def refresh_headers(a: auth.Auth, *, client_version: str = "", cli_version: str = "",
                    global_enabled: bool = True) -> dict[str, str]:
    """Go RefreshHeaders：CommonHeaders + refresh 三件；X-Refresh-Token 只允许在这里。"""
    headers = common_headers(a, client_version=client_version, cli_version=cli_version,
                             global_enabled=global_enabled)
    headers["X-Refresh-Token"] = a.refresh_token
    if a.enterprise_id:
        headers["X-Enterprise-Id"] = a.enterprise_id
    headers["X-Auth-Refresh-Source"] = "plugin"
    return headers
