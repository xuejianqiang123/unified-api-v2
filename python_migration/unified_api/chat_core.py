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
           "record_superseded_attempts", "wrap_success"]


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


def _cache_hit_of(found: dict[str, Any]) -> int:
    """缓存命中 token：新式 `prompt_tokens_details.cached_tokens` 优先，回退老式字段。

    两种形态并存（2026-12-05 实测）：trae 走 OpenAI 新式嵌套
    ``usage.prompt_tokens_details.cached_tokens``（值已含在 prompt_tokens 内，
    故「新增输入」= prompt_tokens − cached_tokens）；DeepSeek 直连仍用
    ``prompt_cache_hit_tokens``。缺失 → 0（观测缺失，不编造）。
    """
    details = found.get("prompt_tokens_details")
    if isinstance(details, dict):
        cached = details.get("cached_tokens")
        if isinstance(cached, (int, float)) and cached >= 0:
            return int(cached)
    return int(found.get("prompt_cache_hit_tokens") or 0)


def _extract_usage(body: bytes, chunks: tuple[bytes, ...] = ()) -> dict[str, Any] | None:
    """从响应提取 usage 观测（Go chatStatsReader/fillStatFromUsage 同口径）。

    流式 = **最后一个含 usage 的 data 帧为准**（stream_capture.go:33「最后
    一个 usage 帧为准」）；无逐帧 chunks 时从 body 按 SSE 空行切帧（生产
    DispatchOutcome 只有 body）。非流式 = 整段 JSON 的 usage。无观测返回 None——
    缺失≠0（不编造，宁可数字偏小）。credit 仅显式出现才算观测（显式 0 合法）。
    """
    found: dict[str, Any] | None = None
    frames: list[bytes] = []
    # 生产 DispatchOutcome 只带 body、不带 chunks：无逐帧输入时按 SSE 空行切帧，
    # 否则整条流会被当单个 JSON 解析 → usage 永远取不到（今日 token 恒 0）。
    sources = chunks or split_sse_chunks(body or b"")
    for fr in sources:
        for line in fr.split(b"\n"):
            if line.startswith(b"data:"):
                frames.append(line[5:].strip())
    payloads = frames or [body or b""]
    for payload in payloads:
        if not payload or payload == b"[DONE]":
            continue
        try:
            obj = gojson.loads(payload)
        except ValueError:
            continue
        u = obj.get("usage") if isinstance(obj, dict) else None
        if isinstance(u, dict):
            found = u
    if not found:
        return None
    out: dict[str, Any] = {
        "prompt_tokens": int(found.get("prompt_tokens") or 0),
        "completion_tokens": int(found.get("completion_tokens") or 0),
        # 缓存命中双形态（2026-12-05）：新式 prompt_tokens_details.cached_tokens
        # （实测 trae deepseek 走这个，值含在 prompt_tokens 内）+ 老式 DeepSeek
        # prompt_cache_hit_tokens。只认老式会让 trae 的缓存行恒 0。
        "cache_hit": _cache_hit_of(found),
        "cache_miss": int(found.get("prompt_cache_miss_tokens") or 0),
        "cache_write": int(found.get("prompt_cache_write_tokens") or 0),
    }
    total = found.get("total_tokens")
    out["total_tokens"] = int(total) if isinstance(total, (int, float)) else None
    if "credit" in found and isinstance(found["credit"], (int, float)):
        out["credit"] = float(found["credit"])
    return out


def _observe(metrics: Any, usage: Any, alias: str, is_stream: bool, t0: float,
             status: int, outcome: Any, daily_budget: Any = None) -> None:
    """L5 观测埋点（Go chatStat.done 单一出口语义）：metrics 聚合 + usage 账本 + L8 预算记账。

    与活动流水独立记账（activity_log 可为 None，本段照记——Go addTokens 覆盖
    所有 provider，unified.go:324-326）。任何异常吞掉，绝不上抛到响应路径。
    daily_budget（L8）：Go logging.go:85 done() 内 budget.add(s.credit, s.hasCredit)
    同位——只计观测到的扣费（缺失≠0），失败/无 usage 照常过（滚日副作用）。
    """
    if metrics is None and usage is None and daily_budget is None:
        return
    try:
        u = _extract_usage(outcome.body, getattr(outcome, "chunks", ())) \
            if outcome is not None else None
        total_ms = max(0.0, (time.monotonic() - t0) * 1000)
        if daily_budget is not None:
            daily_budget.add(float((u or {}).get("credit", 0.0)),
                             u is not None and "credit" in u)
        if metrics is not None:
            metrics.record_chat(
                model=alias, status=status, stream=is_stream, total_ms=total_ms,
                ttfb_ms=None,  # 迁移库无首帧时刻观测（不编造，不计入均值分母）
                has_usage=u is not None,
                prompt_tokens=(u or {}).get("prompt_tokens", 0),
                completion_tokens=(u or {}).get("completion_tokens", -1),
                cache_hit=(u or {}).get("cache_hit", 0),
                cache_miss=(u or {}).get("cache_miss", 0),
                cache_write=(u or {}).get("cache_write", 0),
                has_credit=u is not None and "credit" in u,
                credit=(u or {}).get("credit", 0.0))
        if usage is not None and u is not None and u.get("total_tokens") is not None:
            total = int(u["total_tokens"])
            # 明细拆分（2026-12-05，面板卡片三行明细）：三项之和 == total_tokens。
            #   新增输入 = prompt_tokens − cache_hit（cache_hit 已含在 prompt_tokens 内）
            #   输出     = completion_tokens
            #   缓存     = cache_hit
            # 上游未回 usage 时整段不进（缺失≠0）。账本无明细方法（旧替身/影子）→ 回退总量。
            prompt = int(u.get("prompt_tokens") or 0)
            comp = int(u.get("completion_tokens") or 0)
            cache = int(u.get("cache_hit") or 0)
            fresh_input = max(0, prompt - cache)
            add_detail = getattr(usage, "add_tokens_detail", None)
            if callable(add_detail):
                add_detail(total=total, prompt=fresh_input, completion=comp, cache=cache)
            else:
                usage.add_tokens(total)  # Go UsageTokens：末帧 total_tokens
    except Exception:
        pass  # 埋点绝不影响响应路径


def record_superseded_attempts(activity_log: Any, outcome: Any, alias: str,
                               resolved: dict[str, Any] | None, is_stream: bool,
                               t0: float, client_key: str = "") -> None:
    """为 failover 中「被切换的失败尝试」补写 superseded:true 流水行。

    Go 双路径（无埋点三家补写 / 有埋点三家原地打标）在 Python 汇成一条补写路径：
    Python 无分散埋点、activity.jsonl 又 append-only，故统一补写、对齐「每尝试
    一行、切走者带标记、胜出者不带」的结果语义（机制差异登记为可接受偏差）。

    只消费 dispatch 已维护的 ``outcome.attempts``：
    - activity_log / outcome 缺席（影子模式 / unknown_model）→ 不写；
    - wired != True（未接线，Go Chat==nil 根本不尝试）→ 不写；
    - provider == outcome.provider（胜出者由 rec() 写正常行）→ 不写，防双计。

    每行复用写者 ``activity_log.record(..., superseded=True)``——Python 真布尔经
    build_line → gojson.dumps 落成 JSON true（严格布尔契约，禁止自拼 JSON / 传
    "true"/1）。ms 用「到落行为止累计耗时」近似（attempts 无逐次记时）；tokens
    对齐 Go superseded 行 -1；账号留空；failclass/cls 原样透传。

    整段 try/except 吞异常（与 rec() 同纪律）：写失败只被写者 dropped++，绝不上抛
    响应路径。只落流水，不重复 _observe（metrics/usage/budget 一次请求一次）。
    """
    if activity_log is None or outcome is None:
        return
    attempts = getattr(outcome, "attempts", None)
    if not attempts:
        return
    winner = getattr(outcome, "provider", "")
    try:
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            if attempt.get("wired") is not True:
                continue
            prov = attempt.get("provider", "")
            if not prov or prov == winner:
                continue
            mdl = prod_dispatch.model_for(resolved, prov) if resolved is not None else ""
            activity_log.record(
                provider=prov, model=mdl, alias=alias, account="",
                status=int(attempt.get("status", 0)),
                ms=max(0, int((time.monotonic() - t0) * 1000)),
                stream=is_stream, tokens=-1, failclass=attempt.get("cls", failclass.TRANSIENT),
                chars=0, key=client_key, superseded=True)
    except Exception:
        pass  # 流水写者抛任何异常都吞掉：绝不上抛到响应路径


def make_recorder(client: relay.Client, activity_log: Any, alias: str,
                  resolved: dict[str, Any] | None, is_stream: bool,
                  t0: float, *, metrics: Any = None,
                  usage: Any = None, client_key: str = "",
                  daily_budget: Any = None) -> Callable[[int, str, Any], None]:
    """活动流水写者工厂（与 chat 端点 _rec 同口径）。

    写者双重兜底（record 内 + 此处），任何异常都吞掉：绝不上抛到响应路径。
    metrics/usage 为 L5 观测埋点（可选注入，None 不埋）；client_key 为 G7
    客户端密钥标识（非明文指纹，空=测试台/无凭据 → 整键省略）；daily_budget 为
    L8 预算记账（可选注入，None 不记）。
    """

    # Go chatStat.logged 守卫（logging.go:67-71「幂等落一行」）：done() 是唯一出口，
    # 重复调用不得双计——metrics / 活动流水 / 预算记账全部只走第一次。Python 侧
    # result.record 由各响应分支调用，守卫把「误调两次」的双计风险按 Go 契约封死。
    fired = False

    def rec(status: int, cls: str, outcome: Any = None) -> None:
        nonlocal fired
        if fired:
            return
        fired = True
        _observe(metrics, usage, alias, is_stream, t0, status, outcome, daily_budget)
        if activity_log is None:
            return
        # failover 被切换尝试先落 superseded 行（Spec §4.2）：受同一 fired 守卫，
        # 多响应分支重复调 record 也不会双写；winner 由下方正常行负责，两者互斥。
        try:
            if outcome is not None and getattr(outcome, "attempts", None):
                record_superseded_attempts(activity_log, outcome, alias, resolved,
                                           is_stream, t0, client_key)
        except Exception:
            pass  # 与写者同纪律：superseded 落行失败绝不上抛响应路径
        try:
            prov = outcome.provider if outcome is not None else ""
            acc = _rec_account(client, outcome) if outcome is not None else ""
            mdl = prod_dispatch.model_for(resolved, prov) if prov and resolved else ""
            # G7 chars（响应体量，Go recordUsage 同口径）：上游响应字节数；
            # 无 outcome（unknown_model）→ 0。
            chars = len(outcome.body) if outcome is not None and outcome.body else 0
            activity_log.record(
                provider=prov, model=mdl, alias=alias, account=acc,
                status=status, ms=max(0, int((time.monotonic() - t0) * 1000)),
                stream=is_stream, failclass=cls, chars=chars, key=client_key)
        except Exception:
            pass  # 流水写者抛任何异常都吞掉：绝不上抛到响应路径

    return rec


def _has_tool_payload(delta: dict[str, Any]) -> bool:
    """工具调用是否携带有效载荷（非空 tool_calls / 非空 function_call）。

    2026-12-05 现场根因：trae deepseek-v4.1-flash 工具轮只回 `delta.tool_calls`，
    不含 content/reasoning_content；旧判定把这种 200 + 4 帧响应误归空流 502。
    空数组 / 空对象不算载荷，保持 role-only、[DONE]、空转帧判空语义。
    """
    calls = delta.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if call.get("id") or call.get("type"):
                return True
            if isinstance(fn, dict) and any(
                    fn.get(k) not in (None, "") for k in ("name", "arguments")):
                return True
    legacy = delta.get("function_call")
    if isinstance(legacy, dict) and any(
            legacy.get(k) not in (None, "") for k in ("name", "arguments")):
        return True
    return False


def scan_sse_content(chunks: tuple[bytes, ...]) -> tuple[bool, bool]:
    """扫描 SSE 帧集合 → (是否含 data: 帧, 是否含有效载荷帧)。

    有效载荷口径（契约 §1.7 空流判定，v1.5.3 裁定 2 + 2026-12-05 工具轮补钉）：
    data: 帧 JSON 的 choices[].delta 携带非空 content / reasoning_content，或
    非空 tool_calls / function_call，都算有效载荷；data: [DONE]、role-only 帧、
    空 delta 帧、空转帧均不算。非 data: 整段帧（上游忽略 stream 直回 JSON 的
    兼容边）不参与「空流」判定（has_data=False 回退旧口径）。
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
                if _has_tool_payload(delta):
                    return True, True
    return has_data, False


def wrap_success(alias: str, outcome: Any, is_stream: bool) -> WrapResult:
    """成功路径门闩改写（chatCompletions 同源）：上游真名回写别名 + 空载荷兜底。

    SSE 逐帧（split_sse_chunks 按 \\n\\n 切帧）/ 非流式整段。空载荷判定
    （v1.5.3 裁定 2 + 2026-12-05 工具轮补钉）：流式 = 整条流**无任何有效载荷帧**
    （content / reasoning_content / 非空 tool_calls / 非空 function_call；
    role-only 首帧、纯 [DONE]、空转帧都算空）→ empty_stream；非流式 2xx 空响应体 → empty_completion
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
            # 空流 = 无帧，或有 data: 帧但整条流无有效载荷帧（role-only/[DONE] 算空）。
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
                 budget: relay.TimeoutBudget | None = None,
                 metrics: Any = None, usage: Any = None,
                 client_key: str = "", daily_budget: Any = None,
                 groups: list[str] | None = None) -> ChainResult:
    """执行统一聊天链：别名解析 → dispatch（failover/预算/统计）→ 成功门闩改写。

    不组装 HTTP 响应（形状由调用方按契约分化）；record 已绑定 cls/outcome，
    调用方在每个退出点用**最终 HTTP 状态**调 result.record(status) 落流水。
    metrics/usage：L5 观测埋点（Go handler.go:528 addReq 入口全路径计一次 +
    chatStat.done 单一出口聚合），None 不埋（影子只读语义）；client_key：G7
    客户端密钥标识（非明文指纹）；daily_budget：L8 预算记账（done() 出口 add）。
    """
    t0 = time.monotonic()
    if usage is not None:
        try:
            usage.add_req()  # Go handler.go:528：chat 入口全路径计一次
        except Exception:
            # 安全说明（门禁误报依据）：账本埋点失败绝不影响响应路径（Go addReq 同款兜底）。
            pass
    resolved = dispatcher.resolve_alias(alias) if alias else None
    rec = make_recorder(client, activity_log, alias, resolved, is_stream, t0,
                        metrics=metrics, usage=usage, client_key=client_key,
                        daily_budget=daily_budget)

    def _done(result: ChainResult) -> ChainResult:
        result.record = lambda status: rec(status, result.cls, result.outcome)
        return result

    if resolved is None:
        # 对齐 Go unknown_model：未注册别名 → 400，不静默发往某家。
        return _done(ChainResult(kind="unknown_model", status=400,
                                 cls=failclass.BAD_REQUEST))

    # 账号池接线批地基 PR1：groups（命中密钥可见分组）穿 dispatch → selector；
    # None/[] = 测试台无凭据 → 等价 Go keyGroups=nil（不受限），现役两 provider 不消费。
    outcome = dispatcher.dispatch(raw or b"{}", accept, alias, resolved,
                                  session_id=session_id, budget=budget, groups=groups)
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
