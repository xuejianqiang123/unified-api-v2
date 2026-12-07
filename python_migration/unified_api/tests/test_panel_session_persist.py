"""面板会话持久化测试（2026-12-07 长期会话）：跨实例回载 / 撤销同步 / 明文不落盘。

与 test_panel_session.py（纯逻辑、不碰磁盘）分层：本文件专测 persist_path 落盘行为，
全部 tmp_path 隔离，绝不指向真实 data/panel_sessions.json。
"""
from __future__ import annotations

import json

from python_migration.unified_api.panel import session as session_mod
from python_migration.unified_api.panel.session import SessionStore, token_fp


class FakeNow:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _store(path, now=None, **kw) -> SessionStore:
    return SessionStore(now=now or FakeNow(), persist_path=str(path), **kw)


def test_persist_issue_survives_new_instance(tmp_path):
    """登录一次 → 服务重启（新实例回载）→ 旧 cookie 仍有效：本地部署免频繁重登。"""
    p = tmp_path / "panel_sessions.json"
    token, _ = _store(p).issue("127.0.0.1")
    again = _store(p)  # 模拟进程重启
    assert again.validate(token) is not None, "🔴 重启后会话丢失（持久化失效）"
    assert again.count() == 1


def test_persist_revoke_removes_across_instances(tmp_path):
    """登出必须跨重启真失效：revoke 落盘 → 新实例回载后旧 token 拒绝。"""
    p = tmp_path / "panel_sessions.json"
    s1 = _store(p)
    token, _ = s1.issue()
    assert s1.revoke(token) is True
    s2 = _store(p)
    assert s2.validate(token) is None, "🔴 登出后重启复活（撤销未落盘）"
    assert s2.count() == 0


def test_persist_file_never_contains_plaintext_token(tmp_path):
    """安全锁：落盘只存 fp16 与元数据，明文 token 绝不进文件（文件泄露不可重放）。"""
    p = tmp_path / "panel_sessions.json"
    token, rec = _store(p).issue("10.0.0.1")
    raw = p.read_text(encoding="utf-8")
    assert token not in raw, "🔴 明文 token 落盘"
    doc = json.loads(raw)
    (fp, stored), = doc["sessions"].items()
    assert fp == token_fp(token)[:16] and stored["token_fp"] == fp
    assert set(stored) <= {"token_fp", "created_at", "last_seen_at", "expires_at", "remote"}


def test_persist_tolerates_corrupt_or_missing_file(tmp_path):
    """坏文件/缺文件 → 空表起步不炸启动（fail-soft：登录可重建会话）。"""
    p = tmp_path / "panel_sessions.json"
    p.write_text("{not json", encoding="utf-8")
    s = _store(p)
    assert s.count() == 0
    token, _ = s.issue()
    assert s.validate(token) is not None
    assert _store(tmp_path / "nope" / "x.json").count() == 0  # 目录不存在也不炸


def test_no_persist_path_stays_disk_free(tmp_path, monkeypatch):
    """缺省（persist_path=None）保持纯逻辑不碰磁盘——test_panel_session 纪律不变。"""
    def _boom(*a, **kw):
        raise AssertionError("🔴 缺省 store 不得触盘")
    monkeypatch.setattr(session_mod.os, "replace", _boom)
    s = SessionStore(now=FakeNow())
    token, _ = s.issue()
    assert s.validate(token) is not None and s.revoke(token) is True


def test_default_ttls_are_long_term_contract():
    """产品契约锁（2026-12-07 用户明令「改永久」）：默认会话长期有效、上限宽松。
    🔴 失效注入：把 ABSOLUTE_TTL_S/IDLE_TTL_S 改回 24h/2h → 红。"""
    assert session_mod.ABSOLUTE_TTL_S >= 3000 * 86400, "绝对窗须长期（≥3000 天）"
    assert session_mod.IDLE_TTL_S >= 3000 * 86400, "闲置窗须长期（≥3000 天）"
    assert session_mod.MAX_SESSIONS >= 10, "长期会话上限须宽松（≥10）"


def test_default_store_persists_via_gate_default(tmp_path):
    """build_panel_state 缺省 store 必须带持久化（gate 装配口径）：重启不掉登录。"""
    from python_migration.unified_api.panel.gate import build_panel_state

    class _Cfg:
        panel = {"enabled": True, "auth": "admin:pw"}
        listen = "127.0.0.1:8900"

    state = build_panel_state(_Cfg(), base=tmp_path)
    token, _ = state.store.issue("127.0.0.1")
    p = tmp_path / "data" / "panel_sessions.json"
    assert p.exists(), "🔴 gate 缺省 store 未落盘"
    state2 = build_panel_state(_Cfg(), base=tmp_path)
    assert state2.store.validate(token) is not None, "🔴 gate 重启语义丢会话"
