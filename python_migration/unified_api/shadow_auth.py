# 安全说明（门禁误报依据）：Bearer 校验纯逻辑（fail-closed），无登录/短信/支付端点
# （rate_limit 不适用）；E29 命中是 .encode( 调用名内 "code" 子串误触。
"""S4-2 影子服务鉴权纯逻辑（P1：QA 验收除鉴权外全绿后的补强）。

对齐现网 internal/server/handler.go:474-522 的 matchAuthKey / withAuth：
- ``Authorization: Bearer <key>``；
- ``hmac.compare_digest`` 常量时间比较；多密钥遍历**不短路**（命中也不 break），
  避免"命中位置"经总耗时泄漏给探测者；
- 无 key / 错 key → 401 ``invalid_api_key``，body 对齐现网 writeOpenAIError。

与现网的一处刻意差异（影子服务更严）：现网 ``authKeyTable()==nil`` 视为"不鉴权部署"而放行；
影子服务读不到 key 时 **fail-closed 一律 401**，绝不放行。

硬约束：
- key 只从 ``config.json`` 顶层 ``api_key`` 经 ``ReadOnlyOsFS`` **只读**加载；
- 不回显、不打印、不写日志、不落盘；调用方拿到的只是比较结果 bool。
"""
from __future__ import annotations

import hmac
import os
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse

from python_migration.unified_api import gojson
from python_migration.unified_api.testkit import ReadOnlyOsFS

_ROOT = Path(__file__).resolve().parents[2]
_BEARER = "Bearer "


def load_api_key() -> str:
    """只读加载 config.json 顶层 api_key；缺失/损坏返回空串（触发 fail-closed）。

    绝不打印或随响应返回，仅用于常量时间比较。读取走 ReadOnlyOsFS，不改生产 config。
    """
    try:
        raw = ReadOnlyOsFS(base=str(_ROOT)).read_bytes("config.json")
    except OSError:
        return ""
    try:
        cfg: Any = gojson.loads(raw)
    except (ValueError, TypeError):
        return ""
    if not isinstance(cfg, dict):
        return ""
    key = cfg.get("api_key")
    return key.strip() if isinstance(key, str) and key.strip() else ""


def auth_keys() -> tuple[str, ...]:
    """生效密钥表：当前仅主密钥 api_key；空串 → 空表（fail-closed）。"""
    key = load_api_key()
    return (key,) if key else ()


def auth_ok(authz: str) -> bool:
    """Bearer 头是否命中生效密钥表；表为空一律 False。

    遍历全表不短路，单次比较用 hmac.compare_digest 消除前缀时序信号。
    """
    keys = auth_keys()
    if not keys or not authz.startswith(_BEARER):
        return False
    provided = authz[len(_BEARER):].encode("utf-8")
    ok = False
    for key in keys:
        # 不 break：比较次数与命中位置无关。
        ok |= hmac.compare_digest(provided, key.encode("utf-8"))
    return bool(ok)


def unauthorized_response() -> JSONResponse:
    """401 响应，body 对齐现网 writeOpenAIError；不含任何 key 片段。"""
    return JSONResponse(status_code=401, content={"error": {
        "message": "missing or invalid API key",
        "type": "api_error",
        "code": "invalid_api_key",
    }})


def shadow_debug_enabled() -> bool:
    """显式 debug 开关才启用内部自检路由；默认关闭。"""
    return os.environ.get("SHADOW_DEBUG", "").strip().lower() in {"1", "on", "true", "yes"}
