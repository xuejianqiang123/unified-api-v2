"""豆包额度查询单测：Go dbserver/quota.go 同形解析 + sidecar 出站（纯 fake，无真实网络）。"""
from __future__ import annotations

import json

from python_migration.unified_api import doubao_quota
from python_migration.unified_api.relay import Request, Response


class _FakeTransport:
    """记录出站请求，返回预设 Response；不接生产流量。"""

    def __init__(self, resp: Response) -> None:
        self.resp = resp
        self.sent: list[Request] = []

    def send(self, msg: Request) -> Response:
        self.sent.append(msg)
        return self.resp


def test_num_of_go_parity():
    assert doubao_quota.num_of(5400) == 5400.0
    assert doubao_quota.num_of(31.5) == 31.5
    assert doubao_quota.num_of("5,400") == 5400.0          # 真实响应形态
    assert doubao_quota.num_of(" 2 100 ") == 2100.0
    assert doubao_quota.num_of("¥5,400") == 5400.0
    assert doubao_quota.num_of("$12.5") == 12.5
    assert doubao_quota.num_of("not-a-number") == 0.0
    assert doubao_quota.num_of(None) == 0.0
    assert doubao_quota.num_of(True) == 0.0                 # bool 不当数字


def test_collect_quota_nested_and_string_amounts():
    # 真实 sidecar 形态：data.incentive_quota_section.window_limit_groups[].window_limits[]
    payload = {"incentive_quota_section": {"window_limit_groups": [
        {"feature_group_name": "活动赠送额度", "window_limits": [
            {"total_amount": "5,400", "used_amount": "0", "used_percent": 0, "end_time": 1796376376624},
        ]}]}}
    out = doubao_quota._summary()
    doubao_quota.collect_quota(payload, out)
    assert out["total"] == 5400.0 and out["used"] == 0.0
    assert len(out["groups"]) == 1
    assert out["groups"][0]["name"] == "活动赠送额度"
    assert out["groups"][0]["total"] == 5400.0

    # 多窗口累加 + 跳过两者皆 0 的窗口
    payload2 = {"a": {"window_limits": [{"total_amount": 2100, "used_amount": 31}]},
                "b": {"window_limits": [{"total_amount": 0, "used_amount": 0}]}}
    out2 = doubao_quota._summary()
    doubao_quota.collect_quota(payload2, out2)
    assert out2["total"] == 2100.0 and out2["used"] == 31.0
    assert len(out2["groups"]) == 1


def test_parse_browser_response_real_shape():
    raw = json.dumps({"status": 200, "error": "", "data": {"incentive_quota_section": {
        "window_limit_groups": [{"feature_group_name": "g", "window_limits": [
            {"total_amount": "5,400", "used_amount": "31"}]}]}}}).encode()
    summary, err = doubao_quota.parse_quota_browser_response(raw)
    assert err == ""
    assert summary["total"] == 5400.0 and summary["used"] == 31.0


def test_parse_browser_response_error_guards_never_zero_as_success():
    # error 非空 → 失败
    s, e = doubao_quota.parse_quota_browser_response(
        json.dumps({"status": 200, "error": "登录已过期 710012001", "data": {}}).encode())
    assert e and "710012001" in e and s["total"] == 0.0
    # status 非 0/200 → 失败
    s, e = doubao_quota.parse_quota_browser_response(
        json.dumps({"status": 500, "error": "", "data": {}}).encode())
    assert e and "500" in e
    # data 空 → 失败（绝不返回 0 冒充成功）
    s, e = doubao_quota.parse_quota_browser_response(
        json.dumps({"status": 200, "error": "", "data": None}).encode())
    assert e and "data 为空" in e
    # data.code 非 0 → 失败
    s, e = doubao_quota.parse_quota_browser_response(
        json.dumps({"status": 200, "error": "", "data": {"code": 710012001, "msg": "expired"}}).encode())
    assert e and "710012001" in e
    # 坏 JSON → 失败
    s, e = doubao_quota.parse_quota_browser_response(b"not json")
    assert e and "解析" in e


def test_quota_result_remaining_clamped_and_percent():
    out = doubao_quota.quota_result("acc", {"total": 100.0, "used": 130.0})
    assert out["remaining"] == 0.0            # 负数夹 0
    assert out["account"] == "acc"
    out2 = doubao_quota.quota_result("acc", {"total": 2100.0, "used": 31.0})
    assert out2["remaining"] == 2069.0
    assert out2["percent"] == 1.4             # int(31/2100*1000)/10 = int(14.76)/10
    err_out = doubao_quota.quota_result("acc", {"total": 0.0, "used": 0.0}, "查询失败")
    assert err_out["error"] == "查询失败"


def test_client_query_success_and_error():
    good = Response(status=200, body=json.dumps({"status": 200, "error": "", "data": {
        "window_limits": [{"total_amount": "5,400", "used_amount": "0"}]}}).encode())
    t = _FakeTransport(good)
    client = doubao_quota.DoubaoQuotaClient(t)
    res = client.query({"name": "web-7f70686f", "cookie": "sessionid=SECRET", "device_id": ""})
    assert res["account"] == "web-7f70686f"
    assert res["remaining"] == 5400.0 and "error" not in res
    # 出站只打 sidecar /quota，body 带 cookie 但不回显到结果
    assert len(t.sent) == 1 and t.sent[0].url.endswith("/quota")
    assert json.loads(t.sent[0].body)["cookie"] == "sessionid=SECRET"
    assert "SECRET" not in json.dumps(res)

    bad = Response(status=200, body=json.dumps({"status": 200, "error": "登录已过期 710012001",
        "data": {}}).encode())
    res2 = doubao_quota.DoubaoQuotaClient(_FakeTransport(bad)).query({"name": "x", "cookie": "c"})
    assert res2.get("error") and "710012001" in res2["error"]

    non200 = _FakeTransport(Response(status=502, body=b"upstream down"))
    res3 = doubao_quota.DoubaoQuotaClient(non200).query({"name": "x", "cookie": "c"})
    assert res3.get("error") and "502" in res3["error"]
