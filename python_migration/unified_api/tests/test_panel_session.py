"""面板会话纯逻辑测试（契约 表二）：凭据校验 / token 签发过期撤销 / 防暴力破解。

全部注入时钟与 sleep，不依赖真实时间；不碰磁盘。
"""
from __future__ import annotations

import re

from python_migration.unified_api.panel.session import (
    COOKIE_NAME, PanelAuth, SessionStore, token_fp,
)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class FakeNow:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _store(now: FakeNow | None = None, **kw) -> SessionStore:
    return SessionStore(now=now or FakeNow(), **kw)


# ---- 凭据解析与校验 ----

def test_parse_valid_credentials():
    auth = PanelAuth.parse("admin:8093252e88aefe8358293b10")
    assert auth.enabled and auth.username == "admin"
    assert auth.password == "8093252e88aefe8358293b10"


def test_parse_splits_on_first_colon_only():
    auth = PanelAuth.parse("admin:pw:with:colons")
    assert auth.username == "admin" and auth.password == "pw:with:colons"


def test_parse_missing_or_malformed_is_disabled_fail_closed():
    for raw in (None, "", "   ", "admin", "admin:", ":pw", 123, {"a": 1}):
        auth = PanelAuth.parse(raw)
        assert auth.enabled is False and auth.reason, raw
        assert auth.password == ""  # 绝不回退默认口令


def test_check_matches_both_fields_and_always_delays():
    auth = PanelAuth.parse("admin:pw123")
    sleeps: list[float] = []
    assert auth.check("admin", "pw123", sleep=sleeps.append) is True
    assert auth.check("admin", "WRONG", sleep=sleeps.append) is False
    assert auth.check("root", "pw123", sleep=sleeps.append) is False
    assert sleeps == [0.1, 0.1, 0.1]  # 成功/失败同样固定延迟（不泄漏时序）


# ---- token 签发 / 校验 / 撤销 ----

def test_cookie_name_is_contract_value():
    assert COOKIE_NAME == "wb2api_panel"


def test_token_fp_is_sha256_hex_with_stable_slices():
    fp = token_fp("abc")
    assert _HEX64.match(fp)
    assert token_fp("abc") == fp and token_fp("abd") != fp


def test_issue_new_token_every_login_anti_fixation():
    store = _store()
    t1, r1 = store.issue("127.0.0.1")
    t2, r2 = store.issue("127.0.0.1")
    assert t1 != t2
    assert r1["token_fp"] == token_fp(t1)[:16] and r2["token_fp"] == token_fp(t2)[:16]
    assert r1["remote"] == "127.0.0.1"


def test_issue_evicts_oldest_beyond_max_sessions():
    now = FakeNow()
    store = _store(now, max_sessions=5)
    tokens = [store.issue("ip")[0] for _ in range(6)]
    assert store.count() == 5
    assert store.validate(tokens[0]) is None  # 最旧被踢
    assert store.validate(tokens[5]) is not None


def test_validate_sliding_renews_idle_window():
    now = FakeNow()
    store = _store(now, idle_s=7200)  # 显式旧口径锁滑动机制（默认已改长期，产品决策）
    token, _ = store.issue()
    now.t += 7000  # < 空闲 2h
    assert store.validate(token) is not None
    now.t += 7000  # 距上次 validate 7000s：滑动续期后仍未过期
    assert store.validate(token) is not None


def test_validate_idle_expiry_after_2h():
    now = FakeNow()
    store = _store(now, idle_s=7200)  # 显式旧口径锁过期机制
    token, _ = store.issue()
    now.t += 7200.5
    assert store.validate(token) is None
    assert store.count() == 0  # 过期即删


def test_validate_absolute_expiry_after_24h_even_if_active():
    now = FakeNow()
    # 显式旧口径（idle 100000 隔离空闲窗，absolute 86400）专测绝对过期机制
    store = _store(now, idle_s=100000, absolute_s=86400)
    token, rec = store.issue()
    now.t += 86400 - 1
    assert store.validate(token) is not None  # 24h 内活跃仍有效
    now.t += 2
    assert store.validate(token) is None and store.count() == 0


def test_validate_unknown_or_empty_token():
    store = _store()
    store.issue()
    assert store.validate("") is None
    assert store.validate("no-such-token") is None


def test_effective_expires_at_is_min_of_absolute_and_idle():
    now = FakeNow()
    store = _store(now, idle_s=7200, absolute_s=86400)  # 显式旧口径锁 min 机制
    _, rec = store.issue()
    assert store.effective_expires_at(rec) == now.t + 7200  # 空闲窗 2h 先于绝对 24h
    rec["last_seen_at"] = now.t + 80000
    assert store.effective_expires_at(rec) == rec["expires_at"]  # 绝对窗兜底


def test_revoke_makes_token_really_invalid():
    store = _store()
    token, _ = store.issue()
    assert store.revoke(token) is True
    assert store.validate(token) is None  # 登出必须真失效
    assert store.revoke(token) is False


# ---- 防暴力破解（per-IP + 全局双维度）----

def test_five_failures_lock_60s_with_retry_after():
    now = FakeNow()
    store = _store(now)
    for _ in range(5):
        store.note_failure("1.2.3.4")
    wait = store.retry_after("1.2.3.4")
    assert wait is not None and 59 <= wait <= 60
    assert store.retry_after("5.6.7.8") is not None  # 全局维度也锁


def test_lock_doubles_exponentially_and_caps_15min():
    now = FakeNow()
    store = _store(now)
    seq = []
    for _ in range(5):  # 5 轮 × 5 次失败：60 → 120 → 240 → 480 → 900（封顶）
        for _ in range(5):
            store.note_failure("1.2.3.4")
        seq.append(store.retry_after("1.2.3.4"))
        now.t += seq[-1] or 0  # 走到解锁，计数已清零、锁代数保留
    assert seq == [60, 120, 240, 480, 900]
    for _ in range(25):  # 再犯也不超 15min
        store.note_failure("1.2.3.4")
    now.t += 1
    assert (store.retry_after("1.2.3.4") or 0) <= 900


def test_success_clears_both_scopes():
    now = FakeNow()
    store = _store(now)
    for _ in range(5):
        store.note_failure("1.2.3.4")
    assert store.retry_after("1.2.3.4") is not None
    store.note_success("1.2.3.4")
    assert store.retry_after("1.2.3.4") is None
    assert store.retry_after("5.6.7.8") is None  # 全局维度同时清零


def test_retry_after_none_when_not_locked():
    store = _store()
    store.note_failure("1.2.3.4")
    assert store.retry_after("1.2.3.4") is None
