"""阶段 4 S4-1：relay 写权限移交的单一写者 + fail-closed 开关 + 回执测试。

取证依据：
- ``docs/_draft_stage3_full_migration_design.md`` §1.4/§6.1（fencing/handoff/hash）
- ``docs/阶段B切换runbook.md`` §1（按端口停进程 + 双重确认 = 真互斥围栏）
- 用户拍板：cgo 作废，端口原子切换，写权限同窗口立即移交。
"""
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import writer_owner as wo  # noqa: E402


# ---- 切换开关：fail-closed 优先级 ----
def test_default_is_go_when_no_config():
    d = wo.parse_writer_config(None, None)
    assert d.owner == wo.OWNER_GO and d.reason == "fallback" and d.ok


def test_config_python_takeover():
    d = wo.parse_writer_config({"migration": {"writer": "python"}}, {})
    assert d.owner == wo.OWNER_PYTHON and d.reason == "config"


def test_env_override_beats_config():
    d = wo.parse_writer_config({"migration": {"writer": "python"}},
                               {"WB2A_RELAY_WRITER": "go"})
    assert d.owner == wo.OWNER_GO and d.reason == "env_override"


def test_kill_switch_forces_go_and_reports_orthogonal_field():
    d = wo.parse_writer_config({"migration": {"writer": "python"}},
                               {"WB2A_PY_TAKEOVER_KILL": "on"})
    assert d.owner == wo.OWNER_GO and d.kill_switch is True
    assert d.ok is True  # kill 是正交事实，不塞进 ok 分支吞掉


@pytest.mark.parametrize("bad", ["PYTHONX", "", 123, None, "java"])
def test_illegal_owner_falls_back_to_go(bad):
    d = wo.parse_writer_config({"migration": {"writer": bad}}, {})
    assert d.owner == wo.OWNER_GO


# ---- 写句柄自检：owner 不是自己拒绝写 ----
def test_assert_self_is_writer_ok():
    d = wo.parse_writer_config({"migration": {"writer": "python"}}, {})
    r = wo.assert_self_is_writer(d, "python")
    assert r.ok is True


def test_assert_self_is_writer_rejects_mismatch():
    d = wo.parse_writer_config({"migration": {"writer": "go"}}, {})
    r = wo.assert_self_is_writer(d, "python")
    assert r.ok is False and r.reason == "self_not_owner"


# ---- 单一写者不变式 ----
def test_single_writer_invariant():
    assert wo.check_single_writer([]) is True
    assert wo.check_single_writer(["go"]) is True
    assert wo.check_single_writer(["python"]) is True
    assert wo.check_single_writer(["go", "python"]) is False  # 双写窗口禁止
    assert wo.check_single_writer(["rogue"]) is False


# ---- 回执：只记 hash，不泄明文 ----
_SECRET_KEY = "sk-THIS-MUST-NEVER-APPEAR-IN-LOG"


def test_receipt_hash_only_no_secret_leak():
    state = ('{"endpoints":[{"keys":[{"key":"' + _SECRET_KEY + '"}]}]}').encode()
    r = wo.build_receipt(state, from_owner="go", to_owner="python",
                         state_file="data/relay.json", captured_at="2026-11-29T10:00:00Z")
    line = wo.receipt_log_line(r)
    assert _SECRET_KEY not in line
    assert "sha256=" in line and "go->python" in line
    assert r.in_memory_reset is True


def test_receipt_verify_ok():
    state = b'{"endpoints":[]}'
    r = wo.build_receipt(state, from_owner="go", to_owner="python",
                         state_file="data/relay.json", captured_at="t0")
    ok, why = wo.verify_receipt(vars(r), expect_state_bytes=state)
    assert ok is True and why == "ok"


def test_receipt_verify_tampered_state_fails():
    state = b'{"endpoints":[]}'
    r = wo.build_receipt(state, from_owner="go", to_owner="python",
                         state_file="data/relay.json", captured_at="t0")
    ok, why = wo.verify_receipt(vars(r), expect_state_bytes=b'{"endpoints":[changed]}')
    assert ok is False and why == "sha256_mismatch"


@pytest.mark.parametrize("mutate,why", [
    ({"schema_version": 99}, "bad_schema_version"),
    ({"to_owner": "rogue"}, "bad_owner"),
    ({"state_sha256": None}, "missing_sha256"),
])
def test_receipt_verify_malformed_fails(mutate, why):
    state = b'{}'
    r = wo.build_receipt(state, from_owner="go", to_owner="python",
                         state_file="data/relay.json", captured_at="t0")
    d = vars(r).copy()
    d.update(mutate)
    ok, got = wo.verify_receipt(d, expect_state_bytes=state)
    assert ok is False and got == why


def test_bad_owner_rejected_at_build():
    with pytest.raises(ValueError):
        wo.build_receipt(b"{}", from_owner="evil", to_owner="python",
                         state_file="f", captured_at="t")
