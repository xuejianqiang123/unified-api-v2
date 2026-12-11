"""豆包会话连续性无状态重放判据（2026-12-11 路线 B，社区 ThinkLoop-Zero）。

锁定：
- V1 折叠：system + 多轮历史 + 当前 user 全在文本里，带角色标签；
- V2 最近 N 条：超 N 轮时最老丢弃、当前 user 必在；
- V3 超长截断：中文大文本 → ≤max_bytes 且当前 user 完整不截断；
- V4 content 数组形态（text/input_text part）正确提取；
- V5 dispatch 主路径：sidecar payload.text 含历史（不只最后一条）。

V6 真机两轮对话单独验证（需真实账号 + sidecar，消耗积分，见会话记录）。
"""
from __future__ import annotations

import json

from python_migration.unified_api import doubao_client as dc, relay

_SSE = (b'data: event: CHUNK_DELTA\\ndata: {"text":"ok"}\\n\\n\n'
        b'data: event: SSE_REPLY_END\\ndata: {"end_type":1,"conversation_id":"cid-new"}\\n\\n\n'
        b'data: [DONE]\n\n')


def _body(msgs):
    return json.dumps({"model": "deepseek-v4-flash", "messages": msgs},
                      ensure_ascii=False).encode()


# ---- V1 折叠全量 ----
def test_v1_folds_all_roles_with_labels():
    b = _body([
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "记住742"},
        {"role": "assistant", "content": "记住了"},
        {"role": "user", "content": "数字是多少"},
    ])
    out = dc.build_history_prompt(b)
    assert "【系统设定】你是助手" in out
    assert "【对话历史】" in out
    assert "用户: 记住742" in out
    assert "助手: 记住了" in out
    assert "【当前问题】数字是多少" in out
    # 当前 user 不在历史段重复出现（去重按下标）
    hist = out.split("【对话历史】")[1].split("【当前问题】")[0]
    assert "数字是多少" not in hist, "当前问题不应在历史段重复"


# ---- V2 最近 N 条 ----
def test_v2_keeps_only_recent_turns():
    msgs = [{"role": "system", "content": "sys"}]
    msgs += [{"role": "user", "content": f"旧问题{i}"} for i in range(15)]
    msgs += [{"role": "user", "content": "当前问题"}]
    out = dc.build_history_prompt(_body(msgs), max_turns=3)
    assert "旧问题0" not in out and "旧问题11" not in out, "最老历史应丢弃"
    assert "旧问题14" in out, "最近历史应保留"
    assert "【当前问题】当前问题" in out
    assert out.count("用户: 旧问题") == 3, "只保留 max_turns=3 条历史"


# ---- V3 超长截断 ----
def test_v3_byte_budget_keeps_current_user():
    big = "长" * 40000  # 12 万字节，远超预算
    b = _body([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": big},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "当前关键问题"},
    ])
    out = dc.build_history_prompt(b, max_bytes=3000)
    assert len(out.encode("utf-8")) <= 3000 + 100, f"应受字节预算约束: {len(out.encode())}"
    assert "【当前问题】当前关键问题" in out, "当前 user 绝不截断"
    assert "…前文已省略" in out, "超限应有省略标记"


# ---- V4 数组 content ----
def test_v4_array_content_parts():
    b = _body([
        {"role": "user", "content": [{"type": "text", "text": "数组历史"}]},
        {"role": "assistant", "content": [{"type": "input_text", "text": "数组回答"}]},
        {"role": "user", "content": [{"type": "text", "text": "数组当前"}]},
    ])
    out = dc.build_history_prompt(b)
    assert "用户: 数组历史" in out
    assert "助手: 数组回答" in out
    assert "【当前问题】数组当前" in out


# ---- V5 dispatch 主路径 ----
def test_v5_dispatch_sends_history_in_text():
    sent = []

    class SpyTransport:
        def send(self, req):
            sent.append(json.loads(req.body))
            return relay.Response(200, _SSE, {"Content-Type": ["text/event-stream"]})

    client = dc.DoubaoClient(SpyTransport())
    acc = {"name": "local", "cookie": "sessionid=x"}
    b = _body([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "历史问题"},
        {"role": "assistant", "content": "历史回答"},
        {"role": "user", "content": "当前问题"},
    ])
    out = dc.dispatch_doubao(client, acc, b, "application/json", "doubao", "a", model="m")
    assert out is not None and out.ok
    text = sent[0]["text"]
    assert "历史问题" in text and "历史回答" in text, f"sidecar 应收到历史: {text}"
    assert "【当前问题】当前问题" in text
