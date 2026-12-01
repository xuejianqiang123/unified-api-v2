"""统一聊天处理链共用内核（chatCompletions 同源口径，Go handler.go:524 平移语义）。

/v1/chat/completions（OpenAI 形）与 /api/panel/test（面板测试台，契约 §1.7）共享
同一条处理链——别名路由 / failover / 号池预算 / 活动统计口径全生效：

- dispatcher.dispatch：alias 白名单 fail-closed（unknown_model）→ 多候选 failover；
- 成功路径：门闩 StreamCaptureWriter 上游真名回写别名（SSE 逐帧 / 非流式整段）
  + 空流/空响应兜底（P0-2：绝不回 200 空载荷）；
- 活动流水 record：activity.jsonl 照常落（测试台请求也落——Go 统计同源，
  契约 §1.7 转发行；请求日志页可见，特性非泄漏）。

错误响应形状两处分化（契约差异，不在本层统一）：
- /v1/chat/completions：OpenAI error 形（{"error":{message,type,code}}）；
- /api/panel/test：面板信封形（§1.2 {ok:false,error:{code,message}}）+ 上游失败
  一律 502 upstream_error、message 走 summarize_upstream_err 同源提炼（§1.7 失败映射行）。

安全说明（门禁误报依据）：统一 Key/凭据只在 provider 适配层（Authorization 头）
注入上游，本层不记录、不回显、不落审计任何凭据（铁律 5）；本模块无 HTTP 路由、
无鉴权面——鉴权 authenticate 由调用方挂载层（withAuth）统一覆盖；无登录/短信/
支付类敏感端点（rate_limit 不适用，敏感端点限流在面板登录防爆破与网关层覆盖）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from python_migration.unified_api import (
    failclass, failover_stream as latch, gojson, prod_dispatch, relay,
)
from python_migration.unified_api.prod_transport import split_sse_chunks

__all__ = ["ChainResult", "WrapResult", "chain_execute", "make_recorder",
           "wrap_success"]


class _ASGIWriter:
    """把门闩输出收集为可逐帧 yield 的下游 writer（实现 latch.ResponseWriter）。"""

    def __init__(self) -> None:
        self.hdr: dict[str, list[str]] = {}
        self.status = 200
        self.wrote_header = False
        self.chunks: list[bytes] = []

    def Header(self) -> dict[str, list[str]]:
        return self.hdr

    def WriteHeader(self, status: int) -> None:
        self.status = status
        self.wrote_header = True

    def Write(self, p: bytes) -> int:
        if p:
            self.chunks.append(bytes(p))
        return len(p)

    def Flush(self) -> None:
        pass  # StreamingResponse 每个 yield 即一次网络 flush


@dataclass
class WrapResult:
    """成功路径门闩改写结果。ok=False 时 error=empty_stream | empty_completion。"""
    ok: bool
    body: bytes = b""
    chunks: tuple[bytes, ...] = ()
    error: str = ""
    message: str = ""


@dataclass
class ChainResult:
    """一次统一链执行的最终事实（响应形状由调用方按契约分化组装）。

    kind：success | upstream_error | unknown_model | empty_stream | empty_completion。
    record(final_status)：活动流水落行（activity.jsonl），cls/outcome 已绑定。
    """
    kind: str
    status: int
    cls: str = failclass.OK
    headers: dict[str, list[str]] = field(default_factory=dict)
    body: bytes = b""
    chunks: tuple[bytes, ...] = ()
    outcome: Any = None
    error_summary: str = ""
    error_message: str = ""
    record: Callable[[int], None] = lambda status: None


def _rec_account(client: relay.Client, outcome: Any) -> str:
    """流水 account（非密钥）：trae 取 X-Trae-Account；relay 取号池 label（端点名 / 掩码 key）。"""
    if outcome.account:
        return outcome.account
    pool = client.pool_ref()
    if pool is None:
        return ""
    for k, vs in outcome.headers.items():
        if k.lower() == "x-relay-key" and vs:
            return pool.label_of(str(vs[0]))
    return ""


def make_recorder(client: relay.Client, activity_log: Any, alias: str,
                  resolved: dict[str, Any] | None, is_stream: bool,
                  t0: float) -> Callable[[int, str, Any], None]:
    """活动流水写者工厂（与 chat 端点 _rec 同口径）。

    写者双重兜底（record 内 + 此处），任何异常都吞掉：绝不上抛到响应路径。
    """

    def rec(status: int, cls: str, outcome: Any = None) -> None:
        if activity_log is None:
            return
        try:
            prov = outcome.provider if outcome is not None else ""
            acc = _rec_account(client, outcome) if outcome is not None else ""
            mdl = prod_dispatch.model_for(resolved, prov) if prov and resolved else ""
            activity_log.record(
                provider=prov, model=mdl, alias=alias, account=acc,
                status=status, ms=max(0, int((time.monotonic() - t0) * 1000)),
                stream=is_stream, failclass=cls)
        except Exception:
            pass  # 流水写者抛任何异常都吞掉：绝不上抛到响应路径

    return rec


def scan_sse_content(chunks: tuple[bytes, ...]) -> tuple[bool, bool]:
    """扫描 SSE 帧集合 → (是否含 data: 帧, 是否含内容帧)。

    内容帧口径（契约 §1.7 空流判定，v1.5.3 裁定 2）：data: 帧 JSON 里
    choices[].delta 携带 content / reasoning_content 键（值非 null）才算内容帧；
    data: [DONE]、role-only 帧、空 delta 帧均不算。非 data: 整段帧（上游忽略
    stream 直回 JSON 的兼容边）不参与「空流」判定（has_data=False 回退旧口径）。
    """
    has_data = False
    for fr in chunks:
        for line in fr.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            has_data = True
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = gojson.loads(payload)
            except ValueError:
                continue  # 非 JSON data 帧不证明携带内容，按无内容处理
            if not isinstance(obj, dict):
                continue
            for ch in obj.get("choices") or []:
                delta = ch.get("delta") if isinstance(ch, dict) else None
                if not isinstance(delta, dict):
                    continue
                # 「携带」判读：值非空才算内容帧——content:"" 空转帧不能洗出
                # 200 空载荷（P0-2）；null/缺席/空串一律不算。
                for key in ("content", "reasoning_content"):
                    v = delta.get(key)
                    if v is not None and v != "":
                        return True, True
    return has_data, False


def wrap_success(alias: str, outcome: Any, is_stream: bool) -> WrapResult:
    """成功路径门闩改写（chatCompletions 同源）：上游真名回写别名 + 空载荷兜底。

    SSE 逐帧（split_sse_chunks 按 \\n\\n 切帧）/ 非流式整段。空载荷判定
    （v1.5.3 裁定 2 口径）：流式 = 整条流**无任何内容帧**（role-only 首帧/
    纯 [DONE] 都算空）→ empty_stream；非流式 2xx 空响应体 → empty_completion
    （调用方归一 502）。判定发生在首字节发出之前（本层缓冲式重组），
    「已转发过帧后的中断」由传输层已读帧保留路径覆盖、状态不回改。
    """
    out = _ASGIWriter()
    cap = latch.StreamCaptureWriter(out, alias)
    for k, vals in outcome.headers.items():
        if k.lower() not in ("content-length", "transfer-encoding"):
            cap.Header()[k] = list(vals)
    ct = " ".join(v for k, vs in outcome.headers.items()
                  if k.lower() == "content-type" for v in vs).lower()
    is_sse = is_stream or "text/event-stream" in ct
    if is_sse and "text/event-stream" not in ct:
        cap.Header()["Content-Type"] = ["text/event-stream"]
    cap.WriteHeader(outcome.status)

    if is_sse:
        for fr in split_sse_chunks(outcome.body):
            cap.Write(fr)
        has_data, has_content = scan_sse_content(tuple(out.chunks))
        if not out.chunks or (has_data and not has_content):
            # 空流 = 无帧，或有 data: 帧但整条流无内容帧（role-only/[DONE] 算空）。
            return WrapResult(ok=False, error="empty_stream", message="上游返回空 SSE 流")
        return WrapResult(ok=True, chunks=tuple(out.chunks))

    cap.Write(outcome.body)
    if not cap.committed:
        cap.fallback_replay()
    body_out = b"".join(out.chunks) or outcome.body
    if not body_out.strip():
        return WrapResult(ok=False, error="empty_completion", message="上游返回空响应体")
    return WrapResult(ok=True, body=body_out)


def chain_execute(dispatcher: Any, client: relay.Client, activity_log: Any,
                  raw: bytes, accept: str, alias: str, is_stream: bool,
                  *, session_id: str = "",
                  budget: relay.TimeoutBudget | None = None) -> ChainResult:
    """执行统一聊天链：别名解析 → dispatch（failover/预算/统计）→ 成功门闩改写。

    不组装 HTTP 响应（形状由调用方按契约分化）；record 已绑定 cls/outcome，
    调用方在每个退出点用**最终 HTTP 状态**调 result.record(status) 落流水。
    """
    t0 = time.monotonic()
    resolved = dispatcher.resolve_alias(alias) if alias else None
    rec = make_recorder(client, activity_log, alias, resolved, is_stream, t0)

    def _done(result: ChainResult) -> ChainResult:
        result.record = lambda status: rec(status, result.cls, result.outcome)
        return result

    if resolved is None:
        # 对齐 Go unknown_model：未注册别名 → 400，不静默发往某家。
        return _done(ChainResult(kind="unknown_model", status=400,
                                 cls=failclass.BAD_REQUEST))

    outcome = dispatcher.dispatch(raw or b"{}", accept, alias, resolved,
                                  session_id=session_id, budget=budget)
    hdrs = {"X-S4-Failclass": outcome.cls,
            "X-Tool-Capability-Check": "not-checked"}
    if outcome.provider:
        hdrs["X-S4-Provider"] = outcome.provider
    if outcome.account:
        hdrs["X-S4-Account"] = outcome.account

    if not outcome.ok:
        # P0-2 / SRV-S03：非 2xx 或空 payload 不得提交 200；facts 原样交调用方分化。
        summary = relay.summarize_upstream_err(
            outcome.body.decode("utf-8", errors="replace"), 240)
        if not summary:  # 空错误体（含 2xx 空壳归 EMPTY）：给出稳定可读提示
            summary = "上游返回空 SSE 流" if is_stream else "上游返回空响应体"
        return _done(ChainResult(kind="upstream_error", status=outcome.status,
                                 cls=outcome.cls, headers=hdrs, body=outcome.body,
                                 outcome=outcome, error_summary=summary))

    wrap = wrap_success(alias, outcome, is_stream)
    if not wrap.ok:
        return _done(ChainResult(kind=wrap.error, status=502, cls=failclass.EMPTY,
                                 headers=hdrs, outcome=outcome,
                                 error_summary=wrap.message, error_message=wrap.message))
    return _done(ChainResult(kind="success", status=outcome.status, cls=outcome.cls,
                             headers=hdrs, body=wrap.body, chunks=wrap.chunks,
                             outcome=outcome))
