"""CodeArts SDK-HMAC-SHA256 签名金标准向量（Go 实跑生成，非 Python 自算回填）。

生成方式：复制冷备 internal/codearts/sign.go 逐字到临时包（package 改 main 仅因同包调用），
写 main.go 固定 nowFunc=2026-12-03T09:30:45Z 调 SignRequest 输出 JSON；go run . 实跑结果
逐位抄入下方 _VECTORS。Python 侧 sign_request 用同一固定 now_fn 对齐。
"""
from __future__ import annotations

from datetime import datetime, timezone

from python_migration.unified_api.codearts_client import sign_request

_FIXED = datetime(2026, 12, 3, 9, 30, 45, tzinfo=timezone.utc)
_NOW = lambda: _FIXED

# go run 实跑输出（2026-12-02，go1.26.1，冷备 sign.go 逐字副本）
_VECTORS = [
    {
        "name": "get_no_query", "ak": "AKIDTEST", "sk": "SKSECRET", "sts": "",
        "method": "GET", "url": "https://snap-access.cn-north-4.myhuaweicloud.com/api/v2/models",
        "body": None, "extra": None,
        "Authorization": "SDK-HMAC-SHA256 Access=AKIDTEST,SignedHeaders=host;x-sdk-content-sha256;x-sdk-date,Signature=179438815ca79fa45dd93ec1dfd44282d6d19422f1374c9725ee76f6e23c7d56",
        "x-sdk-date": "20261203T093045Z",
        "x-sdk-content-sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    },
    {
        "name": "post_chat", "ak": "AKIDTEST", "sk": "SKSECRET", "sts": "STS123",
        "method": "POST", "url": "https://snap-access.cn-north-4.myhuaweicloud.com/api/v2/chat/completions",
        "body": b'{"model":"m","messages":[]}', "extra": {"agent-type": "AgentCenter"},
        "Authorization": "SDK-HMAC-SHA256 Access=AKIDTEST,SignedHeaders=agent-type;content-type;host;x-sdk-content-sha256;x-sdk-date;x-security-token,Signature=26badda2b48b3cf29f8aa1799e179bcfc606ac1b5999032ad105315750a9a626",
        "x-sdk-date": "20261203T093045Z",
        "x-sdk-content-sha256": "0bfcf1c873fe23e87366969117efdc24b95f341eb2f4abe10ae01e7a1f4994c6",
    },
    {
        "name": "post_sorted_query", "ak": "AKIDTEST", "sk": "SKSECRET", "sts": "STS123",
        "method": "POST",
        "url": "https://snap-access.cn-north-4.myhuaweicloud.com/api/v2/chat/completions?b=2&a=1&a=0",
        "body": b'{"k":"v"}', "extra": {"agent-type": "AgentCenter"},
        "Authorization": "SDK-HMAC-SHA256 Access=AKIDTEST,SignedHeaders=agent-type;content-type;host;x-sdk-content-sha256;x-sdk-date;x-security-token,Signature=3cd35bb22cedf6ea07e2e73d64e5dc88ef66dd4353f3be955bbf2dad0f056486",
        "x-sdk-date": "20261203T093045Z",
        "x-sdk-content-sha256": "666c1aa02e8068c6d5cc1d3295009432c16790bec28ec8ce119d0d1a18d61319",
    },
]


def test_go_golden_vectors_bit_exact():
    for v in _VECTORS:
        got = sign_request(v["ak"], v["sk"], v["sts"], v["method"], v["url"],
                           v["body"], v["extra"], now_fn=_NOW)
        for key in ("Authorization", "x-sdk-date", "x-sdk-content-sha256"):
            assert got[key] == v[key], (v["name"], key, got[key], v[key])
        if v["sts"]:
            assert got["x-security-token"] == v["sts"]
        for k, val in (v["extra"] or {}).items():
            assert got[k] == val


def test_unsafe_query_rejects_without_echoing_query():
    # Go sign.go:55-57：只报 path 不报 query（query 可能含账号相关信息）
    import pytest
    with pytest.raises(ValueError) as ei:
        sign_request("AK", "SK", "", "GET", "https://x.example/p?secret=BAD+VALUE", None, now_fn=_NOW)
    assert "/p" in str(ei.value)
    assert "BAD+VALUE" not in str(ei.value)  # query 值不回显
