"""面板额度查询单测：Loomy points-summary / CodeArts Summarize（纯 fake，无真实网络）。"""
from __future__ import annotations

import json

from python_migration.unified_api import panel_credits
from python_migration.unified_api.relay import Request, Response


class _SeqTransport:
    """按序返回预设响应，记录出站 URL；不接生产流量。"""

    def __init__(self, *resps: Response) -> None:
        self.resps = list(resps)
        self.urls: list[str] = []

    def send(self, msg: Request) -> Response:
        self.urls.append(msg.url)
        return self.resps.pop(0) if self.resps else Response(status=200, body=b"{}")


def _pts(permanent: int, daily: int) -> Response:
    return Response(status=200, body=json.dumps({"data": {"permanent": permanent, "daily": daily}}).encode())


def test_fetch_loomy_points_success():
    t = _SeqTransport(_pts(5400, 100),  # points-summary
                      Response(status=200, body=b'{"data":{"nickname":"\\u6807\\u54e5"}}'))
    out = panel_credits.fetch_loomy_points(t, "sessionid=SECRET")
    assert out["permanent"] == 5400 and out["daily"] == 100
    assert out.get("nickname") == "标哥" and "err" not in out
    assert t.urls[0].endswith("/points-summary") and t.urls[1].endswith("/profile")
    # cookie 只出站，不回显到结果
    assert "SECRET" not in json.dumps(out)


def test_fetch_loomy_points_profile_failure_is_decorative():
    t = _SeqTransport(_pts(100, 5), Response(status=500, body=b"oops"))
    out = panel_credits.fetch_loomy_points(t, "c")
    assert out["permanent"] == 100 and out["daily"] == 5  # 昵称失败不影响额度
    assert out["nickname"] == ""


def test_fetch_loomy_points_errors():
    t = _SeqTransport(Response(status=200, body=b'{"data":{"permanent":1,"daily":2}}'))
    assert panel_credits.fetch_loomy_points(t, "")["err"]  # 无 cookie
    t2 = _SeqTransport(Response(status=401, body=b"expired"))
    assert "401" in panel_credits.fetch_loomy_points(t2, "c")["err"]
    t3 = _SeqTransport(Response(status=200, body=b"not json"))
    assert "JSON" in panel_credits.fetch_loomy_points(t3, "c")["err"]


def test_summarize_codearts_go_parity():
    # Go client.go:250-254 口径：总额只认 usageTotalPackageCredit，临期只在总额取一次
    obj = {"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_remain": 4600,
         "package_credit_expiring_amount": 500},
        {"name": "usageBasicPackageCredit", "package_credit_remain": 500,
         "package_credit_expiring_amount": 500},  # 分类上的临期不得累加
        {"name": "usageBonusPackageCredit", "package_credit_remain": 4100},
        {"name": "usageOnDemandPackageCredit", "package_credit_remain": 0},
    ], "package": {"package_name_cn": "旗舰版"}}
    s = panel_credits.summarize_codearts(obj)
    assert s["credits"] == 4600 and s["basic"] == 500 and s["bonus"] == 4100
    assert s["expiring"] == 500 and s["expiring_known"] is True
    assert s["package"] == "旗舰版"

    # 缺 package_credit_expiring_amount → expiring_known=False（缺 key 与 0 严格区分）
    s2 = panel_credits.summarize_codearts({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_remain": 100}]})
    assert s2["expiring_known"] is False and s2["expiring"] == 0
    assert panel_credits.summarize_codearts(None)["credits"] == 0


def test_fetch_codearts_quota_success_and_error():
    cred = {"access_key_id": "AK", "secret_access_key": "SK", "security_token": "STS"}
    t = _SeqTransport(Response(status=200, body=json.dumps({
        "metrics": [{"name": "usageTotalPackageCredit", "package_credit_remain": 888}]}).encode()))
    s = panel_credits.fetch_codearts_quota(t, cred)
    assert s["credits"] == 888 and "err" not in s
    assert t.urls[0].endswith("/statistics/plugin")

    t2 = _SeqTransport(Response(status=401, body=b"denied"))
    assert "401" in panel_credits.fetch_codearts_quota(t2, cred)["err"]
    t3 = _SeqTransport(Response(status=200, body=b"not json"))
    assert "JSON" in panel_credits.fetch_codearts_quota(t3, cred)["err"]
    # 无 AK/SK → 签名失败带 err，不抛
    assert panel_credits.fetch_codearts_quota(_SeqTransport(), {})["err"]
