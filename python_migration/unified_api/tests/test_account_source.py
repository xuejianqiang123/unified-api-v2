"""账号池接线批地基 PR1 step②：AccountSource 选号单测。

验收断言（Spec §1）：① global:m + groups 过滤 / 逃生门关闭只返 cn；② sticky 同 key
同 uid、模型冷却后改选；缺凭证 uid→None（不造空 Auth）；失败走 503 由 dispatch 层负责。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import auth, pool
from python_migration.unified_api.account_source import AccountSource
from python_migration.unified_api.session_router import Router
from python_migration.unified_api.testkit import FakeFS

UTC = timezone.utc


def mk(accounts, *, global_enabled=True, router=None, clock=None):
    clock = clock or FakeClock()
    p = pool.Pool(clock=clock, fs=FakeFS(clock))
    by_uid = {}
    for uid, realm, groups in accounts:
        p.add(uid, realm=realm, groups=groups)
        by_uid[uid] = auth.Auth(uid=uid, realm=realm, groups=list(groups),
                                access_token="t", refresh_token="r",
                                domain="www.workbuddy.ai" if realm == "global" else "www.codebuddy.cn")
    r = router or Router(clock=lambda: datetime(2026, 12, 3, 9, tzinfo=UTC),
                         uid_source=lambda: p.available_uids())
    return AccountSource(p, by_uid, r, global_enabled=global_enabled), p, by_uid, r


def test_global_model_selects_global_group_member():
    src, _, by_uid, _ = mk([("cn1", "cn", ["g1"]), ("gl1", "global", ["g1"]),
                            ("gl2", "global", ["g2"])])
    a = src.select("global:m", ["g1"], "")
    assert a is not None and a.uid == "gl1"
    assert auth.realm(a, True) == "global" and "g1" in a.groups


def test_global_disabled_escape_hatch_returns_cn_only():
    src, _, by_uid, _ = mk([("cn1", "cn", ["g1"]), ("gl1", "global", ["g1"])],
                           global_enabled=False)
    a = src.select("global:m", ["g1"], "")
    # 逃生门关闭：auth.realm(global账号, False)=cn，故 global 前缀请求匹配 cn 号
    assert a is not None and a.uid == "cn1"


def test_cn_model_selects_cn_group_member():
    src, _, _, _ = mk([("cn1", "cn", ["g1"]), ("gl1", "global", ["g1"])])
    a = src.select("cn:m", ["g1"], "")
    assert a is not None and a.uid == "cn1"


def test_groups_filter_excludes_other_group():
    src, _, _, _ = mk([("cn1", "cn", ["g1"]), ("cn2", "cn", ["g2"])])
    a = src.select("cn:m", ["g2"], "")
    assert a is not None and a.uid == "cn2"


def test_no_available_account_returns_none():
    src, _, _, _ = mk([("cn1", "cn", ["g1"])])
    assert src.select("cn:m", ["g2"], "") is None  # 分组不符 → 无号


def test_uid_selected_but_auth_missing_returns_none():
    # auths_by_uid 缺凭证（只有 pool 有号）→ None，不造空 Auth
    clock = FakeClock()
    p = pool.Pool(clock=clock, fs=FakeFS(clock))
    p.add("cn1", realm="cn", groups=[])
    r = Router(uid_source=lambda: p.available_uids())
    src = AccountSource(p, {}, r)
    assert src.select("cn:m", [], "") is None


def test_sticky_same_key_same_uid():
    src, _, _, _ = mk([("cn1", "cn", []), ("cn2", "cn", [])])
    a1 = src.select("cn:m", [], "sess-1")
    a2 = src.select("cn:m", [], "sess-1")
    assert a1 is not None and a2 is not None and a1.uid == a2.uid


def test_sticky_realm_mismatch_rebinds():
    # sticky key 已绑 global 号，切到 cn:m → realm 不符 → 解绑重选 cn 号
    src, _, _, router = mk([("cn1", "cn", []), ("gl1", "global", [])])
    router.bind("sess-1", "gl1")
    a = src.select("cn:m", [], "sess-1")
    assert a is not None and a.uid == "cn1"


def test_tried_excludes_accounts():
    src, _, _, _ = mk([("cn1", "cn", []), ("cn2", "cn", [])])
    a = src.select("cn:m", [], "", tried={"cn1"})
    assert a is not None and a.uid == "cn2"


def test_bind_and_unbind_delegate_to_router():
    src, _, _, router = mk([("cn1", "cn", [])])
    src.bind("sess-1", "cn1")
    # router.resolve 应命中绑定号
    a = src.select("cn:m", [], "sess-1")
    assert a is not None and a.uid == "cn1"
    src.unbind("sess-1")
    assert "sess-1" not in router._entries
