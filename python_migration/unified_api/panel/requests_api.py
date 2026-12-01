"""GET /api/panel/requests（契约表四 §4.2，v1.4 提期转正）：请求流水查询 + summary 块。

挂载（prod_gateway.build_prod_app 末尾，与 relay 组同款）：
``app.include_router(build_requests_router(panel_state))``。鉴权在 withAuth 分支 3–5
（/api/panel/* 只认 cookie wb2api_panel），路由层不重复校验（同 relay_api 口径）。

响应（v1.4 :349）：``{"ok":true,"data":{"items","total","page","limit","hasMore",
"summary":{"window","models"}}}``——additive 不破既有签发形状；只读，零写路径、零审计。
参数校验失败统一 400 invalid_request（§1.2）；limit 上限 200 是契约原文，不是本层发明。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request, Response

from python_migration.unified_api import failclass
from python_migration.unified_api.panel import requests_reader
from python_migration.unified_api.panel.envelope import err, ok
from python_migration.unified_api.panel.gate import PanelState
from python_migration.unified_api.panel.requests_reader import Filters

__all__ = ["build_requests_router", "PROVIDERS", "FAIL_CLASSES"]

# §4.1 provider 枚举（现档仅出现 relay、trae，schema 覆盖其余）
PROVIDERS = ("trae", "relay", "doubao", "loomy", "codearts", "workbuddy")
# §4.2 failclass 值域：failclass.py 十类 + 历史行缺键归 unclassified（不许自造分类）
FAIL_CLASSES = (failclass.OK, failclass.TRANSIENT, failclass.AUTH, failclass.QUOTA,
                failclass.RATE_LIMIT, failclass.MODEL_UNAVAILABLE,
                failclass.UNSUPPORTED_INPUT, failclass.BAD_REQUEST,
                failclass.REFUSED, failclass.EMPTY, "unclassified")


class Invalid(ValueError):
    """参数校验失败（API 层归一为 400 invalid_request）。"""


def _int_param(raw: str | None, name: str, *, lo: int, hi: int, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise Invalid(f"{name} 须为整数")
    if v < lo or v > hi:
        raise Invalid(f"{name} 须在 {lo}–{hi} 之间")
    return v


def _bool_param(raw: str | None, name: str) -> bool | None:
    if raw is None or raw == "":
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise Invalid(f"{name} 只接受 true / false")


def _dt_param(raw: str | None, name: str) -> datetime | None:
    if raw is None or raw == "":
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise Invalid(f"{name} 须为 ISO8601 时间")
    return dt if dt.tzinfo is not None else dt.astimezone()


def _str_param(raw: str | None) -> str | None:
    return None if raw is None or raw == "" else raw


def _parse_query(qp: "dict[str, str]") -> tuple[Filters, int, int, str]:
    page = _int_param(qp.get("page"), "page", lo=1, hi=10 ** 9, default=1)
    limit = _int_param(qp.get("limit"), "limit", lo=1, hi=200, default=50)
    provider = _str_param(qp.get("provider"))
    if provider is not None and provider not in PROVIDERS:
        raise Invalid(f"provider 只接受 {'/'.join(PROVIDERS)}")
    status_raw = qp.get("status")
    status = None
    if status_raw not in (None, ""):
        try:
            status = int(status_raw)
        except ValueError:
            raise Invalid("status 须为整数")
    fail_raw = _str_param(qp.get("failclass"))
    if fail_raw is not None and fail_raw not in FAIL_CLASSES:
        raise Invalid(f"failclass 只接受 {'/'.join(FAIL_CLASSES)}")
    sort = qp.get("sort") or "desc"
    if sort not in ("desc", "asc"):
        raise Invalid("sort 只接受 desc / asc")
    f = Filters(
        provider=provider, alias=_str_param(qp.get("alias")),
        account=_str_param(qp.get("account")), model=_str_param(qp.get("model")),
        status=status, stream=_bool_param(qp.get("stream"), "stream"),
        superseded=_bool_param(qp.get("superseded"), "superseded"),
        failclass=fail_raw, since=_dt_param(qp.get("since"), "since"),
        until=_dt_param(qp.get("until"), "until"), q=_str_param(qp.get("q")),
    )
    return f, page, limit, sort


# 安全说明（门禁误报依据）：鉴权 authenticate 归属挂载层 withAuth 分支 5 统一覆盖
# （/api/panel/* 只认 cookie wb2api_panel 会话），本层路由不重复校验；
# 本组只读、无写端点、无审计面；查询参数全部经 _parse_query 白名单校验后才进
# 读层（子串匹配为 Python `in`，无 SQL/命令拼接面）。
def build_requests_router(state: PanelState) -> APIRouter:
    router = APIRouter()

    @router.get("/api/panel/requests")
    async def list_requests(req: Request) -> Response:
        try:
            f, page, limit, sort = _parse_query(dict(req.query_params))
        except Invalid as exc:
            return err(400, "invalid_request", str(exc))
        path: Path = Path(state.base) / "data" / "activity.jsonl"
        return ok(requests_reader.query(path, f, page=page, limit=limit, sort=sort))

    return router
