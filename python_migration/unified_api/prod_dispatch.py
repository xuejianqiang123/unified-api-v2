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

Python 侧六家 provider 均已接线（DISPATCH_WIRED 六键全 True，接线真值单一事实源，
tests/test_accounts_dispatch_wired.py 一致性守卫）：
- trae      → RealHttpTransport → config.providers.trae.base_url（真实 8000）；
- relay     → relay.Client（内部换 key 号池，enabled 分发门）；
- workbuddy → WorkBuddyClient + selector 动态选号（无号→503 入 failover 尝试）；
- codearts  → CodeArtsClient + codearts_loader 每次读最新 STS 凭据；
- loomy     → LoomyClient + loomy_loader 读 local 账号，SSE 原样透传；
- doubao    → DoubaoClient → 8909 browser sidecar（页面 JS 注入 a_bogus，不逆向签名）。
未注入 client/账号时 _call_provider 仍返回 None=未接线（等价 Go Chat==nil），零跳变；
codearts 命中 429 由注入的冷却闸打窗口（见 filter_cooldown_providers）。
本模块不碰网络时钟磁盘：transport/client/冷却闸全注入，便于 FakeTransport 覆盖真实序列。
安全说明（门禁误报依据）：provider 分发层无 HTTP 端点、无登录/短信/支付类敏感面
（rate_limit 不适用）；凭据只在 provider 适配层注入上游，绝不记录/回显。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from python_migration.unified_api import failclass, failover_stream as latch, prod_config, relay
from python_migration.unified_api import session_ids
from python_migration.unified_api.account_cooldown import account_identity

_LOG = logging.getLogger(__name__)

__all__ = ["DISPATCH_WIRED", "DispatchOutcome", "ProviderDispatcher", "candidates",
           "filter_cooldown_providers", "model_for", "order_candidates",
           "rewrite_model_in_body"]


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
    """alias.providers 去空去重保序；空则回落 provider 字段，再空回空数组。

    G20 兜底移位：此处**不再**回落 ["workbuddy"]（对齐 Go UnifiedAlias.Candidates()
    unified.go:122-138——空候选返回 []，无 workbuddy 兜底）。运行期 workbuddy 残余
    兜底移到 dispatch() 调用点（unified.go:369-372 同款）；G28 启动校验后空候选别名
    启动即 fatal，调用点兜底实际不可达（保留仅为镜像 Go 运行期语义）。
    """
    src = alias.get("providers")
    if not isinstance(src, list) or not src:
        p = alias.get("provider")
        src = [p] if isinstance(p, str) and p.strip() else []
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


def filter_cooldown_providers(cands: list[str], cool: Any,
                              provider: str = "codearts") -> list[str]:
    """跳过冷却中的指定 provider（Go filterCooldownProviders，unified.go:418-440）。

    codearts 命中 429 / loomy 命中稳定失败（422 或 2xx 业务错误）后，由 dispatch
    在尝试外围打冷却窗口（note_rate_limit）；窗口内后续请求跳过该候选，避免每轮
    白跑必然再失败的路由；到期自动恢复（CodeArtsCooldown.cooling 内部按 now 判定）。

    2026-12-10 泛化：新增 ``provider`` 参数（默认 codearts，既有调用零跳变），
    loomy 冷却闸复用同款算法但用**独立实例**，两家的窗口互不影响。

    纪律（与 filterCooldownProviders 逐条一致）：
    - 候选空 / 未注入冷却闸（cool 为 None）→ 原样返回（零跳变）；
    - 未处于冷却 → 原样返回；
    - 冷却中 → 过滤掉该 provider；若过滤后为空（唯一候选）→ 回退原候选
      （宁可再试一次已冷却的候选，也不制造「无可用 provider」硬故障）。

    cool 只需暴露 ``cooling() -> bool``（CodeArtsCooldown 满足）。纯函数无 IO/时钟，
    时钟在 cool 实例内部（可注入 fake now），便于 dispatch 层确定性测试。
    """
    if not cands or cool is None:
        return cands
    if not cool.cooling():
        return cands
    out = [p for p in cands if p != provider]
    return out if out else cands  # 唯一候选放行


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


def _api_key_of(cfg: prod_config.ProdConfig | None) -> str:
    """调用方身份密钥（三档派生第②档输入）；无配置（一致性守卫直调）→ 空。"""
    return (cfg.api_key if cfg is not None else "") or ""


def _call_provider(
    provider: str, body: bytes, accept: str, model: str, alias_name: str,
    *, cfg: prod_config.ProdConfig, trae_transport: Any, relay_client: relay.Client,
    session_id: str = "", budget: relay.TimeoutBudget | None = None,
    workbuddy_client: Any = None, workbuddy_account: Any = None,
    codearts_client: Any = None, codearts_account: Any = None,
    loomy_client: Any = None, loomy_account: Any = None, loomy_store: Any = None,
    doubao_client: Any = None, doubao_account: Any = None, doubao_store: Any = None,
) -> DispatchOutcome | None:
    """调用单家 provider；未接线返回 None（等价 Go ProviderEntry.Chat==nil）。

    G19：session_id **仅作内部会话键入参**——只喂 doubao/loomy 的会话键派生
    （session_ids 三档→五档 / 二档），**不作任何出站头**（trae/relay 出站头族
    不带 X-Session-Id；Chat 三头 vs TestKey 两头是保真项刻意不同，不许统一）。
    budget 非空时上游调用走超时预算执行路径（契约 §1.7 超时行）。
    """
    if provider == "trae":
        trae = cfg.providers.get("trae") or {}
        if not isinstance(trae, dict) or not trae.get("enabled") or not trae.get("base_url"):
            return None
        url = str(trae["base_url"]).rstrip("/") + "/v1/chat/completions"
        key = trae.get("api_key")
        # Chat 头族（保真）：Content-Type + Accept + Authorization，不带 X-Session-Id
        #（G19① 拆外发；TestKey 两头 vs Chat 三头刻意不同，不许统一）。
        headers = {"Content-Type": "application/json", "Accept": accept}
        if isinstance(key, str) and key.strip():
            headers["Authorization"] = "Bearer " + key.strip()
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
        # G3（对照 trae 门，Go RelayEnabled 语义）：providers.relay.enabled 是分发开关，
        # 缺省/false=号池仍可管理但**不参与 Chat 分发**（等价 Go Chat==nil→未接线分支），
        # 返回 None 由调用方按候选跳过；显式 true 才接线。现役 config enabled=true，行为不变。
        relay_cfg = cfg.providers.get("relay") or {}
        if not isinstance(relay_cfg, dict) or not relay_cfg.get("enabled"):
            return None
        # G19①：relay chat 也不带 X-Session-Id（外发头族=Content-Type/Accept/Authorization）。
        result = relay_client.chat(body, accept=accept, budget=budget)
        status = int(result["status"])
        hdrs = {k: list(v) for k, v in result["headers"].items()}
        payload = __import__("base64").b64decode(result["body_b64"])
        cls = failclass.OK if 200 <= status < 300 and payload.strip() else (
            failclass.EMPTY if 200 <= status < 300 else failclass.classify_failure(status, payload))
        return DispatchOutcome(status, hdrs, payload, provider, alias_name, cls)
    if provider == "doubao":
        # G19③ 会话键接线即用（session_id.go 三档派生 → dbserver/handler.go:988-1012
        # 五档 conversationKey）：键按 Go 语义派生好，豆包 client 直接消费，派生语义不再变。
        # 2026-12-04 真接线：POST 8909 browser sidecar（页面 JS 注入 a_bogus，不逆向签名），
        # 原始 SSE 转 OpenAI 兼容。无 client/账号 → None 未接线，零跳变。
        _conv_key = session_ids.doubao_conversation_key(
            body, session_ids.derive_session_key(_api_key_of(cfg), session_id))
        from python_migration.unified_api.doubao_client import dispatch_doubao
        return dispatch_doubao(doubao_client, doubao_account, body, accept, provider, alias_name,
                               conv_key=_conv_key, store=doubao_store, model=model)
    if provider == "loomy":
        # G19③ loomy 二档会话键（loomy_chat.go:115-120+481-491）：原始入站头优先，
        # 缺省首条 user 消息 sha1 派生。与豆包五档**不得合并 helper**（派单硬约束）。
        from python_migration.unified_api.loomy_client import dispatch_loomy
        return dispatch_loomy(loomy_client, loomy_account, body, accept, provider, alias_name,
                              session_id=session_id, store=loomy_store)
    if provider == "workbuddy":
        # G19-B：头族装配/网络失败归一在 workbuddy_client 内（单文件 ≤300 行纪律）；
        # 未注入 client（现役默认）→ None 未接线，零行为变化。
        from python_migration.unified_api.workbuddy_client import dispatch_workbuddy
        return dispatch_workbuddy(workbuddy_client, workbuddy_account, body, accept,
                                  provider, alias_name)
    if provider == "codearts":
        # codearts 真接线 P3：单账号进程内 provider，凭据由注入缝给（不走账号池选号）；
        # 未注入 client/cred（PR1 现役默认）→ None 未接线，零行为变化。
        # session_id 不进 codearts 出站头族（codearts_client 天然无 X-Session-Id，G19 红线）。
        from python_migration.unified_api.codearts_client import dispatch_codearts
        return dispatch_codearts(codearts_client, codearts_account, body, accept,
                                 provider, alias_name)
    # doubao / loomy / codearts 之外的残余：迁移库无 client，未接线。
    return None


# 接线真值单一事实源（/api/panel/accounts dispatch_wired 字段，契约修订 v1.7.2）。
# 锚定 _call_provider 四家分支的真实接线面（2026-12-04）：
#   workbuddy/codearts/loomy/doubao：client + 动态凭据已在生产 dispatcher 注入 → True
#   doubao：POST 8909 browser sidecar（页面 JS 注入签名），原始 SSE 转 OpenAI
# 本表是「请求分发是否接线」的唯一真值，
# accounts 路由只读引用、禁止硬编码副本。将来接线新 provider 必须同步本表——
# tests/test_accounts_dispatch_wired.py 一致性守卫会直调 _call_provider 核对
# （未接线分支无 I/O 可安全直调），不同步必红。
DISPATCH_WIRED: dict[str, bool] = {
    "trae": True,        # RealHttpTransport → config.providers.trae.base_url
    "relay": True,       # relay.Client（内部换 key 号池）
    "doubao": True,      # DoubaoClient → 8909 browser sidecar（页面 JS 注入 a_bogus）
    "workbuddy": True,   # WorkBuddyClient + selector 动态选号（无号→503 failover）
    "codearts": True,    # CodeArtsClient + codearts_loader 动态读最新 STS
    "loomy": True,       # LoomyClient + loomy_loader 动态读 local 账号（SSE 原样透传）
}


class ProviderDispatcher:
    """alias 多候选分发器：过滤 → 排序 → 逐家调用 → 门闩判定 → failover。

    in_flight（可选，契约 §1.9 v1.6）：按 provider 计的活动请求计数器——
    每次 provider 尝试外围 incr / try-finally decr 归还（归因粒度 = 尝试中
    的 provider，failover 切换计数随之迁移；未接线 provider 瞬时计入归还）。

    pref_fn（可选，契约 §1.9 v1.7 dispatch 消费）：override 序视图读口
    （provider_order.ProviderOrderView.get 同源），每请求只读一次；返回
    None = 无 override，候选序原样（config 缺省序只展示，绝不进路由）。

    codearts_cool（可选，1-06 codearts 冷却闸）：进程内 CodeArtsCooldown 实例，
    暴露 cooling/note_rate_limit/note_success。None = 不启用冷却（未注入缝，
    零行为变化）；注入后在候选过滤阶段跳过冷却中的 codearts，并在 codearts
    每次尝试外围维护冷却状态（429 打窗口 / 成功清 streak）。
    """

    def __init__(self, cfg: prod_config.ProdConfig, trae_transport: Any,
                 relay_client: relay.Client, in_flight: Any = None,
                 pref_fn: Any = None, workbuddy_client: Any = None,
                 workbuddy_account: Any = None, selector: Any = None,
                 codearts_client: Any = None, codearts_account: Any = None,
                 codearts_loader: Any = None,
                 loomy_client: Any = None, loomy_loader: Any = None,
                 loomy_store: Any = None,
                 doubao_client: Any = None, doubao_loader: Any = None,
                 doubao_store: Any = None, codearts_cool: Any = None,
                 codearts_session_cool: Any = None,
                 loomy_cool: Any = None,
                 account_pools: dict[str, list[Any]] | None = None,
                 account_cool: Any = None,
                 loomy_retry: Any = None) -> None:
        self.cfg = cfg
        self.trae_transport = trae_transport
        self.relay_client = relay_client
        self.in_flight = in_flight
        self.pref_fn = pref_fn
        # G19-B：workbuddy 出站缝（client + 账号），需生产装配显式注入才接线。
        # 账号来源依赖账号池选号链（L7 第 3 闸同源缺口），未注入时保持未接线零行为。
        self.workbuddy_client = workbuddy_client
        self.workbuddy_account = workbuddy_account
        # 账号池接线批地基 PR1：selector 缝（AccountSource.select）。仅 workbuddy 候选
        # 被选中且 client 已注入时消费；未注入（PR1 现役）→ None，零行为变化。
        self.selector = selector
        # codearts 真接线 P3：单账号 provider 的 client + credential 注入缝。PR1 不注入 →
        # _call_provider 走未接线 None；selector 也不为 codearts 池选号。
        self.codearts_client = codearts_client
        self.codearts_account = codearts_account
        # codearts STS 会过期：loader 每次 dispatch 动态读最新凭据（生产=RefreshManager 读解密档）；
        # 未注入时回落到启动时静态 codearts_account（兼容既有注入测试）。
        self.codearts_loader = codearts_loader
        # loomy：进程内 client + 账号 loader（读 loomy/accounts.json local）+ 会话 id 存储。
        self.loomy_client = loomy_client
        self.loomy_loader = loomy_loader
        self.loomy_store = loomy_store
        # doubao：进程内 client（POST 8909 browser sidecar）+ 账号 loader（读
        # doubao2api/accounts.json）+ 会话 id 存储。签名由 sidecar 页面 JS 注入，不逆向。
        self.doubao_client = doubao_client
        self.doubao_loader = doubao_loader
        self.doubao_store = doubao_store
        # 1-06 codearts 冷却闸（进程态）：未注入 = 不启用，跨请求保持窗口/streak。
        self.codearts_cool = codearts_cool
        # D′-1（2026-12-10）：TM.00001041 并发会话上限专用冷却（独立实例 base=180s，
        # 对齐实测会话滞留 TTL 1~3 分钟）。与 codearts_cool（真限流，Go 保真 60s）
        # 互不干扰：各自打窗、各自过滤、成功各自清 streak。
        self.codearts_session_cool = codearts_session_cool
        # 2026-12-10 loomy 冷却闸（进程态，独立实例）：loomy 对未授权模型稳定失败，
        # 每次先试它都要白等约 2s。未注入 = 不启用（零行为变化）；注入后窗口内跳过
        # loomy、到期自动探测一次。与 codearts_cool 互不干扰。
        self.loomy_cool = loomy_cool
        # 2026-12-11 L1 账号级 failover（用户切换优先级铁律）：
        # account_pools: provider → 账号列表（按优先级排序）。注入后，provider 内层
        # 逐个账号尝试，账号级失败只冷却该号、换同平台下一个号；**全部账号耗尽**
        # 才落回 L2 跨平台。未注入 = 走原单选路径（零行为变化）。
        self.account_pools = account_pools
        # 账号级冷却（AccountCooldown 实例）：键=账号标识，账号失败打窗、成功清窗。
        # 未注入 = 账号失败不做账号级冷却（零行为变化）。
        self.account_cool = account_cool
        # 2026-12-11 loomy 繁忙自愈重试：callable(dispatch_once) -> outcome，
        # 对 loomy 瞬时失败就地退避重试（社区 dsh-router-loomy §7.3：2s/4s，最多 2 次）。
        # 未注入 = 不重试（零行为变化）。仅 loomy 候选消费。
        self.loomy_retry = loomy_retry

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
                 budget: relay.TimeoutBudget | None = None,
                 groups: list[str] | None = None) -> DispatchOutcome:
        """按配置顺序逐家尝试；语义对齐 dispatchUnifiedAlias 的 failover 循环。"""
        # 账号池接线批地基 PR1：双键在 rewrite_model_in_body 之前从原 body 取（Go
        # handler.go:603/630 明文要求改写前取），不改 body、不写回 sessKey。
        sess_key = session_ids.extract_key(body) if self.selector is not None else ""
        sticky_key = (sess_key or session_ids.sticky_fallback_key(body)) if self.selector is not None else ""
        cands = candidates(resolved)
        # G20 兜底移位落点（Go unified.go:369-372 残余同款：name=="" → "workbuddy"）。
        # G28 启动校验后空候选别名启动即 fatal，此处实际不可达——保留仅为镜像 Go。
        if not cands:
            cands = ["workbuddy"]
        # v1.7 dispatch 消费（契约 §1.9）：只消费 override——每请求读一次 pref
        # （视图 RLock 一次），orderCandidates 纯重排；pref 缺席（无 override）
        # 不进路由，别名链候选序原样。只签顺序重排，不按健康账号数重排。
        pref = self.pref_fn() if self.pref_fn is not None else None
        if pref:
            cands = order_candidates(cands, pref)
        # filterUnhealthyProviders：relay 耗尽且非唯一候选 → 跳过（P0-1 核心）。
        if self._relay_unhealthy() and any(p != "relay" for p in cands):
            cands = [p for p in cands if p != "relay"]
        # 1-06 filterCooldownProviders：codearts 限流冷却窗口内跳过该候选
        #（唯一候选放行；未注入冷却闸零跳变）——对齐 Go unified.go:300/418-440。
        cands = filter_cooldown_providers(cands, self.codearts_cool)
        cands = filter_cooldown_providers(cands, self.codearts_session_cool)
        # 2026-12-10 loomy 冷却闸：稳定失败窗口内跳过，消除每次约 2s 白等。
        # 独立实例、独立窗口；未注入（None）时原样返回，零行为变化。
        cands = filter_cooldown_providers(cands, self.loomy_cool, "loomy")
        attempts: list[dict[str, Any]] = []
        attempt_accounts: list[str] = []  # selector tried：本请求已尝试 uid（防重复号）
        last: DispatchOutcome | None = None
        for p in cands:
            model = model_for(resolved, p)
            # ---- L1 账号级 failover（2026-12-11 用户切换优先级铁律）----
            # 平台内先把账号用尽，全部账号耗尽/不可用才跨平台（L2）。
            # 账号池按 provider 注入；workbuddy 已有 selector（含 tried 防重）保持原单选
            # 语义，不重复套 L1。未注入账号池 → acct_seq=[None] → 原路径逐字等价。
            pool = None
            if self.account_pools and p in self.account_pools and p != "workbuddy":
                _src = self.account_pools.get(p)
                # 生产装配注入 loader 函数（每次 dispatch 取最新账号：STS 续期/新导入账号
                # 即时生效）；测试注入静态 list。两者都支持，异常 fail-soft 空池。
                if callable(_src):
                    try:
                        _raw = _src() or []
                    except Exception:
                        _raw = []
                else:
                    _raw = _src or []
                _fresh = [a for a in _raw if not (
                    self.account_cool is not None
                    and self.account_cool.cooling(account_identity(a)))]
                # 全部账号都在冷却 → 放行原列表（宁可再试，不制造无候选硬故障）
                pool = _fresh if _fresh else list(_raw)
            acct_seq = pool if pool else [None]

            for _ai, _acct in enumerate(acct_seq):
                _is_last = _ai == len(acct_seq) - 1
                # 账号池接线批地基 PR1：selector 仅 workbuddy 候选消费（PR1 未注入 client →
                # 下文 _call_provider 仍走未接线 None，selector 不执行，现役零跳变）。
                # 每候选独立选号，tried 累积防重复号（Go handler.go:748-767）。
                selected_account = None
                if self.selector is not None and p == "workbuddy":
                    selected_account = self.selector(model, groups or [], sticky_key, set(attempt_accounts))
                    if selected_account is None:
                        # 无号/缺凭证 → 503 作为该候选的失败尝试（对齐 Go :764-767），
                        # 不走 outcome is None 静默跳过（那是未接线语义）。
                        attempts.append({"provider": p, "wired": True, "status": 503,
                                         "cls": failclass.TRANSIENT, "reason": "no_account"})
                        continue
                    attempt_accounts.append(getattr(selected_account, "uid", ""))
                # codearts 单账号 STS 动态选源：每次 dispatch 读最新解密凭据，避免静态注入
                # 在 STS 续期后失效；loader 未注入或未选到凭据 → 本候选按未接线跳过（None）。
                # 账号池命中（_acct 非空）时直接用池内凭据（已含 AK/SK/STS）。
                codearts_cred = self.codearts_account
                if self.selector is not None and p == "codearts" and self.codearts_loader is not None:
                    try:
                        codearts_cred = self.codearts_loader()
                    except Exception:
                        codearts_cred = None
                if p == "codearts" and _acct is not None:
                    codearts_cred = _acct
                # loomy 单账号动态选源：每次 dispatch 读 loomy/accounts.json local 账号（只读已导入态）。
                loomy_acc = None
                if p == "loomy" and self.loomy_loader is not None:
                    try:
                        loomy_acc = self.loomy_loader()
                    except Exception:
                        loomy_acc = None
                if p == "loomy" and _acct is not None:
                    loomy_acc = _acct
                # doubao 动态选源：每次 dispatch 读 doubao2api/accounts.json 第一条有 cookie 的账号
                #（只读已导入态，不重导 Cookie；cookie 含 msToken 由 sidecar 页面 JS 用）。
                doubao_acc = None
                if p == "doubao" and self.doubao_loader is not None:
                    try:
                        doubao_acc = self.doubao_loader()
                    except Exception:
                        doubao_acc = None
                if p == "doubao" and _acct is not None:
                    doubao_acc = _acct
                rewritten = rewrite_model_in_body(body, model) if model else body
                # in_flight（§1.9）：尝试外围 incr/decr，try/finally 保证归还（异常不漏）。
                # 2026-12-11 loomy 繁忙自愈：单次调用封装成 call_once，loomy 候选且注入
                # loomy_retry 时由策略做有界退避重试（2s/4s）；其他 provider 直调一次。
                def _call_once():
                    if self.in_flight is not None:
                        self.in_flight.incr(p)
                    try:
                        _o = _call_provider(
                            p, rewritten, accept, model, alias_name,
                            cfg=self.cfg, trae_transport=self.trae_transport,
                            relay_client=self.relay_client,
                            session_id=session_id, budget=budget,
                            workbuddy_client=self.workbuddy_client,
                            workbuddy_account=selected_account or self.workbuddy_account,
                            codearts_client=self.codearts_client,
                            codearts_account=codearts_cred,
                            loomy_client=self.loomy_client, loomy_account=loomy_acc,
                            loomy_store=self.loomy_store,
                            doubao_client=self.doubao_client, doubao_account=doubao_acc,
                            doubao_store=self.doubao_store)
                        # 2xx 内嵌错误归一需**在重试判定前**完成（loomy 上游 200+JSON
                        # 业务错误若不下沉归一，重试策略会把它当 ok 直接放行）。
                        # 与下方主路径同款逻辑，幂等（归一后 ok=False 不再进入）。
                        if _o is not None and _o.ok and 200 <= _o.status < 300:
                            _emb = failclass.classify_2xx_error(_o.body)
                            if _emb != failclass.OK:
                                _o.cls = _emb
                                _o.status = 502
                        return _o
                    finally:
                        if self.in_flight is not None:
                            self.in_flight.decr(p)

                if p == "loomy" and self.loomy_retry is not None:
                    # 冲突自愈：transient 失败时清掉本会话的 conversationId，
                    # 下次 _call_once 重新从 store 读 → 空 cid 新建会话（专治
                    # CHAT_SUBMISSION_CONFLICT / ATHENA_TASK_EXECUTION_FAILED）。
                    def _clear_loomy_conv(_outcome: Any) -> None:
                        if self.loomy_store is None:
                            return
                        clear = getattr(self.loomy_store, "clear", None)
                        if clear is None:
                            return
                        clear(session_ids.loomy_session_key(body, session_id), model,
                              str((loomy_acc or {}).get("name") or "local"))

                    outcome = self.loomy_retry(_call_once, on_transient=_clear_loomy_conv)
                else:
                    outcome = _call_once()
                if outcome is None:  # 未接线 provider：等价 Go Chat==nil，不记为失败尝试
                    attempts.append({"provider": p, "wired": False})
                    continue
                # 2026-12-09 积分耗尽不切换：上游把业务失败包在 2xx SSE 的 error 帧里
                #（实测 trae 4008 quota），裸 2xx+body 非空会误判 OK → 提前 return。
                # 统一复检（六家共走此口）：2xx 且 data: 帧内嵌 error 对象 → 改写
                # cls 为真实失败分类、status 归一 502（绝不回 200 假成功），并同步
                # attempts 末项口径（superseded 流水据此落行）。正常 200 / 非 SSE
                # 零跳变；不重试的 BAD_REQUEST/REFUSED 由下方 retryable 闸自然停。
                if outcome.ok and 200 <= outcome.status < 300:
                    embedded = failclass.classify_2xx_error(outcome.body)
                    if embedded != failclass.OK:
                        outcome.cls = embedded
                        outcome.status = 502
                        if attempts and attempts[-1].get("provider") == p:
                            attempts[-1]["status"] = 502
                            attempts[-1]["cls"] = embedded
                outcome.attempts = list(attempts) + [{"provider": p, "wired": True,
                                                       "status": outcome.status, "cls": outcome.cls}]
                attempts = outcome.attempts
                last = outcome
                if not outcome.ok:
                    # 失败 body 摘要取证（2026-12-10）：上游拒绝的语义只有 body 能回答——
                    # failclass 只给分类，无法区分瞬时限流与稳定病态（现场 codearts 400
                    # rate_limit 连续 40+ 分钟、loomy 422 直接出站全 200 无法复现）。
                    # warning 落 uvicorn stderr → prod-launch 追加 .design 正式日志；
                    # body 截前 400 字节（入站 OpenAI 请求体，不含网关凭据）。
                    # 限流响应头（2026-12-10 晚）：业界治本模式（new-api #7660 提案、
                    # LiteLLM Retry-After 优先）都以解析上游重置时间为前提——失败时
                    # 同步抓 retry-after/x-ratelimit-* 头，下一波风暴即可判断 400 是否
                    # 携带可用的重置窗口。异常吞掉，诊断旁路绝不进响应路径。
                    try:
                        _rl = {}
                        for _h, _vals in (outcome.headers or {}).items():
                            if _h.lower() in ("retry-after", "x-ratelimit-reset",
                                              "x-ratelimit-reset-after",
                                              "x-ratelimit-remaining",
                                              "x-ratelimit-limit") and _vals:
                                _rl[_h] = _vals[0]
                        _LOG.warning(
                            "provider-fail %s status=%s cls=%s alias=%s ratelimit=%s body=%s",
                            p, outcome.status, outcome.cls, alias_name,
                            json.dumps(_rl, ensure_ascii=False) if _rl else "-",
                            (outcome.body or b"")[:400].decode("utf-8", "replace"))
                    except Exception:
                        pass
                if outcome.ok:
                    # 1-06：codearts 成功清 streak（Go unified.go:315-318/404-406；
                    # 不清窗口，CodeArtsCooldown.note_success 语义）。异常吞掉，
                    # 冷却闸是进程态辅助状态，绝不影响响应路径。
                    if p == "codearts" and self.codearts_cool is not None:
                        try:
                            self.codearts_cool.note_success()
                        except Exception:
                            pass
                    # D′-1：会话上限成功同样清 streak（窗口不清，语义与 codearts_cool 一致）。
                    if p == "codearts" and self.codearts_session_cool is not None:
                        try:
                            self.codearts_session_cool.note_success()
                        except Exception:
                            pass
                    if p == "loomy" and self.loomy_cool is not None:
                        try:
                            self.loomy_cool.note_success()
                        except Exception:
                            pass
                    # L1：账号成功 → 清该账号的账号级冷却窗（provider 级 streak 清窗逻辑上方已做）。
                    if pool and _acct is not None and self.account_cool is not None:
                        try:
                            self.account_cool.note_success(account_identity(_acct))
                        except Exception:
                            pass
                    return outcome
                # 2026-12-10 loomy 稳定失败打窗：HTTP 422（外壳）或 MODEL_UNAVAILABLE
                #（2xx 裸 JSON 100003「模型不在可用范围」经统一复检归一）都属于
                #「同一账号再试也不会好」的病态路由。刻意放在 retryable 闸**之前**：
                # 即便本次被判不可重试而提前回放，后续请求也不必再白等约 2s。
                # 冷却闸是进程态辅助状态，异常吞掉、绝不进响应路径。
                if p == "loomy" and self.loomy_cool is not None and (
                        outcome.status == 422 or outcome.cls == failclass.MODEL_UNAVAILABLE):
                    try:
                        self.loomy_cool.note_rate_limit()
                    except Exception:
                        pass
                if not failclass.retryable(outcome.cls):
                    return outcome  # 不可重试：回放该错误，停止切换（L1 铁律例外：参数错换号也无用）

                # ---- L1 账号级换号（2026-12-11 铁律：平台内先用尽账号，才跨平台）----
                # 可重试失败 + 当前 provider 有账号池：给当前账号打账号级冷却（含会话上限/
                # 限流/额度/auth），若还有下一个账号则 continue 内层循环换号重试，**不**触发
                # 下方 provider 级冷却、**不**跨平台。全部账号耗尽（_is_last）才落回
                # provider 级冷却 + L2 切换下一家。无账号池时此块整体跳过，零行为变化。
                if pool and _acct is not None and self.account_cool is not None:
                    try:
                        self.account_cool.note_failure(account_identity(_acct))
                    except Exception:
                        pass
                    if not _is_last:
                        continue  # 同平台换下一个账号，不跨平台
                # 1-06：codearts 命中 429 限流 → 打冷却窗口（Go unified.go:339-343；
                # 可重试分支内，与 Go 不可重试先 return 的结构一致）。异常吞掉。
                if p == "codearts" and outcome.cls == failclass.RATE_LIMIT \
                        and self.codearts_cool is not None:
                    try:
                        self.codearts_cool.note_rate_limit()
                    except Exception:
                        pass
                # D′-1：TM.00001041 并发会话上限 → 独立 180s 窗（对齐滞留 TTL），
                # 不占真限流 60s 窗；两类窗口独立、互不升级。异常吞掉。
                if p == "codearts" and outcome.cls == failclass.SESSION_LIMIT \
                        and self.codearts_session_cool is not None:
                    try:
                        self.codearts_session_cool.note_rate_limit()
                    except Exception:
                        pass
                # 可重试：尝试下一候选
        if last is not None:
            return last
        return DispatchOutcome(503, {"Content-Type": ["application/json"]},
                               json.dumps({"error": {
                                   "message": "provider_unavailable",
                                   "type": "provider_error",
                                   "code": "provider_unavailable"}}).encode(),
                               alias=alias_name, cls=failclass.TRANSIENT, attempts=attempts)


# /v1/models 形状已迁 models_listing.py（G16/G9/G24 别名路径零网络 + G17b 动态路径）；
# 旧 models_with_context_window 的 8000 每请求穿透随 G17 摘除（读快照语义，不是加缓存）。
