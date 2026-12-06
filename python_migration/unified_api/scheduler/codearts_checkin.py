"""ExtraCheckins：CodeArts 每日签到（Go internal/codearts/checkin.go + cmd/server/main.go 闭包同构）。

三连序列（顺序严格，上游实测）：
  1. GET  /v1/ops/delivery?channel=IDE   —— 活动列表（**权威**，不看账户积分 metric）
  2. POST /v1/ops/claim                 —— 领取（信封 code 判成功；40001 单列「已领」）
  3. POST /v1/ops/confirm               —— 确认（仅当 claim 返回 data.id 非 null；
                                           confirm 失败**不**翻盘成 failed——积分已入待确认态）

签名口径：snap-access ops 与 chat 是**两套口径**（Go client.go DoOps/doInternal）——
SDK-HMAC-SHA256 签名（AK/SK/security_token，复用 `codearts_client.sign_request`，
与 Go sign.go 逐字节同构）；`Agent-Type: PromptCenter` + `X-Language: zh-cn`
**签名后追加**（进 canonical 会被判 401）；DPoP/Bearer 是 STS 续期口径，**不出 ops 站**
（Bearer 上 APIG 会走 IAM token 解密 → 恒 401 APIG.0301 decrypt token fail）。

ClaimKind 四态（对用户含义不同，不能合并）：
  claimed        本次真领到   → ok
  already-claimed 今天已领   → already
  inactive       活动不可领   → skipped
  failed         查询/领取失败 → fail

守卫：`codeArtsSignedToday` 查 checkin.json 当日已有的 codearts ok/already 记录，
命中即 skip（跨冷却窗口与进程重启后的重复点击都挡）。Go panel 侧的 30s 冷却属
HTTP 层防连点，不在本模块（scheduler 每天只跑一次，不需冷却）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional

from .. import codearts_client
from .. import relay

__all__ = [
    "OPS_DELIVERY_PATH",
    "OPS_CLAIM_PATH",
    "OPS_CONFIRM_PATH",
    "OPS_CHANNEL",
    "OPS_AGENT_TYPE",
    "OPS_LANGUAGE",
    "USER_AGENT",
    "DAILY_LOGIN_TYPE",
    "ALREADY_CLAIMED_CODE",
    "ClaimKind",
    "ClaimResult",
    "CodeArtsCheckin",
    "code_arts_signed_today",
    "claim_to_outcome",
    "make_extra_checkin",
]

# Go checkin.go:15-22（snap-access 端点 + 渠道 + 活动 type + 幂等业务码）。
OPS_DELIVERY_PATH = "/v1/ops/delivery"
OPS_CLAIM_PATH = "/v1/ops/claim"
OPS_CONFIRM_PATH = "/v1/ops/confirm"
OPS_CHANNEL = "IDE"
DAILY_LOGIN_TYPE = "USER_LOGIN"
ALREADY_CLAIMED_CODE = 40001

# Go client.go:169-172 opsAgentType/opsLanguage：ops 路由头，**签名后追加**。
# 值错路由不中（未找到合法可路由 api）；进 canonical 判 401 verify ak sk signature fail。
OPS_AGENT_TYPE = "PromptCenter"
OPS_LANGUAGE = "zh-cn"
# Go client.go:29 userAgent：必须官方 IDE 形态（deepseek-harness/ 开头会被 WAF 403）。
USER_AGENT = "codearts/1.0.0"

# Go claimedStatuses：服务端在 claimable 未刷新时用它们表达「已领」。
_CLAIMED_STATUSES = {"CLAIMED", "CONFIRMED", "CONSUMED"}


class ClaimKind:
    """Go ClaimKind（checkin.go:33-44）四态。"""
    CLAIMED = "claimed"
    ALREADY = "already-claimed"
    INACTIVE = "inactive"
    FAILED = "failed"


@dataclass
class ClaimResult:
    """Go ClaimResult：credit 读不到时为 0，绝不臆造。"""
    kind: str = ClaimKind.FAILED
    credit: int = 0
    message: str = ""


@dataclass
class Activity:
    campaign_id: str = ""
    type: str = ""
    title: str = ""
    claimable: bool = False
    status: str = ""
    amount: int = 0


def _as_int(v: Any) -> int:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        try:
            return int(v.strip())
        except ValueError:
            return 0
    return 0


def _campaign_id_of(m: dict) -> str:
    """数字与字符串两种形态都吃（实测是数字 1）。"""
    v = m.get("campaignId")
    if isinstance(v, str) and v.strip():
        return v.strip()
    n = _as_int(v)
    return str(n) if n else ""


class CodeArtsCheckin:
    """CodeArts 每日签到执行器。

    transport 契约（与 codearts_client.CodeArtsClient 同）：transport.send(relay.Request)，
    Request 有 url/method/headers/body/budget（budget 判定走 prod_transport 预算路径，
    签到链恒 None 走普通路径）；Response 有 status/body。
    """

    def __init__(self, transport: Any, *, cred: dict[str, Any],
                 base: str = "https://snap-access.cn-north-4.myhuaweicloud.com",
                 account_name: str = "",
                 now_fn: Callable[[], Any] | None = None) -> None:
        self._transport = transport
        self._base = base.rstrip("/")
        self._cred = cred or {}
        self._account_name = account_name or str(cred.get("name") or "unknown")
        self._now = now_fn  # 签名含 x-sdk-date，测试注入固定时刻复现金标准

    @property
    def account_name(self) -> str:
        return self._account_name

    # -- 请求原语 --

    def _ops(self, method: str, path: str, body: Optional[bytes]) -> tuple[int, bytes]:
        """Go doInternal/DoOps 同构：SDK-HMAC-SHA256 签名（AK/SK/STS），
        Agent-Type/X-Language 签名后追加（不进 canonical）；UA/Accept 恒带，
        Content-Type 仅非 GET（GET 进签名的是空 body）。"""
        url = self._base + path
        payload = body or b""
        headers = codearts_client.sign_request(
            self._cred.get("access_key_id", ""), self._cred.get("secret_access_key", ""),
            self._cred.get("security_token", ""), method, url, payload, now_fn=self._now)
        headers["Agent-Type"] = OPS_AGENT_TYPE
        headers["X-Language"] = OPS_LANGUAGE
        headers["User-Agent"] = USER_AGENT
        headers["Accept"] = "application/json"
        if method.upper() != "GET":
            headers["Content-Type"] = "application/json"
        req = relay.Request(url=url, method=method, headers=headers, body=payload)
        resp = self._transport.send(req)
        return int(getattr(resp, "status", 0)), (getattr(resp, "body", b"") or b"")

    # -- 三连 --

    def activities(self) -> List[Activity]:
        """Go Activities：GET /v1/ops/delivery?channel=IDE。"""
        status, raw = self._ops("GET", OPS_DELIVERY_PATH + "?channel=" + OPS_CHANNEL, None)
        data, err = _unwrap_snap_envelope(status, raw)
        if err:
            raise RuntimeError("活动列表查询失败: " + err)
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("codearts: 活动列表响应缺少 items 字段")
        out: List[Activity] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            out.append(Activity(
                campaign_id=_campaign_id_of(it),
                type=str(it.get("type") or "").strip(),
                title=str(it.get("title") or "").strip(),
                claimable=bool(it.get("claimable")),
                status=str(it.get("status") or "").strip(),
                amount=_as_int(it.get("benefitAmount")),
            ))
        return out

    def claim_daily(self) -> ClaimResult:
        """Go ClaimDailyCheckin（checkin.go:112-179）：三连序列，顺序严格。"""
        try:
            acts = self.activities()
        except Exception as e:  # noqa: BLE001
            return ClaimResult(ClaimKind.FAILED, 0, "活动列表查询失败: " + str(e))

        daily = next((a for a in acts if a.type == DAILY_LOGIN_TYPE), None)
        if daily is None:
            return ClaimResult(ClaimKind.INACTIVE, 0, "未找到每日签到活动")
        if not daily.claimable:
            if daily.status in _CLAIMED_STATUSES:
                return ClaimResult(ClaimKind.ALREADY, 0, "今天已领取")
            return ClaimResult(ClaimKind.INACTIVE, 0, f"当前不可领取（status={daily.status}）")
        if not daily.campaign_id:
            return ClaimResult(ClaimKind.FAILED, 0, "活动缺少 campaignId，无法领取")

        claim_body = json.dumps({"campaignId": daily.campaign_id, "channel": OPS_CHANNEL}).encode()
        try:
            status, raw = self._ops("POST", OPS_CLAIM_PATH, claim_body)
        except Exception as e:  # noqa: BLE001
            return ClaimResult(ClaimKind.FAILED, 0, "领取请求失败: " + str(e))
        data, err = _unwrap_snap_envelope(status, raw)
        if err:
            # 40001 在信封 code 里（非 HTTP 状态）——unwrap 把非 0 业务码变错误，这里认出它。
            if _biz_code_of(raw) == ALREADY_CLAIMED_CODE:
                return ClaimResult(ClaimKind.ALREADY, 0, "今天已领取")
            return ClaimResult(ClaimKind.FAILED, 0, "领取失败: " + err)

        # confirm：仅当 claim 返回 data.id 非 null（漏了积分会停在待确认）。
        if isinstance(data, dict) and data.get("id") is not None:
            confirm_body = json.dumps({"campaignId": daily.campaign_id}).encode()
            try:
                self._ops("POST", OPS_CONFIRM_PATH, confirm_body)
            except Exception:  # noqa: BLE001
                pass  # 确认失败不翻盘：积分已入待确认态，报 failed 会让用户重复点击。

        credit = 0
        if isinstance(data, dict):
            for k in ("benefitAmount", "credit", "credits", "creditAmount", "amount"):
                n = _as_int(data.get(k))
                if n > 0:
                    credit = n
                    break
        if credit <= 0:
            credit = daily.amount
        msg = "" if credit > 0 else "已领取，但上游没有下发本次积分数量"
        return ClaimResult(ClaimKind.CLAIMED, credit, msg)


# ---------------------------------------------------------------------------
# 守卫 + 调度器接入
# ---------------------------------------------------------------------------

def code_arts_signed_today(store: Any, now: datetime) -> bool:
    """Go codeArtsSignedToday（checkin_guard.go:50-67）：当日历史里是否已有 codearts
    的 ok/already 记录。兼容两种 UID 形态（新记录带 provider；老记录 codearts:<账号名>）。"""
    if store is None:
        return False
    day = now.strftime("%Y-%m-%d")
    for rec in store.snapshot() if hasattr(store, "snapshot") else []:
        fin = rec.get("finished_at") or ""
        if not fin or not str(fin).startswith(day):
            continue
        for x in rec.get("results") or []:
            if not isinstance(x, dict):
                continue
            if x.get("provider") != "codearts" and not str(x.get("uid") or "").startswith("codearts:"):
                continue
            if x.get("status") in ("ok", "already"):
                return True
    return False


def claim_to_outcome(uid_name: str, res: ClaimResult) -> Any:
    """Go cmd/server/main.go:418-436 闭包映射：ClaimKind → CheckinOutcome。"""
    from .checkin import (
        ALREADY, FAIL, OK, SKIPPED, CheckinOutcome,
    )
    oc = CheckinOutcome(uid="codearts:" + uid_name, nickname=uid_name)
    if res.kind == ClaimKind.CLAIMED:
        oc.status = OK
        if res.credit > 0:
            oc.credits = res.credit
    elif res.kind == ClaimKind.ALREADY:
        oc.status = ALREADY
    elif res.kind == ClaimKind.INACTIVE:
        oc.status = SKIPPED
        oc.detail = res.message
    else:
        oc.status = FAIL
        oc.detail = "签到失败: " + res.message if res.message else "签到失败"
    return oc


def make_extra_checkin(claim_fn: Callable[[], ClaimResult], *,
                       account_name: str = "unknown") -> Callable[[], List[Any]]:
    """Go main.go:407-437 ExtraCheckins 闭包同构（供 CheckinRunner.extras 注入）。"""
    def _run() -> List[Any]:
        res = claim_fn()
        return [claim_to_outcome(account_name, res)]
    return _run


# ---------------------------------------------------------------------------
# 信封解包（Go unwrapSnapEnvelope / bizCodeOf 同构）
# ---------------------------------------------------------------------------

def _truncate_for_err(s: str) -> str:
    return s if len(s) <= 200 else s[:200] + "..."


def _biz_code_of(raw: bytes) -> int:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    return _as_int(obj.get("code")) if isinstance(obj, dict) else 0


def _unwrap_snap_envelope(status: int, raw: bytes) -> tuple[dict, str]:
    """Go unwrapSnapEnvelope：有 code 时非 0 即失败；无 code 时 body 本身即数据。"""
    if status < 200 or status >= 300:
        return {}, f"HTTP {status}: {_truncate_for_err(raw.decode('utf-8', 'replace'))}"
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}, "响应不是 JSON"
    if not isinstance(obj, dict):
        return {}, "响应不是 JSON 对象"
    if "code" in obj:
        n = _as_int(obj.get("code"))
        if n != 0:
            msg = str(obj.get("message") or obj.get("msg") or "").strip()
            if not msg:
                msg = f"业务码 {n}"
            return {}, f"{msg}（code={n}）"
        data = obj.get("data")
        if not isinstance(data, dict):
            return {}, "响应缺少 data 字段"
        return data, ""
    return obj, ""
