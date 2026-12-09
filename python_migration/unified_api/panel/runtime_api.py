"""GET /api/panel/runtime + POST /api/panel/provider-order（契约 §1.9，v1.6 保版）。

概览页「实时使用块 + 选号控件」保版最小设计（保页面内容与观感，不保旧接口形状）：
- GET `/api/panel/runtime`（面板会话，只读零副作用可安全重试）：
  `in_flight` 进程态（全枚举键恒值，缺 0）+ `last5m` 纯日志派生（activity.jsonl
  近 5 分钟窗口行计数，**含 superseded 行**；ok = status ∈ [200,400)）+
  `selection_mode` config `pool.selection_mode` 只读透传（键缺 = weighted，
  **不签写端点**）+ `provider_order`（override 档或缺省序）。
- POST `/api/panel/provider-order`：`{order:[…]}` 或 `{first:"doubao"|"workbuddy"}`
  （G25 两分支并存，拍板 Option A：order 键在场含空数组一律走 order 分支，
  空数组 400 契约不丢；order 键完全缺席才启用 first 短写）全量覆盖生效序
  （整序替换 override，非 delta/patch；order 可为任意子集 1–6 个，服务端
  补齐只在展示出口；幂等可安全重试）；tmp+rename 原子写 `data/provider_order.json`
  **存提交原样**（G26：raw 进内存与磁盘，路由吃 raw 不吃补齐序），**不动
  config.json**；审计 `panel.provider_order`（target：order 形 = 逗号连接提交
  names 原样、first 形 = first 原样，relay.endpoint.reorder 同款口径）。

数据源三分（能日志派生的不进进程态）：in_flight 必须进程态（「在途」语义日志
里不存在，inflight.InFlightCounter）；last5m 纯日志派生（requests_reader 同源
容忍坏行）；selection_mode / provider_order 纯读档。降级：activity.jsonl 缺失
→ last5m 全 0 不 5xx；provider_order.json 缺失/坏档 → source:"config" + 缺省序
不 5xx；in_flight 恒可用（进程内）。

写盘边界（单写者护栏，§1.2 writer_not_owner）：POST 仅在本实例持有 data/ 写盘
边界（影子只读实例 = 面板审计写者缺席，prod_server:86-87 同一 prod 开关）时才落
盘，否则 503 拒绝——影子实例不写任何 data/（仓库既有不变式）。落盘失败 500
`internal_error` 大声报错（写失败不静默）。

v1.7 dispatch 消费（契约 §1.9）：`order_view`（可选，provider_order.ProviderOrderView）
是 override 序的进程内内存视图——POST 落盘成功后 set() 切换（数据面对后续请求
即时生效）；dispatch 侧经 pref_fn=view.get 消费（只消费 override，缺省序不进路由）。

安全说明（门禁误报依据）：鉴权 authenticate 归属挂载层 withAuth 分支 5 统一覆盖
（/api/panel/* 只认 cookie wb2api_panel 会话）；持久化内容只有 §4.1 provider 名
（无凭据面），审计 key = 会话指纹 8 位（sha256(token) 截断）绝不落明文。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from pydantic import ValidationError

from python_migration.unified_api import gojson
from python_migration.unified_api.entry_schema import ProviderOrderBody
from python_migration.unified_api.inflight import InFlightCounter
from python_migration.unified_api.panel import provider_order, requests_reader
from python_migration.unified_api.panel.envelope import audit_write, err, ok
from python_migration.unified_api.panel.gate import PanelState

__all__ = ["build_runtime_router", "last5m_summary", "shape_in_flight", "selection_mode_of"]

_log = logging.getLogger(__name__)

_WINDOW = timedelta(minutes=5)


def shape_in_flight(raw: dict[str, int]) -> dict[str, int]:
    """进程态快照 → §4.1 全枚举键恒值（缺 0；旧读法 infl[n]??0 天然兼容）。"""
    return {p: int(raw.get(p, 0)) for p in provider_order.PROVIDERS}


def last5m_summary(path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """activity.jsonl 近 5 分钟窗口（at ≥ now-5min）纯日志派生（含 superseded 行）。"""
    rows, _bad = requests_reader.read_rows(path)  # 坏行跳过不炸整读（§4.1 读侧纪律）
    cut = (now or datetime.now().astimezone()) - _WINDOW
    requests = ok_n = 0
    by = {p: 0 for p in provider_order.PROVIDERS}
    for r in rows:
        if r.at < cut:
            continue
        requests += 1  # 每行一次尝试——superseded 行也计（Go 统计口径同源）
        if 200 <= int(r.obj["status"]) < 400:
            ok_n += 1
        p = r.obj["provider"]
        if p in by:
            by[p] += 1
    return {"requests": requests, "ok": ok_n, "by_provider": by}


def selection_mode_of(pool_cfg: Any) -> str:
    """config pool.selection_mode 只读透传（键缺/空 = "weighted"；不代偿不改写）。"""
    v = pool_cfg.get("selection_mode") if isinstance(pool_cfg, dict) else None
    return v if isinstance(v, str) and v.strip() else "weighted"


def build_runtime_router(state: PanelState, *, counter: InFlightCounter,
                         aliases: Any, pool_cfg: Any,
                         order_view: Any = None,
                         usage: Any = None) -> APIRouter:
    """usage（可选，usage_stats.UsageStats）：L5 用量账本读面——Go panelJSON 的
    "usage" 键同源语义（panel.go:139「用量：今日/累计（持久化在 data/usage.json，
    重启不清零）」）。None（影子/未接线）→ 不写键，不造零值假账本。"""
    router = APIRouter()
    data_dir = Path(state.base) / "data"
    activity_path = data_dir / "activity.jsonl"
    order_path = data_dir / "provider_order.json"

    def _writer_ok() -> bool:
        # 写盘边界 = 面板审计写者在场（prod_server 生产注入 / 影子 None，同 prod 开关）。
        return getattr(state, "audit", None) is not None

    @router.get("/api/panel/runtime")
    async def panel_runtime() -> Response:
        # G23⑤ 启动快照：读内存视图（POST/启动时值），改档必须重启才生效
        #（Go providerOrderView 同款，消除「活文件」假象）；补齐只在本出口。
        order, source = provider_order.view_order(order_view, aliases, order_path)
        # 同步 I/O 放线程，不阻塞事件循环（last5m_summary 逐行解析 activity.jsonl、
        # snapshot 读盘）。
        import anyio
        last5m = await anyio.to_thread.run_sync(lambda: last5m_summary(activity_path))
        snap = await anyio.to_thread.run_sync(usage.snapshot) if usage is not None else None
        month = await anyio.to_thread.run_sync(usage.month_view) if usage is not None else None
        data: dict[str, Any] = {
            "in_flight": shape_in_flight(counter.snapshot()),
            "last5m": last5m,
            "selection_mode": selection_mode_of(pool_cfg),
            "provider_order": {"order": order, "source": source},
        }
        if snap is not None:
            # L5 读面（Go panel.go:139）：snapshot 顺手落盘（读时才写，IO 不进请求路径）。
            data["usage"] = snap
        if month is not None:
            # 月度视图（2026-12-08「本月 Token」卡片）：与 usage 同源派生（usage_stats.month_view），
            # 只增不改——既有 usage 的 13 个必需键完整、语义未变；注意 snapshot() 返回整个 _data，
            # 故 usage 里也会多出账本新增的 daily 键（加键不删键，老前端按名取键不受影响）。
            # 账本未接线（usage=None）时整键省略，不造零值假账本（同 usage 的降级口径）。
            data["usage_month"] = month
        return ok(data)

    @router.post("/api/panel/provider-order")
    async def set_provider_order(req: Request) -> Response:
        remote = req.client.host if req.client else ""
        rec = getattr(req.state, "panel_rec", None) or {}
        key = str(rec.get("token_fp", ""))[:8]

        raw = await req.body()
        try:
            parsed: Any = gojson.loads(raw or b"")
        except ValueError:
            parsed = None

        # 审计 target（relay.endpoint.reorder 同款「提交原样」口径）：order 形 =
        # 逗号连接提交 names（不填不补）；first 形（order 键完全缺席）= first 原样。
        if isinstance(parsed, dict):
            if isinstance(parsed.get("order"), list):
                target = ",".join(str(n) for n in parsed["order"])
            elif "order" not in parsed and isinstance(parsed.get("first"), str):
                target = parsed["first"]
            else:
                target = ""
        else:
            target = ""

        def _audit(status: int) -> None:
            audit_write(state, action="panel.provider_order", target=target,
                        status=status, remote=remote, key=key)

        # 入口边界 = pydantic schema 校验（ProviderOrderBody，E01）：语义校验委托
        # provider_order.resolve_order_body（G25 两分支并存，单一事实源），失败
        # 消息逐字进 400 信封。
        try:
            model = ProviderOrderBody.model_validate(parsed)
        except ValidationError as exc:
            _audit(400)
            detail = (exc.errors() or [{}])[0].get("msg", "invalid_request")
            return err(400, "invalid_request", str(detail))
        names = list(model.order)

        if not _writer_ok():
            _audit(503)
            return err(503, "writer_not_owner",
                       "本实例只读（影子），provider-order 写操作被单写者护栏拒绝")

        # G26：一律 raw 进内存与磁盘（save/set 传提交原样 names），补齐只在
        # 展示出口（响应 fill_order）——路由吃 raw 不吃补齐序（providerorder.go
        # :100-102 禁令同源）。
        effective = provider_order.fill_order(names)  # 仅响应展示序
        try:
            provider_order.save_override(order_path, names)
        except OSError as exc:
            # 写失败大声报错（不静默洗内存态）；正交上报：审计照样落行。
            _log.error("provider_order 落盘失败：%s", type(exc).__name__)
            _audit(500)
            return err(500, "internal_error", "provider_order.json 落盘失败，本次序未持久化")
        if order_view is not None:
            # v1.7 内存视图切换（契约 §1.9）：落盘成功才 set（写失败不静默
            # 洗内存态），写入提交原样 names（G26），dispatch 对后续请求即时
            # 消费新序（pref 吃 raw，重排不丢候选不覆盖全序）。
            order_view.set(names)
        _audit(200)
        return ok({"order": effective, "source": "override", "persisted": True})

    return router
