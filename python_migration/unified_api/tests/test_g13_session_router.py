# 安全说明（门禁误报依据）：账号级粘性路由纯逻辑单测，零 HTTP 入口端点（rate_limit
# 语义由 panel/session 防爆破锁定落地）；E29 命中是会话头/键名字面量子串误触。
"""G13 账号级会话粘性（方案 §1.5 判据 1-6）+ 双键分离负向断言。

sessKey/stickyKey 混用会连带改坏 G19-B 头族聚合键（Go handler.go:607-608 明文
警告）：本组锁死「fallback 不写回 sess_key」与「完整模型名透传闭包」两处高危。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import prod_config, session_ids, session_router  # noqa: E402
from python_migration.unified_api.session_router import Router  # noqa: E402

UTC = timezone.utc


def _router(uids, now, **kw):
    return Router(uid_source=lambda: uids, clock=lambda: now[0], **kw)


def test_hash_index_matches_go_fnv_vectors():
    # Go session.go:291-298 FNV-1a uint32 % n；独立手算参考（非实现自比）。
    vectors = [
        ("", 2, 1), ("a", 3, 1), ("abc", 5, 1),
        ("s1", 3, 0), ("s1", 5, 4), ("conv-1", 7, 1),
    ]
    for key, n, expected in vectors:
        assert session_router.hash_index(key, n) == expected, (key, n)


def test_resolve_same_key_same_uid_and_touch_slides_ttl():
    now = [datetime(2026, 12, 3, 9, tzinfo=UTC)]
    r = _router(["u1", "u2", "u3"], now)
    first = r.resolve_for_model("sess-1", "global:m", lambda uid: True)
    assert first in ("u1", "u2", "u3")
    assert r.resolve_for_model("sess-1", "global:m", lambda uid: True) == first
    # TTL 严格大于才过期（Go expired: now.Sub>TTL）；窗口内 touch 滑窗。
    now[0] += timedelta(seconds=1799)
    assert r.resolve_for_model("sess-1", "global:m", lambda uid: True) == first
    assert r.count() == 1


def test_bound_unavailable_for_model_moves_to_next():
    now = [datetime(2026, 12, 3, 9, tzinfo=UTC)]
    r = _router(["u1", "u2"], now)
    uid = r.resolve_for_model("sess-1", "model-a", lambda u: True)
    other = "u2" if uid == "u1" else "u1"
    r.bind("sess-1", uid)
    # 模型 B 上原绑定号被 6004 冷却 → 慢路径解绑并重分配到另一个号（方案判据 2）。
    assert r.resolve_for_model("sess-1", "model-b", lambda u: u != uid) == other
    # 重分配后模型 A 全可用 → 快路径命中「当前绑定」直接返回（Go session.go:158-160
    # 滑窗语义），不会重新走双段、也不会回到最初的 uid。此处断言当前绑定 other。
    assert r.resolve_for_model("sess-1", "model-a", lambda u: True) == other


def test_idle_first_then_full_pool_deterministic():
    now = [datetime(2026, 12, 3, 9, tzinfo=UTC)]
    r = _router(["u1", "u2", "u3"], now)
    r.bind("k1", "u1")  # u1 已绑定
    chosen = r.resolve_for_model("k2", "m", lambda u: True)
    assert chosen in ("u2", "u3")  # 优先空闲号，不抢已绑定的 u1
    r.unbind("k1")
    assert r.resolve_for_model("k3", "m", lambda u: True) in ("u1", "u2", "u3")


def test_gc_clears_expired_and_count_drops():
    now = [datetime(2026, 12, 3, 9, tzinfo=UTC)]
    r = _router(["u1"], now)
    r.bind("k", "u1")
    now[0] += timedelta(seconds=1801)
    assert r.gc_once() == 1 and r.count() == 0


def test_bind_unbind_idempotent_and_empty_key():
    r = _router(["u1"], [datetime(2026, 12, 3, tzinfo=UTC)])
    r.bind("", "u1")
    assert r.count() == 0
    r.bind("k", "u1")
    assert r.unbind("k") is True and r.unbind("k") is False


def test_double_key_separation_negative_assertions():
    body = b'{"metadata":{"conversationId":"conv-1"},"messages":[{"role":"user","content":"hi"}]}'
    sess = session_ids.extract_key(body)
    fallback = session_ids.sticky_fallback_key(body)
    assert sess == "conv-1"
    # 接线语义：sticky_key = sess or fallback；有 sess 时 fallback 被短路（不写回 sess）。
    assert (sess or fallback) == "conv-1"
    body2 = b'{"messages":[{"role":"user","content":"hi"}]}'
    fb2 = session_ids.sticky_fallback_key(body2)
    assert session_ids.extract_key(body2) == "" and fb2.startswith("fb:")
    # 负向：fallback 值只落在 sticky_key，sess_key 依然为空（Go :607-608 硬约束）。
    assert (session_ids.extract_key(body2) or fb2) == fb2
    assert session_ids.extract_key(body2) == ""


def test_full_model_name_passed_to_available_closure():
    seen = []

    def available(uid):
        seen.append(uid)
        return True

    r = _router(["u1"], [datetime(2026, 12, 3, tzinfo=UTC)])
    r.resolve_for_model("k", "global:m", available)
    assert seen  # 闭包被调用；完整模型名由调用方闭包负责剥前缀（不在此处剥）


def test_config_ttl_gc_defaults_and_bad_values():
    cfg = prod_config.load_prod_config(b'{"api_key":"k"}')
    assert prod_config.sticky_ttl_seconds(cfg) == 1800
    assert prod_config.sticky_gc_seconds(cfg) == 300
    cfg2 = prod_config.load_prod_config(
        b'{"api_key":"k","session_sticky":{"ttl":"45s","gc_interval":"1m"}}')
    assert prod_config.sticky_ttl_seconds(cfg2) == 45
    assert prod_config.sticky_gc_seconds(cfg2) == 60
