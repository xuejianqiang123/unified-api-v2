"""步骤 4 判据 A：CodeArts 三连序列 + ClaimKind 四态 + codeArtsSignedToday 守卫。

🔴 失效点注入：序列顺序错（claim 先于 delivery）→ 红；Authorization 非
SDK-HMAC-SHA256 签名、或 Agent-Type 进 SignedHeaders、或出 DPoP/Bearer 头 → 红
（2026-12-06 生产 401 APIG.0301 decrypt token fail 实证：ops 站走签名不走 Bearer）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from python_migration.unified_api.scheduler.codearts_checkin import (
    ALREADY_CLAIMED_CODE,
    OPS_AGENT_TYPE,
    OPS_CHANNEL,
    ClaimKind,
    ClaimResult,
    CodeArtsCheckin,
    claim_to_outcome,
    code_arts_signed_today,
    make_extra_checkin,
)

_CST = timezone(timedelta(hours=8))
_NOW = datetime(2026, 12, 5, 9, 0, 0, tzinfo=_CST)


class _Req:
    def __init__(self, url, method, headers, body):
        self.url, self.method, self.headers, self.body = url, method, headers, body


class _Resp:
    def __init__(self, status, body):
        self.status, self.body = status, body


class _FakeTransport:
    """按 URL 前缀路由固定响应，并记录 (method, path, headers) 以断言序列与 DPoP 头。"""

    def __init__(self):
        self.calls = []            # [(method, path, headers)]
        self.delivery = {"items": [{
            "campaignId": 1, "type": "USER_LOGIN", "title": "每日签到",
            "claimable": True, "status": "CLAIMABLE", "benefitAmount": 100}]}
        self.claim = {"code": 0, "data": {"id": 101, "benefitAmount": 100}}
        self.confirm = {"code": 0}

    def send(self, req: _Req):
        path = req.url.split("?", 1)[0].replace("https://snap-access.cn-north-4.myhuaweicloud.com", "")
        self.calls.append((req.method, path, dict(req.headers)))
        if path.endswith("/v1/ops/delivery"):
            return _Resp(200, json.dumps(self.delivery).encode())
        if path.endswith("/v1/ops/claim"):
            return _Resp(200, json.dumps(self.claim).encode())
        if path.endswith("/v1/ops/confirm"):
            return _Resp(200, json.dumps(self.confirm).encode())
        return _Resp(404, b"{}")


def _client(tr=None, name="hw030609214626850"):
    tr = tr or _FakeTransport()
    cred = {"name": name, "access_key_id": "AKID", "secret_access_key": "SK",
            "security_token": "ST"}
    return CodeArtsCheckin(tr, cred=cred, account_name=name,
                           now_fn=lambda: datetime(2026, 12, 5, 1, 0, 0,
                                                   tzinfo=timezone.utc)), tr


def test_sequence_order_and_sdk_signature_headers():
    c, tr = _client()
    res = c.claim_daily()
    assert res.kind == ClaimKind.CLAIMED and res.credit == 100
    # 严格顺序：delivery → claim → confirm
    methods = [(m, p) for m, p, _ in tr.calls]
    assert [p.split("/")[-1] for _, p in methods] == ["delivery", "claim", "confirm"]
    assert methods[0][0] == "GET" and methods[1][0] == "POST" and methods[2][0] == "POST"
    # 每个请求：SDK-HMAC-SHA256 签名 + STS 头 + ops 路由头签名后追加（🔴：口径错 → 红）
    for _, _, hdrs in tr.calls:
        auth = hdrs.get("Authorization", "")
        assert auth.startswith("SDK-HMAC-SHA256 Access=AKID,") and "Signature=" in auth
        assert hdrs.get("x-security-token") == "ST"
        assert hdrs.get("x-sdk-date") and hdrs.get("x-sdk-content-sha256")
        assert hdrs.get("Agent-Type") == OPS_AGENT_TYPE and hdrs.get("X-Language") == "zh-cn"
        # Agent-Type/X-Language 绝不进 SignedHeaders（进签名判 401 verify ak sk fail）
        signed = auth.split("SignedHeaders=", 1)[1].split(",", 1)[0]
        assert "agent-type" not in signed and "x-language" not in signed
        # DPoP/Bearer 是 STS 续期口径，绝不出 ops 站（Bearer → APIG.0301 decrypt token fail）
        assert "DPoP" not in hdrs and not auth.startswith("Bearer")
    # GET 无 Content-Type（Go doInternal 同款）；POST 有
    assert "Content-Type" not in tr.calls[0][2]
    assert tr.calls[1][2]["Content-Type"] == "application/json"


def test_claim_kind_four_states():
    # claimed → ok
    c, tr = _client()
    assert c.claim_daily().kind == ClaimKind.CLAIMED
    # already-claimed（claimable=false + status=CLAIMED）
    c2, tr2 = _client()
    tr2.delivery = {"items": [{"campaignId": 1, "type": "USER_LOGIN",
                               "claimable": False, "status": "CLAIMED"}]}
    assert c2.claim_daily().kind == ClaimKind.ALREADY
    # inactive（无每日活动）
    c3, tr3 = _client()
    tr3.delivery = {"items": [{"campaignId": 2, "type": "OTHER", "claimable": True}]}
    assert c3.claim_daily().kind == ClaimKind.INACTIVE
    # failed（claim 信封 code=非 0 非 40001）
    c4, tr4 = _client()
    tr4.claim = {"code": 500, "message": "boom"}
    assert c4.claim_daily().kind == ClaimKind.FAILED


def test_already_claimed_code_maps_to_already():
    c, tr = _client()
    tr.claim = {"code": ALREADY_CLAIMED_CODE, "message": "已领取"}
    assert c.claim_daily().kind == ClaimKind.ALREADY


def test_claim_to_outcome_mapping():
    assert claim_to_outcome("hw", ClaimResult(ClaimKind.CLAIMED, 100, "")).status == "ok"
    assert claim_to_outcome("hw", ClaimResult(ClaimKind.ALREADY, 0, "")).status == "already"
    o = claim_to_outcome("hw", ClaimResult(ClaimKind.INACTIVE, 0, "不可领"))
    assert o.status == "skipped" and o.detail == "不可领"
    o2 = claim_to_outcome("hw", ClaimResult(ClaimKind.FAILED, 0, "boom"))
    assert o2.status == "fail" and o2.detail == "签到失败: boom"


def test_code_arts_signed_today_guard():
    class _Store:
        def __init__(self, recs):
            self._r = recs

        def snapshot(self):
            return self._r

    recs = [{"finished_at": "2026-12-05T09:00:00+08:00",
             "results": [{"uid": "codearts:hw", "provider": "codearts", "status": "ok"}]}]
    assert code_arts_signed_today(_Store(recs), _NOW) is True
    assert code_arts_signed_today(_Store(recs), _NOW + timedelta(days=1)) is False
    assert code_arts_signed_today(None, _NOW) is False
    # 仅 fail/skipped 不算已签
    recs2 = [{"finished_at": "2026-12-05T09:00:00+08:00",
              "results": [{"uid": "codearts:hw", "provider": "codearts", "status": "fail"}]}]
    assert code_arts_signed_today(_Store(recs2), _NOW) is False


def test_extra_checkin_wrapper_produces_outcome():
    c, tr = _client()
    extra = make_extra_checkin(c.claim_daily, account_name=c.account_name)
    out = extra()
    assert len(out) == 1
    assert out[0].uid == "codearts:hw030609214626850"
    assert out[0].status == "ok" and out[0].credits == 100


def test_ops_request_satisfies_real_transport_contract():
    """回归判据（2026-12-06 cutover 实况暴露）：send 的 Request 必须满足真实 transport 契约。

    prod_transport.RealHttpTransport.send 读 msg.budget（预算路径判定位，prod_transport
    同名属性）；曾用本地四字段 _Request → 生产 AttributeError（cutover 报
    '_Request' object has no attribute 'budget'）、FakeTransport 测试替身不查该属性而漏检。
    🔴 失效注入：改回无 budget 的请求对象 → AttributeError → 红。
    """

    class _ContractTransport(_FakeTransport):
        def send(self, req):
            _ = req.budget  # 与 prod_transport.RealHttpTransport.send 同款访问
            return super().send(req)

    c, tr = _client(tr=_ContractTransport())
    res = c.claim_daily()
    assert res.kind == ClaimKind.CLAIMED and res.credit == 100
