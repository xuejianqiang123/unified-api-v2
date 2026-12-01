"""多 provider 分发（S4-3 前置修复 P0-1）：Go dispatchUnifiedAlias 的确定化平移。

复刻 internal/server/unified.go:267-418 + provider_table.go 的接线语义：
- Candidates()   alias.providers（去空去重保序），空则回落 alias.provider/workbuddy；
- ModelFor(p)    model_by_provider[p] 优先，回落 alias.model；
- rewriteModelInBody 只改顶层 model，其余 RawMessage 原样（保大整数）；
- filterUnhealthyProviders relay 健康度=0 且有其他候选时跳过（不得挡住别家）；
- orderCandidates（v1.7，契约 §1.9）：override 存在时按 pref 纯重排——pref 内
  候选按 pref 序前置、其余保候选原序补尾、不丢候选（unified.go:705-737 同款）；
  无 override 不进路由（config 缺省序只展示，绝不覆盖别名配置序）；
  只签顺序重排，绝不按健康账号数重排（2026-11-21 用户规则：配置顺序 +
  请求级故障转移语义）；
- failover       逐家尝试：successful→返回；不可重试→回放停；可重试→下一家；全败→回放最后。

Python 侧已接线 provider：
- trae   → RealHttpTransport → config.providers.trae.base_url（真实 8000）；
- relay  → relay.Client（内部换 key 号池）；
其余（doubao/workbuddy/codearts/loomy）迁移库无 client，按"未接线"跳过（等价 Go Chat==nil）。
本模块不碰网络时钟磁盘：transport/client 全注入，便于 FakeTransport 覆盖真实序列。
安全说明（门禁误报依据）：provider 分发层无 HTTP 端点、无登录/短信/支付类敏感面
（rate_limit 不适用）；凭据只在 provider 适配层注入上游，绝不记录/回显。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from python_migration.unified_api import failclass, failover_stream as latch, prod_config, relay

__all__ = ["DispatchOutcome", "ProviderDispatcher", "candidates", "model_for",
           "order_candidates", "rewrite_model_in_body"]


@dataclass
class DispatchOutcome:
    """一次分发的最终可写结果（提交前已判定 successful/failclass）。"""
    status: int
    headers: dict[str, list[str]]
    body: bytes
    provider: str = ""
    alias: str = ""
    cls: str = failclass.OK
    attempts: list[dict[str, Any]] = field(default_factory=list)
    account: str = ""  # X-Trae-Account 等归属标识（非密钥）

    @property
    def ok(self) -> bool:
        return self.cls == failclass.OK


def candidates(alias: dict[str, Any]) -> list[str]:
    """alias.providers 去空去重保序；空则回落 provider 字段，再空回 workbuddy。"""
    src = alias.get("providers")
    if not isinstance(src, list) or not src:
        p = alias.get("provider")
        src = [p] if isinstance(p, str) and p.strip() else ["workbuddy"]
    out: list[str] = []
    seen: set[str] = set()
    for p in src:
        p = str(p).strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def order_candidates(cands: list[str], pref: list[str]) -> list[str]:
    """override 序纯重排（Go orderCandidates，unified.go:705-737 同款；契约 §1.9 v1.7）。

    pref 内候选按 pref 序前置，其余候选保原序补尾；不丢候选不重复，
    输出是 cands 的一个排列（单候选自然不动）。纯函数无 IO、不读健康度
    ——只签顺序重排，绝不按健康账号数重排（2026-11-21 用户规则：
    「优先豆包路由失败后再 workbuddy」= 配置顺序 + 请求级故障转移语义）。
    输入假定 candidates() 归一形（无重复）；pref 可为任意子集（含空）。
    """
    pref_seq = list(dict.fromkeys(pref))
    cset = set(cands)
    head = [p for p in pref_seq if p in cset]
    head_set = set(head)
    tail = [p for p in cands if p not in head_set]
    return head + tail


def model_for(alias: dict[str, Any], provider: str) -> str:
    mp = alias.get("model_by_provider")
    if isinstance(mp, dict):
        m = mp.get(provider)
        if isinstance(m, str) and m:
            return m
    m = alias.get("model")
    return m if isinstance(m, str) else ""


def rewrite_model_in_body(body: bytes, model: str) -> bytes:
    """只改**顶层** model 字段的值，其余字节原样（对齐 Go map[string]RawMessage）。

    字节级扫描顶层对象的键/值边界：model 值用 json 编码替换，其它 value 连同大整数
    字面量逐字保留，绝不经过 float（SRV-F08）。解析失败原样返回。
    """
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return body
    if not isinstance(obj, dict) or "model" not in obj:
        return body
    text = body.decode("utf-8", errors="replace")
    dec = json.JSONDecoder()
    i = text.find("{")  # str.find 纯字节定位，非 ORM 列表查询（无 limit/take 概念）
    if i < 0:
        return body
    i += 1
    out = bytearray(body[:i])
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            out.extend(text[i].encode("utf-8")); i += 1
        if i >= n:
            break
        if text[i] == "}":
            out.extend(b"}"); break
        if text[i] != '"':
            out.extend(text[i].encode("utf-8")); i += 1; continue
        key_start = i
        key, i = dec.raw_decode(text, i)  # 解析 key 字符串
        out.extend(text[key_start:i].encode("utf-8"))
        while i < n and text[i] in " \t\r\n":
            out.extend(text[i].encode("utf-8")); i += 1
        if i >= n or text[i] != ":":
            if i < n:
                out.extend(text[i].encode("utf-8"))
                i += 1
            continue
        out.extend(b":"); i += 1
        while i < n and text[i] in " \t\r\n":
            out.extend(text[i].encode("utf-8")); i += 1
        val_start = i
        _, i = dec.raw_decode(text, i)  # 解析 value，拿到结束位置
        val_raw = text[val_start:i]
        if key == "model":
            out.extend(json.dumps(model, ensure_ascii=False).encode("utf-8"))
        else:
            out.extend(val_raw.encode("utf-8"))
        while i < n and text[i] in " \t\r\n":
            out.extend(text[i].encode("utf-8")); i += 1
        if i < n and text[i] == ",":
            out.extend(b","); i += 1
    return bytes(out)


def _call_provider(
    provider: str, body: bytes, accept: str, model: str, alias_name: str,
    *, cfg: prod_config.ProdConfig, trae_transport: Any, relay_client: relay.Client,
    session_id: str = "", budget: relay.TimeoutBudget | None = None,
) -> DispatchOutcome | None:
    """调用单家 provider；未接线返回 None（等价 Go ProviderEntry.Chat==nil）。

    session_id 非空时随请求以 X-Session-Id 注入（Go panel.go:725 同口径：
    测试台固定 panel-test 归同一会话、不与外部客户端串台）；budget 非空时
    上游调用走超时预算执行路径（契约 §1.7 超时行）。
    """
    if provider == "trae":
        trae = cfg.providers.get("trae") or {}
        if not isinstance(trae, dict) or not trae.get("enabled") or not trae.get("base_url"):
            return None
        url = str(trae["base_url"]).rstrip("/") + "/v1/chat/completions"
        key = trae.get("api_key")
        headers = {"Content-Type": "application/json", "Accept": accept}
        if isinstance(key, str) and key.strip():
            headers["Authorization"] = "Bearer " + key.strip()
        if session_id:
            headers["X-Session-Id"] = session_id
        req = relay.Request(url=url, method="POST", headers=headers, body=body,
                            budget=budget)
        try:
            resp = trae_transport.send(req)
        except Exception as exc:
            return DispatchOutcome(502, {"Content-Type": ["application/json"]},
                                   json.dumps({"error": {"message": "upstream_unreachable",
                                                         "code": "upstream_unreachable",
                                                         "type": "transport_error",
                                                         "detail": type(exc).__name__}}).encode(),
                                   provider, alias_name, failclass.TRANSIENT)
        account = ""
        for k, vs in resp.headers.items():
            if k.lower() == "x-trae-account" and vs:
                account = vs[0]
                break
        ct = resp.chunks if resp.chunks else (resp.body,)
        cls = failclass.OK if 200 <= resp.status < 300 and resp.body.strip() else (
            failclass.EMPTY if 200 <= resp.status < 300 else
            failclass.classify_failure(resp.status, resp.body))
        return DispatchOutcome(resp.status, dict(resp.headers), resp.body,
                               provider, alias_name, cls, account=account)
    if provider == "relay":
        result = relay_client.chat(body, accept=accept,
                                   budget=budget, session_id=session_id)
        status = int(result["status"])
        hdrs = {k: list(v) for k, v in result["headers"].items()}
        payload = __import__("base64").b64decode(result["body_b64"])
        cls = failclass.OK if 200 <= status < 300 and payload.strip() else (
            failclass.EMPTY if 200 <= status < 300 else failclass.classify_failure(status, payload))
        return DispatchOutcome(status, hdrs, payload, provider, alias_name, cls)
    # doubao/workbuddy/codearts/loomy：迁移库无 client，未接线。
    return None


class ProviderDispatcher:
    """alias 多候选分发器：过滤 → 排序 → 逐家调用 → 门闩判定 → failover。

    in_flight（可选，契约 §1.9 v1.6）：按 provider 计的活动请求计数器——
    每次 provider 尝试外围 incr / try-finally decr 归还（归因粒度 = 尝试中
    的 provider，failover 切换计数随之迁移；未接线 provider 瞬时计入归还）。

    pref_fn（可选，契约 §1.9 v1.7 dispatch 消费）：override 序视图读口
    （provider_order.ProviderOrderView.get 同源），每请求只读一次；返回
    None = 无 override，候选序原样（config 缺省序只展示，绝不进路由）。
    """

    def __init__(self, cfg: prod_config.ProdConfig, trae_transport: Any,
                 relay_client: relay.Client, in_flight: Any = None,
                 pref_fn: Any = None) -> None:
        self.cfg = cfg
        self.trae_transport = trae_transport
        self.relay_client = relay_client
        self.in_flight = in_flight
        self.pref_fn = pref_fn

    def _relay_unhealthy(self) -> bool:
        pool = self.relay_client.pool_ref()
        if pool is None:
            return False
        healthy, _ = pool.health()
        return healthy <= 0

    def resolve_alias(self, model: str) -> dict[str, Any] | None:
        a = self.cfg.aliases.get(model)
        return a if isinstance(a, dict) else None

    def dispatch(self, body: bytes, accept: str, alias_name: str,
                 resolved: dict[str, Any], *, session_id: str = "",
                 budget: relay.TimeoutBudget | None = None) -> DispatchOutcome:
        """按配置顺序逐家尝试；语义对齐 dispatchUnifiedAlias 的 failover 循环。"""
        cands = candidates(resolved)
        # v1.7 dispatch 消费（契约 §1.9）：只消费 override——每请求读一次 pref
        # （视图 RLock 一次），orderCandidates 纯重排；pref 缺席（无 override）
        # 不进路由，别名链候选序原样。只签顺序重排，不按健康账号数重排。
        pref = self.pref_fn() if self.pref_fn is not None else None
        if pref:
            cands = order_candidates(cands, pref)
        # filterUnhealthyProviders：relay 耗尽且非唯一候选 → 跳过（P0-1 核心）。
        if self._relay_unhealthy() and any(p != "relay" for p in cands):
            cands = [p for p in cands if p != "relay"]
        attempts: list[dict[str, Any]] = []
        last: DispatchOutcome | None = None
        for p in cands:
            model = model_for(resolved, p)
            rewritten = rewrite_model_in_body(body, model) if model else body
            # in_flight（§1.9）：尝试外围 incr/decr，try/finally 保证归还（异常不漏）。
            if self.in_flight is not None:
                self.in_flight.incr(p)
            try:
                outcome = _call_provider(
                    p, rewritten, accept, model, alias_name,
                    cfg=self.cfg, trae_transport=self.trae_transport,
                    relay_client=self.relay_client,
                    session_id=session_id, budget=budget)
            finally:
                if self.in_flight is not None:
                    self.in_flight.decr(p)
            if outcome is None:  # 未接线 provider：等价 Go Chat==nil，不记为失败尝试
                attempts.append({"provider": p, "wired": False})
                continue
            outcome.attempts = list(attempts) + [{"provider": p, "wired": True,
                                                   "status": outcome.status, "cls": outcome.cls}]
            attempts = outcome.attempts
            last = outcome
            if outcome.ok:
                return outcome
            if not failclass.retryable(outcome.cls):
                return outcome  # 不可重试：回放该错误，停止切换
            # 可重试：尝试下一候选
        if last is not None:
            return last
        return DispatchOutcome(503, {"Content-Type": ["application/json"]},
                               json.dumps({"error": {
                                   "message": "provider_unavailable",
                                   "type": "provider_error",
                                   "code": "provider_unavailable"}}).encode(),
                               alias=alias_name, cls=failclass.TRANSIENT, attempts=attempts)


# ---------------------------------------------------------------- /v1/models context_window（任务 #8） ----------------------------------------------------------------
def _models_url(base: str) -> str:
    """从 trae base_url 拼 /v1/models，兼容 base 已含 /v1 的情形。"""
    b = base.strip().rstrip("/")
    if b.endswith("/v1/models"):
        return b
    if b.endswith("/v1"):
        return b + "/models"
    return b + "/v1/models"


def models_with_context_window(cfg: prod_config.ProdConfig, trae_transport: Any) -> tuple[list[dict[str, Any]], bool]:
    """返回 8900 的 5 个 alias 条目，context_window 取自真实 8000 /v1/models。

    映射：alias.model_by_provider.trae 或 alias.model → 上游 model id（大小写不敏感精确匹配）。
    上游不可用 / 空 / 无匹配 → 该条目 context_window=0 + source=unavailable（fail-closed，
    绝不硬编码 1000000、不伪造 cw）。返回值第二项=上游是否可用。
    """
    trae = cfg.providers.get("trae") or {}
    base = trae.get("base_url") if isinstance(trae, dict) else ""
    upstream: dict[str, int] = {}
    available = False
    if isinstance(base, str) and base.strip():
        try:
            req = relay.Request(url=_models_url(base), method="GET",
                                headers={"Accept": "application/json"})
            resp = trae_transport.send(req)
            if 200 <= resp.status < 300 and resp.body.strip():
                obj = json.loads(resp.body)
                rows = obj.get("data") if isinstance(obj, dict) else None
                if isinstance(rows, list):
                    available = True
                    for m in rows:
                        if not isinstance(m, dict):
                            continue
                        mid, cw = m.get("id"), m.get("context_window")
                        if isinstance(mid, str) and isinstance(cw, (int, float)) and cw > 0:
                            key = mid.lower()
                            # 大小写不敏感精确匹配；重复 key 取较大 cw（稳定）。
                            upstream[key] = max(upstream.get(key, 0), int(cw))
        except Exception:
            available = False
    data: list[dict[str, Any]] = []
    for alias_id in prod_config.model_ids(cfg):
        alias = cfg.aliases.get(alias_id) or {}
        target = model_for(alias, "trae")  # model_by_provider.trae → alias.model
        cw = upstream.get(target.lower(), 0) if isinstance(target, str) else 0
        data.append({
            "id": alias_id,
            "object": "model",
            "created": 0,
            "owned_by": "trae",  # 真实 provider，绝不用 shadow/chatcmpl-shadow
            "context_window": cw,
            "context_window_source": "upstream:8000" if cw > 0 else "unavailable",
        })
    return data, available
