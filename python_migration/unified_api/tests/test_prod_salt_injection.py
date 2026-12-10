"""生产装配注入 deriveSalt 判据（2026-12-10 workbuddy 100% 502 根因）。

Go var deriveSalt = NewMessageID() 包初始化随机盐；Python 移植改为显式注入
（session_ids.set_salt_provider），但 prod_server.build_app_from_disk 从未调用 →
workbuddy_client.chat 调 session_ids.turn_request_id 抛 MissingPresetError →
被 dispatch_workbuddy 吞成 502/transient（chars=0）→ 该 provider 今日 101/101 全败。

本文件锁「生产装配补进程随机盐 + 不破坏未注入拒绝契约 + workbuddy 出站不再抛盐错」。
纯内存，零 I/O / 零真实上游（FakeTransport）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    auth, prod_transport, session_ids, testkit, workbuddy_client,
)

_BODY = (b'{"model":"deepseek-v4-flash","messages":'
         b'[{"role":"user","content":"hi"}]}')


@pytest.fixture(autouse=True)
def _restore_salt():
    """每用例隔离：保存原 provider，结束复原，避免污染 golden 关系断言。"""
    saved = testkit._salt_provider_peer() if hasattr(testkit, "_salt_provider_peer") else None
    before = session_ids._salt_provider
    yield
    session_ids.reset_salt_provider()
    session_ids._salt_provider = before


def test_v1_ensure_process_salt_idempotent():
    session_ids.reset_salt_provider()
    session_ids.ensure_process_salt()
    first = session_ids._salt_provider
    assert first is not None
    session_ids.ensure_process_salt()
    assert session_ids._salt_provider is first, "重复调用不得换盐（进程内稳定）"
    assert len(first.get()) == 32, "盐应与 Go NewMessageID 同形（32 hex 字节）"


def test_v2_ensure_does_not_override_injected():
    fixed = testkit.SaltProvider(b"fixed-salt-for-golden")
    session_ids.set_salt_provider(fixed)
    session_ids.ensure_process_salt()
    assert session_ids._salt_provider is fixed, "已注入固定盐不得被随机盐覆盖"


def test_v3_uninjected_still_rejects_after_reset():
    """不降判据：reset 后未注入仍抛 MissingPresetError（关系断言契约保留）。"""
    session_ids.ensure_process_salt()
    session_ids.reset_salt_provider()
    with pytest.raises(testkit.MissingPresetError):
        session_ids.request_id_for_key("conv-a")


def test_v4_workbuddy_chat_no_longer_raises_missing_salt():
    """workbuddy 出站：注入进程盐后不再抛盐错，返回真实 transport 响应。"""
    session_ids.reset_salt_provider()
    session_ids.ensure_process_salt()
    transport = prod_transport.RealHttpTransport(timeout_seconds=2)  # 不真发；下面用假 send
    from python_migration.unified_api import relay

    class _FakeTransport:
        def send(self, req):
            return relay.Response(200, b'{"choices":[{"message":{"content":"ok"}}]}',
                                  {"Content-Type": ["application/json"]})

    c = workbuddy_client.WorkBuddyClient(_FakeTransport())
    a = auth.Auth()
    a.uid = "u1"
    a.realm = "cn"
    # 显式 conversation_id 让 chat 走 turn_request_id 分支
    resp = c.chat(a, _BODY, conversation_id="conv-1")
    assert resp.status == 200, "workbuddy 出站不应因缺盐抛异常"


def test_v5_prod_server_wires_ensure_process_salt():
    """生产装配源码必须调用 ensure_process_salt（防再次漏接）。"""
    src = (_ROOT / "python_migration/unified_api/prod_server.py").read_text(encoding="utf-8")
    assert "ensure_process_salt()" in src, "prod_server 未注入进程盐，workbuddy 必 502"
