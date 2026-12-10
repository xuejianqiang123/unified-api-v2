"""会话 TTL 收紧判据（Validation-First，2026-12-10，性能诊断 B）。

现场：loomy 对话 prompt_tokens=9622（用户仅发两字），根因之一是 ``conversationId``
复用长会话——上游按会话恢复历史上下文，prompt 随轮次膨胀、生成时间线性增长。
``ConversationStore`` 默认 TTL=14d 过长，且生产装配 ``prod_gateway`` 未注入 TTL，
走死默认值。目标：默认 TTL 收紧到 6h，且装配处显式使用配置/常量值（可审计）。

判据（可变红）：
- V1：默认 TTL 收紧（≤ 6h），旧 14d 必须变红。
- V2：装配处不再走裸默认值（prod_gateway 源码级断言注入 ttl_seconds 或常量）。
- V3：过期会话不复用（TTL 到点后 get 返回空）。
- V4：未过期会话正常复用（不因收紧误伤短会话）。
- V5：ttl_seconds<=0 仍表"永不过期"（保真既有语义）。
"""
from __future__ import annotations

import inspect
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import loomy_client, prod_gateway  # noqa: E402


def _default_ttl() -> int:
    sig = inspect.signature(loomy_client.ConversationStore.__init__)
    return int(sig.parameters["ttl_seconds"].default)


def test_v1_default_ttl_tightened_to_six_hours():
    """默认 TTL 必须收紧到 ≤6h（旧 14d=1209600 会红）。"""
    ttl = _default_ttl()
    assert ttl <= 6 * 3600, f"默认 TTL {ttl}s 仍过长（应 ≤6h=21600s）"


def test_v2_prod_gateway_injects_ttl_explicitly():
    """生产装配必须显式注入 ttl_seconds，不得走裸默认（可审计、可调）。"""
    src = inspect.getsource(prod_gateway.build_prod_app)
    lines = src.splitlines()
    idxs = [i for i, ln in enumerate(lines) if "loomy_client.ConversationStore(" in ln]
    assert idxs, "未找到 loomy ConversationStore 装配行"
    # 装配调用必须带 ttl_seconds 参数（显式值或常量），裸默认不可审计。
    # 跨 3 行窗口扫描，避免对参数换行格式过敏（源码级判据只锁语义不锁排版）。
    i = idxs[0]
    window = "\n".join(lines[i:i + 4])
    assert "ttl_seconds" in window, \
        "prod_gateway 装配 loomy ConversationStore 未注入 ttl_seconds（仍走死默认）"


def test_v3_expired_session_not_reused(tmp_path: Path):
    """TTL 到点后会话 id 不再复用（避免长会话 prompt 膨胀）。"""
    st = loomy_client.ConversationStore(tmp_path / "c.json", ttl_seconds=1)
    st.set("s", "m", "acc", "conv-old")
    assert st.get("s", "m", "acc") == "conv-old"
    # 直接改写入时间为 2s 前，避开 sleep
    import json
    data = json.loads((tmp_path / "c.json").read_text(encoding="utf-8"))
    key = "s|m|acc"
    data[key]["updated_at"] = int(time.time()) - 2
    (tmp_path / "c.json").write_text(json.dumps(data), encoding="utf-8")
    assert st.get("s", "m", "acc") == "", "过期会话仍被复用"


def test_v4_fresh_session_reused(tmp_path: Path):
    """收紧后未过期会话仍正常复用（不误伤短对话）。"""
    st = loomy_client.ConversationStore(tmp_path / "c.json", ttl_seconds=21600)
    st.set("s", "m", "acc", "conv-fresh")
    assert st.get("s", "m", "acc") == "conv-fresh"


def test_v5_nonpositive_ttl_never_expires(tmp_path: Path):
    """ttl_seconds<=0 仍表示永不过期（保真既有语义，不被收紧误改）。"""
    st = loomy_client.ConversationStore(tmp_path / "c.json", ttl_seconds=0)
    st.set("s", "m", "acc", "conv-forever")
    assert st.get("s", "m", "acc") == "conv-forever"
