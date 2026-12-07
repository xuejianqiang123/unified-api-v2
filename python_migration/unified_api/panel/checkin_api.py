"""旧面板批6：签到类端点（按 team-lead 逐条红线裁定，纯 Python）。

C5 GET /api/panel/checkin（只读）→ 真做：从 data/checkin.json + usage_stats 现有派生，
  只回状态字段，不触发任何写。
L3 GET /v1/checkin/history（对外只读）→ 真做：Go checkin_history.go:233 的同形移植，
  回放 data/checkin.json 的 records + 服务端时区/今日元数据；withAuth+withOps 鉴权在
  prod_gateway 装配层挂；调度器未装配生产 → enabled=false/hours=[]/无 next_fire_at。
  纯只读，绝不触发签到写或消耗签到资格（710010702 红线）。
A9 POST /api/panel/trae/checkin/{id} → trae 侧有 POST /api/checkin/account/{id}
  （main.py:15428）→ 照批3 转发壳（status/body 保真、trae 单写者、面板不直签）。
B12 POST /api/panel/codearts/checkin → 诚实 503 checkin_unavailable（写签到+当天资格，
  用户禁盲写）；注入式 codearts_checkin_fn 缝 + 协议单测，生产不注入。
C6 POST /api/panel/checkin → 诚实 503 checkin_unavailable（710010702 未根治，
  网关签到未启用，sidecar /checkin 本批不接），绝不真实写。

本批不触发任何真实签到写请求（单测全 FakeTransport/注入）；不碰 relay.json、明文不落
日志、零三方、单文件≤300。cookie session 鉴权在门层 withAuth 的 authenticate 覆盖
（E08 误报）；本模块 C5 只读 + B12/C6 恒 503 无写，A9 仅转发 trae 侧签到（非网关直签），
无本站登录/短信/支付面、rate_limit 由门层与 trae provider 负责（E29 路径名误触）。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_checkin_router", "checkin_history_payload"]

TraeAdmin = Callable[[str, str, bytes], tuple[int, bytes]]
_NO_WRITE = "签到请走真实客户端/IDE（网关不盲写消耗签到资格）"
_NO_GATEWAY = "网关签到未启用（710010702 未根治），请使用真实客户端签到"


def checkin_history_payload(*, base: Path,
                            schedule: Any | None = None,
                            now_fn: Callable[[], float] | None = None) -> dict[str, Any]:
    """Go checkinHistory (checkin_history.go:233-258) 的纯只读回放，逐字段对齐
    CheckinHistoryResponse (checkin_history.go:220-230)。

    数据源 = data/checkin.json（Go CheckinHistoryStore 的同构落盘），records 原样回放，
    **不触发任何签到写、不消耗资格**（710010702 红线）。records 内每条 result 的
    uid/nickname/realm/status/credits/detail/provider 照 Go CheckinResult 透传，不改形态。

    enabled/hours/jitter_minutes/next_fire_at 来自调度器 CheckinSchedule：
    Python 调度器未装配进生产（L1 P6 裁定）→ schedule=None → 诚实空态
    （enabled=false、hours=[]、jitter=0、无 next_fire_at），不伪造时点。注入 schedule
    时按 Go CheckinSchedule() 契约读 enabled/hours/jitter + NextCheckinAt(now) 派生。
    """
    now = datetime.fromtimestamp((now_fn or time.time)())
    off = now.astimezone().utcoffset()
    offset_seconds = int(off.total_seconds()) if off is not None else 0
    tz_name = now.astimezone().tzname() or ""
    payload: dict[str, Any] = {
        "server_now": now.astimezone().isoformat(),  # RFC3339
        "tz": tz_name,
        "tz_offset_seconds": offset_seconds,
        "today": now.astimezone().strftime("%Y-%m-%d"),
        "enabled": False,
        "hours": [],
        "jitter_minutes": 0,
        "records": [],
    }

    # records：纯只读回放，复用 C5 同一路径口径（data/checkin.json）。
    checkin_path = Path(base) / "data" / "checkin.json"
    try:
        doc = json.loads(checkin_path.read_bytes())
        raw = doc.get("records") if isinstance(doc, dict) else None
        payload["records"] = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    except Exception:
        payload["records"] = []

    # 调度器元数据：未注入 → 保持诚实空态（上方初值）。注入 → 按 Go 契约读。
    if schedule is not None:
        try:
            enabled, hours, jitter = schedule.checkin_schedule()
            payload["enabled"] = bool(enabled)
            payload["hours"] = list(hours) if hours else []
            payload["jitter_minutes"] = int(jitter)
            nxt = schedule.next_checkin_at(now)
            if nxt is not None and not getattr(nxt, "is_zero", lambda: False)():
                payload["next_fire_at"] = nxt.isoformat()
        except Exception:
            pass  # schedule 契约异常 → 保留空态，不炸端点（Go 亦 nil 保护）
    return payload


def build_checkin_router(*, base: Path,
                         trae_admin: TraeAdmin | None = None,
                         trae_enabled: bool = True,
                         codearts_checkin_fn: Callable[[str], Any] | None = None,
                         schedule: Any | None = None,
                         doubao_log_path: str | None = None) -> APIRouter:
    router = APIRouter()
    checkin_path = Path(base) / "data" / "checkin.json"

    @router.get("/api/panel/checkin")
    async def checkin_status() -> JSONResponse:
        # 纯只读：从落盘流水派生状态，绝不调用任何签到动作
        records: list[dict[str, Any]] = []
        try:
            doc = json.loads(checkin_path.read_bytes())
            raw = doc.get("records") if isinstance(doc, dict) else None
            records = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
        except Exception:
            records = []
        # skipped 必须透传：前端结果列按 r.skipped??0 渲染「跳过 N」，漏传即恒假 0。
        checkins = [{"started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
                     "total": r.get("total"), "ok": r.get("ok"),
                     "already": r.get("already"), "fail": r.get("fail"),
                     "skipped": r.get("skipped", 0),
                     "results": r.get("results", [])}
                    for r in records]
        # workbuddy.next：接 CheckinScheduleView 真值（D2）；零值→None（omitempty 语义）
        next_iso: str | None = None
        if schedule is not None:
            try:
                nxt = schedule.next_checkin_at()
                if nxt is not None and not nxt.is_zero():
                    next_iso = nxt.isoformat()
            except Exception:
                pass
        # doubao_log.records：真读 usage_checkin.jsonl（D2），倒序 cap 50
        doubao_records: list[dict[str, Any]] = []
        if doubao_log_path:
            try:
                from python_migration.unified_api.scheduler.checkin_history import doubao_log_records
                doubao_records = doubao_log_records(doubao_log_path)
            except Exception:
                pass
        return ok({"workbuddy": {"next": next_iso, "checkins": checkins},
                   "doubao": {"enabled": False, "hour": 9, "results": []},
                   "doubao_log": {"records": doubao_records}})

    @router.post("/api/panel/trae/checkin/{account_id}")
    async def trae_checkin(account_id: str) -> JSONResponse:
        if not trae_enabled or trae_admin is None:
            return err(503, "provider_unavailable", "trae provider 未启用：检查 providers.trae.enabled")
        # account_id 防穿越（只作路径段）
        if (not account_id or "/" in account_id or "\\" in account_id
                or ".." in account_id or len(account_id) > 128):
            return err(400, "bad_request", "account_id 非法")
        status, raw = trae_admin("POST", f"/api/checkin/account/{account_id}", b"")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw.decode("utf-8", "replace")
        return JSONResponse(status_code=status,
                            content=parsed if isinstance(parsed, (dict, list)) else {"data": parsed})

    @router.post("/api/panel/codearts/checkin")
    async def codearts_checkin() -> JSONResponse:
        # 注入缝（仅测试/未来显式接线）：生产不注入 → 恒 503，不盲写
        if codearts_checkin_fn is None:
            return err(503, "checkin_unavailable", _NO_WRITE)
        try:
            result = codearts_checkin_fn("codearts")
        except Exception as exc:
            return err(502, "checkin_error", str(exc))
        return ok(result if isinstance(result, dict) else {"result": result})

    @router.post("/api/panel/checkin")
    async def gateway_checkin() -> JSONResponse:
        # 710010702 未根治的链路：恒 503，绝不触发真实签到写
        return err(503, "checkin_unavailable", _NO_GATEWAY)

    return router
