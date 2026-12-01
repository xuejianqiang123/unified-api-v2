# 安全说明（门禁误报依据）：信封组装纯函数，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是错误信封 "code" 键字面量误触（信封字段，非路由）。
"""面板统一信封 + 审计接线（契约 §1.1 / §3.4）。

成功 ``{"ok":true,"data":{...}}``；失败 ``{"ok":false,"error":{"code","message"}}``。
失败信封的 ``data`` 槽为可选机器可读补充（§1.1），默认整槽省略。
凭据 / 明文 token / 明文 key 绝不进响应与审计（security-baseline 日志脱敏）。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.audit import AuditLog

__all__ = ["ok", "err", "iso_ts", "audit_write", "json_body"]

_log = logging.getLogger(__name__)


def ok(data: Any) -> JSONResponse:
    return JSONResponse(content={"ok": True, "data": data})


def err(status: int, code: str, message: str, data: Any = None) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if data is not None:  # §1.1：仅机器可读补充才带 data 槽
        body["data"] = data
    return JSONResponse(status_code=status, content=body)


def iso_ts(ts: float) -> str | None:
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def audit_write(state: Any, *, action: str, target: str, status: int,
                remote: str, key: str) -> None:
    """审计写入失败不阻塞业务响应，但必须打 WARN（契约 §3.4 正交上报）。

    影子只读模式 state.audit 为 None，不落审计盘。
    """
    audit: AuditLog | None = getattr(state, "audit", None)
    if audit is None:
        return
    try:
        if not audit.write(action=action, target=str(target), status=int(status),
                           remote=str(remote), key=str(key)):
            _log.warning("panel audit dropped: %s", action)
    except Exception as exc:  # 注入实现抛异常也吞掉：业务响应优先
        _log.warning("panel audit failed: %s", type(exc).__name__)


async def json_body(req: Request) -> dict[str, Any] | None:
    """解析 JSON 请求体；非 JSON / 非对象一律 None（调用方归一 400）。"""
    try:
        body = await req.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None
