"""G1 冻结时钟守卫 + G12 配置串位守卫（Go↔Python 复原包 B，任务 #102）。

G1：生产装配（prod_server / prod_gateway 的 Pool、relay / pool 模块缺省）一律
SystemClock 真实时钟；FakeClock 只留测试面。守卫 = 时钟类型断言，防止生产再挂
冻结钟（冻结钟会把冷却判据钉死为永假、落盘时间戳污染成 2026-01 荒谬值）。

G12：relay 选号只读 providers.relay.selection_mode（缺省 sticky，对齐 Go
config.go:659-660 空→sticky；原 Python 空→round_robin 是反向差异）；
pool.selection_mode 归账号池语义（面板展示）；session_sticky 不参与选号。
验收双跑判据组合（session_sticky=false + pool=priority + providers.relay=
round_robin）：修复前启动即崩（priority 串进 relay 枚举 → RelayError），
修复后启动成功且同优先级键轮换。
"""
from __future__ import annotations

import json

import pytest

from python_migration.oracle.clock import FakeClock, SystemClock
from python_migration.unified_api import pool as pool_mod
from python_migration.unified_api import prod_config, prod_gateway, prod_server, relay


class _RO:
    """最小只读 FS 替身（exists/read_bytes 足够 Pool 装配）。"""

    def exists(self, path: str) -> bool:
        return False

    def read_bytes(self, path: str) -> bytes:
        return b"{}"


def _cfg(providers_relay: dict | None = None, session_sticky: bool = False) -> prod_config.ProdConfig:
    """验收双跑判据组合为底座；providers.relay / session_sticky 可覆写。"""
    relay_cfg = {"enabled": True, "state_file": "./data/relay.json"}
    relay_cfg.update(providers_relay or {})
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-guard-test",
        "aliases": {"m": {"providers": ["trae"]}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      "relay": relay_cfg},
        "pool": {"selection_mode": "priority"},
        "session_sticky": {"enabled": session_sticky},
    }).encode()
    return prod_config.load_prod_config(raw)


def _state_two_equal_keys() -> dict:
    keys = ("sk-aaa-0001", "sk-bbb-0002")
    return {"endpoints": [{
        "name": "up", "base_url": "https://up.example.com/v1", "model_map": {},
        "keys": [{"fingerprint": relay.fingerprint(k), "key": k,
                  "cool_until": "", "consec_fails": 0} for k in keys],
    }]}


# ---- G1：生产时钟守卫（生产 Pool 时钟类型断言防回归）----

def test_prod_server_pool_uses_system_clock():
    p = prod_server._make_pool(_cfg(), _RO(), is_writer=False)
    assert isinstance(p.clock, SystemClock) and not isinstance(p.clock, FakeClock)


def test_prod_server_pool_writer_mode_uses_system_clock():
    p = prod_server._make_pool(_cfg(), _RO(), is_writer=True)
    assert isinstance(p.clock, SystemClock) and not isinstance(p.clock, FakeClock)


def test_prod_gateway_pool_uses_system_clock():
    p = prod_gateway._make_pool(_cfg(), _RO(), _state_two_equal_keys())
    assert isinstance(p.clock, SystemClock) and not isinstance(p.clock, FakeClock)


def test_relay_pool_default_clock_is_system():
    assert isinstance(relay.Pool(relay.Options(state_file="")).clock, SystemClock)


def test_relay_quota_client_default_clock_is_system():
    assert isinstance(relay.QuotaClient("https://x.example.com/v1").clock, SystemClock)


def test_pool_module_default_clock_is_system():
    assert isinstance(pool_mod.Pool().clock, SystemClock)


def test_fake_clock_stays_in_test_surface():
    """冻结钟没有被禁用：测试面显式注入仍然生效（G1 只清生产装配）。"""
    c = FakeClock()
    p = relay.Pool(relay.Options(state_file=""), clock=c)
    assert p.clock is c


# ---- G12：配置取值守卫 ----

def test_relay_selection_mode_defaults_sticky():
    """providers.relay.selection_mode 缺省 → sticky（Go config.go:659-660）。"""
    assert prod_config.relay_selection_mode(_cfg()) == "sticky"


def test_relay_selection_mode_explicit_round_robin():
    cfg = _cfg(providers_relay={"selection_mode": "round_robin"})
    assert prod_config.relay_selection_mode(cfg) == "round_robin"


def test_relay_selection_mode_ignores_session_sticky():
    """session_sticky 不得参与选号：粘性开着也只认 providers.relay 的取值。"""
    cfg = _cfg(providers_relay={"selection_mode": "round_robin"}, session_sticky=True)
    assert prod_config.relay_selection_mode(cfg) == "round_robin"


def test_relay_selection_mode_never_takes_pool_value():
    """pool.selection_mode=priority 不进 relay 取值：缺省回 sticky 而非 priority。"""
    assert prod_config.relay_selection_mode(_cfg()) == "sticky"
    assert _cfg().pool.get("selection_mode") == "priority"  # 账号池语义原样保留


def test_normalize_options_empty_mode_defaults_sticky():
    """relay.Options 缺省翻正：空/空白 → sticky（原 round_robin 是反向差异）。"""
    assert relay.normalize_options(relay.Options()).selection_mode == "sticky"
    assert relay.normalize_options(relay.Options(selection_mode="  ")).selection_mode == "sticky"


def test_pool_priority_value_rejected_by_relay_enum():
    """串位防护网：priority 进 relay 枚举被大声拒绝（修复前的启动崩点原样保留）。"""
    with pytest.raises(relay.RelayError):
        relay.normalize_options(relay.Options(selection_mode="priority"))


def test_double_run_combo_starts_and_rotates():
    """验收双跑判据：修后启动成功且轮换（修复前该组合 RelayError 启动崩）。"""
    cfg = _cfg(providers_relay={"selection_mode": "round_robin"})
    p = prod_gateway._make_pool(_cfg(), _RO(), _state_two_equal_keys())
    p2 = prod_gateway._make_pool(cfg, _RO(), _state_two_equal_keys())
    assert p2.opts.selection_mode == "round_robin"
    fp_a = relay.fingerprint("sk-aaa-0001")
    fp_b = relay.fingerprint("sk-bbb-0002")
    fps = [p2.pick()["fp"] for _ in range(4)]
    assert fps == [fp_a, fp_b, fp_a, fp_b]
    assert p.opts.selection_mode == "sticky"  # 缺省 providers.relay → sticky


def test_double_run_panel_still_shows_pool_mode():
    """面板 selection_mode 仍显 priority：pool_selection_mode 账号池语义未动。"""
    cfg = _cfg(providers_relay={"selection_mode": "round_robin"})
    log = cfg.to_log()
    assert log["pool_selection_mode"] == "priority"
    assert log["relay_selection_mode"] == "round_robin"
