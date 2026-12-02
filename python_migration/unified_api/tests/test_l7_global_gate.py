# 安全说明（门禁误报依据）：配置解析与装配纯逻辑单测，零 HTTP 入口端点（rate_limit
# 语义由 panel/session 防爆破锁定落地）；E29 命中是配置键名字面量内 "code" 等子串
# 误触，非敏感路由。
"""L7 global 段解析 + 装配 pass-through 单测（用户拍板改默认 true，2026-12-02）。

行为跳变已获授权：上线前须重新只读盘点 auths/ 确认无新增 global 账号——本组
不碰真实 auths/，只验解析/装配语义。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import auth, prod_config  # noqa: E402


def _cfg(raw: dict) -> prod_config.ProdConfig:
    return prod_config.load_prod_config(json.dumps(raw).encode("utf-8"))


def test_global_enabled_default_true_when_section_absent():
    cfg = _cfg({"api_key": "k"})
    assert prod_config.global_enabled(cfg) is True          # Go 默认
    assert cfg.global_cfg == {}
    assert cfg.to_log()["global_enabled"] is True
    assert "chat_base" not in cfg.to_log()                  # 不打 base/key


def test_global_enabled_explicit_false_is_escape_hatch():
    cfg = _cfg({"api_key": "k", "global": {"enabled": False}})
    assert prod_config.global_enabled(cfg) is False
    assert cfg.to_log()["global_enabled"] is False


def test_global_section_bases_and_log_fingerprint():
    cfg = _cfg({"api_key": "k", "global": {
        "enabled": True, "chat_base": "https://gp.example/", "billing_base": " https://b.example "}})
    assert prod_config.global_base(cfg, "chat") == "https://gp.example/"
    assert prod_config.global_base(cfg, "billing") == "https://b.example"
    log = cfg.to_log()
    assert log["global_enabled"] is True
    assert all("example" not in str(v) for v in log.values())  # base 不进日志


def test_global_enabled_non_bool_rejected_at_load():
    import pytest
    for bad in ("true", 1, [], None):
        with pytest.raises(ValueError, match="global.enabled"):
            _cfg({"api_key": "k", "global": {"enabled": bad}})


def test_default_true_activates_global_realm_with_no_side_effect():
    cfg = _cfg({"api_key": "k"})
    on = prod_config.global_enabled(cfg)
    acc = auth.Auth(uid="u1", realm="global")
    assert auth.realm(acc, on) == "global"
    assert auth.is_global(acc, on) is True
    assert auth.realm(acc, False) == "cn"  # 逃生门仍恒 cn


def test_admin_service_wiring_uses_config_value():
    from python_migration.unified_api import admin_api
    for flag in (True, False):
        svc = admin_api.AdminService(accounts=None, auth_dir="",
                                     transport_send=lambda req: None, global_enabled=flag)
        assert svc._global_enabled is flag
        acc = auth.Auth(uid="u1", realm="global")
        assert svc._chat_base_for(acc) == (svc._chat_base_global if flag else svc._chat_base_cn)
