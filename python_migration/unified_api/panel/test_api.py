"""POST /api/panel/test（契约 §1.7，v1.5 签发；Go 先例 panel.go:719-727 复原）。

测试台薄代理：面板会话鉴权（withAuth 分支 5）→ 请求体四边界校验 → **进程内**
转发统一聊天入口（chat_core.chain_execute，别名路由/预算/统计全生效）→ 响应双形态：

- 成功：**不经面板信封**，OpenAI 形顶层直出（非流式 JSON / 流式 SSE data: 帧
  逐帧透传，[DONE] 收尾）——旧壳 raw fetch 无解包层（index.html:1785 消费面）；
- 失败：信封错误形 {ok:false,error:{code,message}}（旧壳 d.error?.message 咬合，
  index.html:1786）——请求侧 400 invalid_request；**上游非 2xx / 不可达 / 超时
  一律 502 upstream_error**（message 走 summarize_upstream_err 同源提炼，
  绝不透传上游 401/403，防与面板会话 401 混淆）。

请求体（OpenAI Chat 形）：model 必填非空、messages 必填非空数组（元素须为对象）、
stream 严格 bool 可选、body ≤ 1MB；其余 OpenAI 兼容字段（temperature 等）
**原样透传**（转发原始字节，不白名单阉割、不重序列化）。

统一 Key 在转发链凭据位（provider Authorization）注入，明文不出进程、不回显、
不落审计（铁律 5）；固定会话标识 panel-test（Go 同款）——测试台连续提问归于
同一会话、不与外部客户端会话串台。审计 panel.test 行（§3.4 六字段）：
target=模型别名、key=会话指纹 8 位，**绝不落 messages/prompt**；失败也落行。
测试台请求照常落 data/activity.jsonl（Go 统计同源，请求日志页可见，特性非泄漏）。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from python_migration.unified_api import budget as budget_mod, gojson
from python_migration.unified_api.chat_core import ChainResult
from python_migration.unified_api.panel.envelope import audit_write, err
from python_migration.unified_api.panel.gate import PanelState

__all__ = ["build_test_router", "SESSION_ID", "MAX_BODY"]

_log = logging.getLogger(__name__)

MAX_BODY = 1024 * 1024  # 契约 §1.7 边界校验：body ≤ 1MB
SESSION_ID = "panel-test"  # Go panel.go:725 HeaderSessionID 同款固定值


class Invalid(ValueError):
    """请求体校验失败（API 层归一 400 invalid_request）。"""


def _validate_body(raw: bytes, body: Any) -> bool:
    """四边界校验（§1.7）：body ≤ 1MB、model 非空、messages 非空数组、stream 严格 bool。

    返回 stream 取值（缺省 False）。只校验签名边界，其余字段原样透传不阉割。
    """
    if len(raw) > MAX_BODY:
        raise Invalid("请求体超过 1MB 上限")
    if not isinstance(body, dict):
        raise Invalid("请求体须为 JSON 对象")
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise Invalid("model 须为非空字符串")
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise Invalid("messages 须为非空数组")
    if any(not isinstance(m, dict) for m in msgs):
        raise Invalid("messages 数组元素须为对象")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise Invalid("stream 只接受 true / false")
    return bool(body.get("stream"))


# 安全说明（门禁误报依据）：鉴权 authenticate 归属挂载层 withAuth 分支 5 统一覆盖
# （/api/panel/* 只认 cookie wb2api_panel 会话）；统一 Key 不经本层——
# 进程内转发链凭据位注入，明文不出进程、不回显、不落审计（铁律 5）；
# 审计 key 为会话指纹 8 位（sha256(token) 截断），绝不落明文 token/messages。
def build_test_router(state: PanelState, *,
                      forward: Callable[..., ChainResult],
                      budget: Any = None, usage: Any = None) -> APIRouter:
    """budget/usage（L8）：Go panel.go:719-726 测试台复用统一聊天入口——预算闸与
    统计全生效。预算拒 → **面板信封形** 429（本组失败惯例 {ok:false,error:{code,message}}，
    与 /v1/chat/completions 的 OpenAI 形分化的既有契约差异登记）；usage 在拒路径补
    add_req（Go addReq 在闸前，被拒请求也计用量——净效果每请求恰计一次）。"""
    router = APIRouter()

    @router.post("/api/panel/test")
    async def panel_test(req: Request) -> Response:
        remote = req.client.host if req.client else ""
        rec = getattr(req.state, "panel_rec", None) or {}
        key = str(rec.get("token_fp", ""))[:8]
        alias = ""

        def _audit(status: int) -> None:
            # §3.4 纪律：失败也落行；六字段锁死，绝不落 messages/prompt。
            audit_write(state, action="panel.test", target=alias, status=status,
                        remote=remote, key=key)

        # L8 当日积分预算闸：位置在**读 body 之前**（Go chatCompletions 顺序：
        # addReq → admit → ReadAll）。target 空（未解析 body，不编造）。
        if budget is not None and not budget.admit():
            used, limit, _ = budget.snapshot()
            if usage is not None:
                try:
                    usage.add_req()  # Go addReq 在闸前：被拒也计用量
                except Exception:
                    pass
            _audit(429)
            return err(429, "daily_budget_exceeded",
                       budget_mod.exhausted_message(used, limit))

        raw = await req.body()
        body: Any = None
        try:
            parsed = gojson.loads(raw or b"{}")
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            body = parsed
            model = parsed.get("model")
            if isinstance(model, str):
                alias = model.strip()

        try:
            is_stream = _validate_body(raw, body)
        except Invalid as exc:
            _audit(400)
            return err(400, "invalid_request", str(exc))

        accept = req.headers.get("Accept") or (
            "text/event-stream" if is_stream else "application/json")
        try:
            result = forward(raw, accept, alias, is_stream, SESSION_ID)
        except Exception as exc:  # 转发链内部异常：归一 502 信封，绝不泄内部细节
            _log.warning("panel.test forward failed: %s", type(exc).__name__)
            _audit(502)
            return err(502, "upstream_error", f"转发内部错误（{type(exc).__name__}）")

        if result.kind == "unknown_model":
            result.record(400)
            _audit(400)
            # 裁定 1 边界：message 指名 model 字段与实际值（§1.2「指名字段」口径）。
            return err(400, "invalid_request",
                       f"model 字段值 {alias!r} 不是已注册的模型别名")
        if result.kind in ("empty_stream", "empty_completion"):
            result.record(502)
            _audit(502)
            return err(502, "upstream_error", result.error_message)
        if result.kind == "upstream_error":
            # 上游非 2xx / 不可达 / 超时（含上游 401/403）一律 502 upstream_error。
            # 外露码恒 upstream_error（§1.2 唯一 502 码，v1.5.3 勘误）；传输层合成
            # 分类名 upstream_unreachable 只作内部标识，message 换人话文案。
            result.record(502)
            _audit(502)
            msg = result.error_summary or "上游请求失败"
            if msg == "upstream_unreachable":
                msg = "上游不可达或超时"
            return err(502, "upstream_error", msg)

        # 成功：不经信封，OpenAI 形顶层直出（非流式 JSON / 流式 SSE 逐帧）。
        result.record(result.status)
        _audit(result.status)
        if result.chunks:
            def gen():
                for ch in result.chunks:
                    yield ch
            return StreamingResponse(gen(), status_code=result.status,
                                     media_type="text/event-stream",
                                     headers=dict(result.headers))
        return Response(result.body, status_code=result.status,
                        media_type="application/json", headers=dict(result.headers))

    return router
