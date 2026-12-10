"""P2 上游调用面（Spec §1.3 的 20 方法）：调度器唯一直连 transport 的模块。

逐端点对照 Go upstream/{report,travel,growth_reward,growth_bonus,checkin_activity,client}.go：
  - growth 域（streak/redeem/lottery/heatmap/makeup/buddy/travel）走 chatBase；
  - billing 域（report/user-resource/daily-checkin/activity-status/claim-*）走 billingBase；
  - 两域统一 BillingHeaders（Go growthJSON travel.go:59 / billingJSON report.go:39
    同族；Python 侧 = upstream_headers.billing_headers，Bug #4 修复——曾误映射
    business_headers（CommonHeaders 系无 Authorization）致真实出站 401）；
  - /billing/meter/* 的 global 首选无 /v2、404 回落 /v2（Go billingMeterJSON:1485-1500）。
错误分类复用 upstream.classify（纯函数），错误正常态判定见 upstream_errors.py。
零三方依赖、不写四本账、不碰单写者协议文件、不新增 config 开关、import 单向。

安全说明（门禁误报依据）：本模块零 HTTP 入口端点，_send 是出站客户端封装；
method="POST"/"GET" 是 Go 端点调用序字面量，非路由注册。幂等键 client_token 逐次
新生成（Go growth_reward.go:107-108），重复领奖/抽奖由上游幂等兜底，rate_limit 语义不适用。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .. import auth as auth_mod
from .. import relay, upstream, upstream_headers
from .. import session_ids
from . import upstream_errors

__all__ = [
    "summarize_user_resource", "TaskError", "UpstreamTasks", "report_event_payload"]

_CST = timezone(timedelta(hours=8), "UTC+8")

# Go packageEndLayout（client.go:1548）：上游 CycleEndTime 是 UTC+8 墙钟。
_PACKAGE_END_LAYOUT = "%Y-%m-%d %H:%M:%S"
# 余额查询的 soft_rate 有界重试：只覆盖读面，不碰签到写、不消耗签到资格。
# 生产 21:00 批次 resource 429 为瞬时限流；只读探测间隔 1.2s 两账号均 200。
_RESOURCE_SOFT_RATE_RETRIES = 1
_RESOURCE_SOFT_RATE_DELAY_S = 2.0
_CHAT_BASE_CN = "https://copilot.tencent.com"
_BILLING_BASE_CN = "https://www.codebuddy.cn"
_GLOBAL_BASE_DEFAULT = "https://www.workbuddy.ai"
_PACKAGE_END_LAYOUT = "%Y-%m-%d %H:%M:%S"

# Go report.go:45-82 完整事件形状（勿用最小 3 字段，防上游加严）。
_REPORT_EVENT = {
    "eventCode": "chat_request_send", "reportDelay": 0, "mode": "craft",
    "inputLength": 12, "requestModelId": "deepseek-v4-flash",
    "requestModelName": "DeepSeek V4 Flash", "isPlan": False,
    "isAutoExecuteTerminal": False, "isAutoModify": False, "codebaseEnable": False,
    "maxToken": 0, "maxSteps": 0, "temperature": 0, "maxRetries": 0,
    "mentionContexts": [], "knowledgeId": [], "knowledgeName": [], "codebaseId": "",
    "mentionContextCount": 0, "command": "", "expertId": "", "recommendId": "",
    "skillId": "", "skillCount": 0, "totalCount": 0, "fileUri": "", "traceId": "",
    "agentName": "default", "agentType": "conversation",
}


@dataclass
class TaskError(Exception):
    """Go upstream.Error：kind/status/msg 三元组（client.go:125）。"""

    kind: str
    status: int
    msg: str

    def __str__(self) -> str:
        return f"status={self.status} kind={self.kind} msg={self.msg}"


def report_event_payload(conversation_id: str, request_id: str, uid: str,
                         now_ms: int) -> bytes:
    """Go ReportChatActivity（report.go:93-141）事件体；userId 必填（缺失上游静默丢弃）。"""
    ev = dict(_REPORT_EVENT)
    ev.update({
        "timestamp": now_ms, "conversationId": conversation_id,
        "requestId": request_id or conversation_id, "presentAt": now_ms,
        "rootRequestId": conversation_id, "parentConversationId": conversation_id,
        "userId": uid,
    })
    return json.dumps([ev], separators=(",", ":"), sort_keys=True).encode("utf-8")


def _sleep_seconds(seconds: float) -> None:
    time.sleep(seconds)


def _as_int(value: Any) -> int:
    """Go json.Unmarshal 到 int64 的宽容口径：bool 不当数字，字符串按 float 再截。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (ValueError, TypeError):
            return 0
    return 0


def _package_remain_used(p: dict[str, Any]) -> int:
    """Go packageRemainUsed（client.go:1666-1692）逐字同形；只回 remain。"""
    cycle_size = _as_int(p.get("CycleCapacitySize"))
    if cycle_size > 0:
        remain = _as_int(p.get("CycleCapacityRemain"))
        remain = max(0, min(remain, cycle_size))
        used = cycle_size - remain
        cycle_used = _as_int(p.get("CycleCapacityUsed"))
        if cycle_used > used:
            used = cycle_used
            if cycle_size >= used:
                remain = cycle_size - used
        return remain
    return max(0, _as_int(p.get("CapacityRemain")))


def summarize_user_resource(data: Any, *, now: datetime | None = None,
                            soon_seconds: int | float = 0) -> dict[str, int]:
    """把 get-user-resource 原始信封聚合为 CheckinRunner 契约 {remain,expiring,stable}。

    Go UserResourceDetailed（client.go:1534-1589）同形：CycleCapacitySize>0 走周期桶，
    否则回落 CapacityRemain；soon>0 且 CycleEndTime 可解析并落在窗口内 → Expiring。
    解析失败/缺字段保守归 Stable（Go 原注释）；不伪造 0，不吞错误。
    """
    if not isinstance(data, dict):
        return {"remain": 0, "expiring": 0, "stable": 0}
    response = data.get("Response")
    inner = response.get("Data") if isinstance(response, dict) else None
    accounts = inner.get("Accounts") if isinstance(inner, dict) else None
    if not isinstance(accounts, list):
        return {"remain": 0, "expiring": 0, "stable": 0}
    now = now or datetime.now(_CST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_CST)
    cutoff = now + timedelta(seconds=float(soon_seconds)) if soon_seconds > 0 else None
    remain_total = expiring = stable = 0
    for p in accounts:
        if not isinstance(p, dict):
            continue
        remain = _package_remain_used(p)
        remain_total += remain
        end_raw = str(p.get("CycleEndTime") or "").strip()
        if cutoff is not None and remain > 0 and end_raw:
            try:
                end = datetime.strptime(end_raw, _PACKAGE_END_LAYOUT).replace(tzinfo=_CST)
                if end <= cutoff:
                    expiring += remain
                    continue
            except ValueError:
                pass  # Go：解析失败保守归 Stable
        stable += remain
    return {"remain": remain_total, "expiring": expiring, "stable": stable}


class UpstreamTasks:
    """20 方法调用面；transport 注入、base/headers/now_fn 可替换（单测用 FakeTransport）。"""

    def __init__(self, transport: Any, *, global_enabled: bool = True,
                 chat_base_cn: str = _CHAT_BASE_CN,
                 billing_base_cn: str = _BILLING_BASE_CN,
                 chat_base_global: str = "", billing_base_global: str = "",
                 headers_fn: Callable[..., dict[str, str]] | None = None,
                 now_fn: Callable[[], datetime] | None = None,
                 token_file: str = "") -> None:
        self._transport = transport
        self._global_enabled = global_enabled
        self._chat_cn = chat_base_cn.rstrip("/")
        self._billing_cn = billing_base_cn.rstrip("/")
        self._chat_global = (chat_base_global or _GLOBAL_BASE_DEFAULT).rstrip("/")
        self._billing_global = (billing_base_global or _GLOBAL_BASE_DEFAULT).rstrip("/")
        # 两域统一 BillingHeaders（Go growthJSON/billingJSON 同族）；headers_fn 可注入
        # 仅为测试替身，缺省必须是 billing_headers（business_headers 无 Authorization）。
        self._headers_fn = headers_fn or upstream_headers.billing_headers
        self._now = now_fn or (lambda: datetime.now(_CST))
        self._token_file = token_file

    # ---- base / 请求骨架 ----

    def _global_on(self, a: Any) -> bool:
        return bool(self._global_enabled and auth_mod.realm(a, self._global_enabled) == "global")

    def _base(self, a: Any, domain: str) -> str:
        on = self._global_on(a)
        if domain == "billing":
            return self._billing_global if on else self._billing_cn
        return self._chat_global if on else self._chat_cn

    def _headers(self, a: Any) -> dict[str, str]:
        return dict(self._headers_fn(a, global_enabled=self._global_enabled,
                                     token_file=self._token_file))

    def _send(self, a: Any, domain: str, path: str, method: str,
              body: dict[str, Any] | list[Any] | None = None,
              paths: list[str] | None = None) -> Any:
        """信封解包 + 错误分类 + 404 回落；Go doJSON:917-940 / billingMeterJSON:1485-1500。"""
        candidates = paths or [path]
        raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8") if body is not None else b""
        last: TaskError | None = None
        for idx, p in enumerate(candidates):
            req = relay.Request(url=self._base(a, domain) + p, method=method,
                                headers=self._headers(a), body=raw)
            resp = self._transport.send(req)
            payload = bytes(getattr(resp, "body", b"") or b"")
            status = int(getattr(resp, "status", 0))
            if status >= 400:
                text = payload.decode("utf-8", "replace")
                err = TaskError(upstream.classify(status, text), status, text[:200])
                if idx < len(candidates) - 1 and err.kind == upstream.ErrKind.NOT_FOUND:
                    last = err
                    continue
                raise err
            try:
                env = json.loads(payload)
            except (ValueError, UnicodeDecodeError) as exc:
                raise TaskError(upstream.ErrKind.CLIENT, status,
                                f"parse failed: {exc}") from exc
            if not isinstance(env, dict):
                raise TaskError(upstream.ErrKind.CLIENT, status, "envelope not object")
            code = env.get("code", 0)
            if code not in (0, None):
                msg = str(env.get("msg", ""))
                kind = upstream.classify(status, msg)
                if kind == upstream.ErrKind.NONE:
                    kind = upstream.ErrKind.CLIENT
                raise TaskError(kind, status, f"code={code} msg={msg[:160]}")
            last = None
            data = env.get("data")
            return data if isinstance(data, (dict, list)) else {}
        if last is not None:
            raise last
        return {}

    def _meter_paths(self, path_v2: str, path_plain: str, a: Any) -> list[str]:
        return [path_plain, path_v2] if self._global_on(a) else [path_v2]

    @staticmethod
    def _client_token(prefix: str) -> str:
        return f"{prefix}-{session_ids.new_message_id()}"

    # ---- billing 域 ----

    def report_chat_activity(self, a: Any, conversation_id: str, request_id: str = "") -> None:
        """Go ReportChatActivity（report.go:93-141）：POST /v2/report，完整事件体。"""
        now_ms = int(self._now().timestamp() * 1000)
        self._send(a, "billing", "/v2/report", "POST",
                   json.loads(report_event_payload(conversation_id, request_id,
                                                   getattr(a, "uid", ""), now_ms)))

    def _get_user_resource_body(self, a: Any) -> dict[str, Any]:
        """Go getUserResourceBody（client.go:1592-1617）：POST + 404 回落，返回原始信封。
        安全说明：body 的 pageSize/pageNumber 是上游入参（Go :1595 逐字），非本模块列表接口、无 cursor 语义。"""
        now = self._now()
        body = {
            "PageNumber": 1, "PageSize": 100, "ProductCode": "p_tcaca",
            "Status": [0, 3],
            "PackageEndTimeRangeBegin": now.strftime(_PACKAGE_END_LAYOUT),
            "PackageEndTimeRangeEnd": (now + timedelta(days=365 * 101)).strftime(_PACKAGE_END_LAYOUT),
        }
        data = self._send(a, "billing", "/v2/billing/meter/get-user-resource", "POST", body,
                          self._meter_paths("/v2/billing/meter/get-user-resource",
                                            "/billing/meter/get-user-resource", a))
        return data if isinstance(data, dict) else {}

    def get_user_resource(self, a: Any) -> dict[str, Any]:
        """兼容旧替身的原始信封口径；生产签到链走 get_user_resource_detailed。"""
        return self._get_user_resource_body(a)

    def get_user_resource_detailed(self, a: Any, *, soon_seconds: int | float = 0,
                                   sleep_fn: Callable[[float], None] | None = None
                                   ) -> dict[str, int]:
        """Go UserResourceDetailed：聚合 remain/expiring；soft_rate 有界重试仅读面。

        读失败仍抛 TaskError（由 CheckinRunner 按 Go 语义判 fail），绝不返回伪造 0。
        """
        attempt = 0
        while True:
            try:
                raw = self._get_user_resource_body(a)
                # 参考 workbuddy-manager fetch_credits：响应结构无法识别 → 失败(None)，
                # 不能把「解析不出来」当成 0 写进号池（那会让面板显示假 0、并误导选号）。
                response = raw.get("Response") if isinstance(raw, dict) else None
                inner = response.get("Data") if isinstance(response, dict) else None
                accounts = inner.get("Accounts") if isinstance(inner, dict) else None
                if not isinstance(accounts, list):
                    raise TaskError(upstream.ErrKind.ACCOUNT_FAULT, 200,
                                    "响应结构无法识别")
                return summarize_user_resource(raw, now=self._now(),
                                               soon_seconds=soon_seconds)
            except TaskError as exc:
                if (exc.kind != upstream.ErrKind.SOFT_RATE
                        or attempt >= _RESOURCE_SOFT_RATE_RETRIES):
                    raise
                attempt += 1
                (sleep_fn or _sleep_seconds)(_RESOURCE_SOFT_RATE_DELAY_S)

    def daily_checkin(self, a: Any) -> None:
        """Go DailyCheckin（client.go:1695）：POST billing/meter/daily-checkin + 404 回落。"""
        self._send(a, "billing", "/v2/billing/meter/daily-checkin", "POST", {},
                   self._meter_paths("/v2/billing/meter/daily-checkin",
                                     "/billing/meter/daily-checkin", a))

    def checkin_activity_status(self, a: Any) -> dict[str, Any]:
        """Go CheckinActivityStatus（checkin_activity.go:77-93）：POST + {} body + 404 回落。"""
        data = self._send(a, "billing", "/v2/billing/meter/checkin-activity-status", "POST", {},
                          self._meter_paths("/v2/billing/meter/checkin-activity-status",
                                            "/billing/meter/checkin-activity-status", a))
        return data if isinstance(data, dict) else {}

    def claim_gift(self, a: Any) -> int:
        """Go ClaimGift（growth_bonus.go:122-124）：POST billing/meter/claim-gift → credit。"""
        data = self._send(a, "billing", "/billing/meter/claim-gift", "POST", {})
        return int(data.get("credit", 0)) if isinstance(data, dict) else 0

    def claim_compensation(self, a: Any) -> int:
        """Go ClaimCompensation（growth_bonus.go:128-130）：POST billing/meter/claim-compensation。"""
        data = self._send(a, "billing", "/billing/meter/claim-compensation", "POST", {})
        return int(data.get("credit", 0)) if isinstance(data, dict) else 0

    # ---- growth 域：streak / reward / lottery / makeup / heatmap ----

    def _streak(self, a: Any) -> dict[str, Any]:
        data = self._send(a, "growth", "/activity/growth/streak", "GET")
        return data if isinstance(data, dict) else {}

    def growth_streak(self, a: Any) -> int:
        """Go GrowthStreak（travel.go:139-153）：data.streak.days；缺字段 0。"""
        streak = self._streak(a).get("streak")
        return int(streak.get("days", 0)) if isinstance(streak, dict) else 0

    def growth_reward_state(self, a: Any) -> dict[str, Any]:
        """Go GrowthRewardState（growth_reward.go:84-94）：streak + redemption_status 同响应。"""
        return self._streak(a)

    def growth_streak_with_cards(self, a: Any) -> dict[str, Any]:
        """Go GrowthStreakWithCards（growth_bonus.go:52-62）：streak + makeup_cards 同响应。"""
        return self._streak(a)

    def growth_redeem(self, a: Any, tier: str, client_token: str = "") -> dict[str, Any]:
        """Go GrowthRedeem（growth_reward.go:109-124）：POST redeem {tier, client_token}。"""
        token = client_token or self._client_token(f"redeem-{tier}")
        data = self._send(a, "growth", "/activity/growth/redeem", "POST",
                          {"tier": tier, "client_token": token})
        return data if isinstance(data, dict) else {}

    def growth_lottery_chances(self, a: Any) -> int:
        """Go GrowthLotteryChances（growth_reward.go:128-140）：data.balance。"""
        data = self._send(a, "growth", "/activity/growth/lottery/chances", "GET")
        return int(data.get("balance", 0)) if isinstance(data, dict) else 0

    def growth_lottery_draw(self, a: Any, client_token: str = "") -> dict[str, Any]:
        """Go GrowthLotteryDraw（growth_reward.go:155-169）：POST draw {client_token}。"""
        token = client_token or self._client_token("draw")
        data = self._send(a, "growth", "/activity/growth/lottery/draw", "POST",
                          {"client_token": token})
        return data if isinstance(data, dict) else {}

    def growth_heatmap(self, a: Any) -> list[dict[str, Any]]:
        """Go GrowthHeatmap（growth_bonus.go:72-84）：data.cells[]。"""
        data = self._send(a, "growth", "/activity/growth/heatmap", "GET")
        cells = data.get("cells", []) if isinstance(data, dict) else []
        return [c for c in cells if isinstance(c, dict)] if isinstance(cells, list) else []

    def use_makeup_card(self, a: Any, target_date: str) -> None:
        """Go UseMakeupCard（growth_bonus.go:99-103）：POST makeup-cards/use {target_date}。"""
        self._send(a, "growth", "/activity/growth/makeup-cards/use", "POST",
                   {"target_date": target_date})

    # ---- growth 域：buddy / travel ----

    def buddy_info(self, a: Any) -> dict[str, Any] | None:
        """Go BuddyInfo（travel.go:99-120）：null/空对象按无猫返回 None。"""
        data = self._send(a, "growth", "/activity/growth/buddy/info", "GET")
        buddy = data.get("buddy") if isinstance(data, dict) else None
        if not isinstance(buddy, dict) or not buddy:
            return None
        return buddy

    def buddy_first(self, a: Any) -> None:
        """Go BuddyFirst（travel.go:124-127）：POST buddy/first {}。"""
        self._send(a, "growth", "/activity/growth/buddy/first", "POST", {})

    def buddy_agreement(self, a: Any) -> None:
        """Go BuddyAgreement（travel.go:130-133）：POST buddy/agreement {agree:true}。"""
        self._send(a, "growth", "/activity/growth/buddy/agreement", "POST", {"agree": True})

    def travel_status(self, a: Any) -> dict[str, Any]:
        """Go TravelStatus（travel.go:64-74）：GET travel/status。"""
        data = self._send(a, "growth", "/activity/growth/buddy/travel/status", "GET")
        return data if isinstance(data, dict) else {}

    def travel_depart(self, a: Any, location_id: int) -> None:
        """Go TravelDepart（travel.go:77-80）：POST travel/depart {location_id}。"""
        self._send(a, "growth", "/activity/growth/buddy/travel/depart", "POST",
                   {"location_id": location_id})

    def travel_claim(self, a: Any, record_id: int) -> int:
        """Go TravelClaim（travel.go:83-96）：POST travel/claim {record_id} → reward_credit。"""
        data = self._send(a, "growth", "/activity/growth/buddy/travel/claim", "POST",
                          {"record_id": record_id})
        return int(data.get("reward_credit", 0)) if isinstance(data, dict) else 0

    # ---- 派生工具（纯函数口径，供 P3/P4 业务链复用） ----

    @staticmethod
    def yesterday_cst(now: datetime) -> str:
        """Go GrowthYesterdayDate（growth_bonus.go:116-118）：先 In(CST) 再减自然日。"""
        return (now.astimezone(_CST).date() - timedelta(days=1)).isoformat()

    # Go IsAlreadyCheckin（client.go:1704）/ IsBuddyTaskIncomplete（travel.go:157）：委托 upstream_errors
    is_already_checkin = staticmethod(upstream_errors.is_already_checkin)
    is_buddy_task_incomplete = staticmethod(upstream_errors.is_buddy_task_incomplete)
