# 安全说明（门禁误报依据）：出站请求头纯装配单测，零 HTTP 入口端点（rate_limit
# 语义由 panel/session 防爆破锁定落地）；E29 命中是 X-CodeBuddy-Request 等头名字面量
# 内 "code" 子串误触，非敏感路由。
"""L7 闸 1/闸 2 纯逻辑：resolve_model 精确小写前缀 + 显式 realm flag + 逃生门。

默认值与 prod_server 接线按 team-lead 决策卡另落；本组只锁死与默认无关、
且不得被后续接线破坏的语义（含 403 不重造的负向断言）。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import auth, shadow_auth, upstream_headers  # noqa: E402
from python_migration.unified_api.realm_route import resolve_model  # noqa: E402


def test_resolve_model_exact_lowercase_prefix_vectors():
    vectors = [
        ("global:m", ("global", "m")),
        ("cn:m", ("cn", "m")),
        ("GLOBAL:m", ("cn", "GLOBAL:m")),   # 大写前缀不认
        ("foo:m", ("cn", "foo:m")),          # 未知前缀不认
        ("m", ("cn", "m")),                   # 无冒号
        (":m", ("cn", ":m")),                 # 空前缀
        ("global:", ("global", "")),          # 空裸名仍剥离
        ("a:b:c", ("cn", "a:b:c")),           # 只取第一个冒号
    ]
    for name, expected in vectors:
        assert resolve_model(name) == expected, name


def test_resolve_model_matches_go_source_shape():
    # Go resolve_model.go:13-26：IndexByte + 精确枚举比较，无 casefold、无 strip。
    assert resolve_model(" global:m") == ("cn", " global:m")
    assert resolve_model("cn :m") == ("cn", "cn :m")
    assert resolve_model("global:cn:m") == ("global", "cn:m")


def test_headers_explicit_flag_overrides_implicit_state():
    acc = auth.Auth(uid="u1", realm="global")
    # 逃生门关闭：即便账号 realm=global，出站头族随 cn。
    cn = upstream_headers.common_headers(acc, global_enabled=False)
    assert cn["User-Agent"].startswith("WorkBuddy/")
    assert " AI/" not in cn["User-Agent"]
    assert cn["Origin"] == upstream_headers.ORIGIN_REFERER_CN
    assert cn["Accept-Language"] == "zh-CN"
    gp = upstream_headers.common_headers(acc, global_enabled=True)
    assert " AI/" in gp["User-Agent"]
    assert gp["Origin"] == upstream_headers.ORIGIN_REFERER_GLOBAL
    assert gp["Accept-Language"] == "en-US"


def test_realm_escape_hatch_and_backfill_independence():
    acc = auth.Auth(domain="x.workbuddy.ai", realm="")
    assert auth.is_global(acc, False) is False       # 逃生门恒 cn
    assert auth.is_global(acc, True) is True
    changed, realm = auth.backfill_realm(acc)        # 不受逃生门影响
    assert changed is True and realm == "global"
    assert auth.realm(acc, False) == "cn"


def test_403_gate_is_admin_only_and_does_not_leak_accounts():
    group_key = {"key": "k", "groups": ["g1"]}
    import json
    resp = shadow_auth.ops_gate_response(group_key)
    assert resp is not None and resp.status_code == 403
    body = json.loads(resp.body)["error"]  # OpenAI 形信封（admin_errors 同款）
    assert body["code"] == "forbidden"
    assert "uid" not in body and "accounts" not in body
    assert shadow_auth.ops_gate_response({"key": "k", "groups": None}) is None
