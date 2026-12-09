"""实时使用「账号」列修复判据：codearts/workbuddy 的分发必须带出账号标识。

根因（2026-12-09 截图取证）：流水写者 activity_log 支持 account 字段，_rec_account
也消费 outcome.account；但 dispatch_codearts / dispatch_workbuddy 构造 DispatchOutcome
时从不传 account，而 loomy/doubao 早已传（acc_name / account.name）。于是 codearts
请求流水省略 account 键，前端 renderRecent 按规则显「—」。

判据：
- V1 codearts 成功分支带 cred.name；V2 codearts 502 失败分支不泄露凭据；
- V3 workbuddy 成功分支带 uid/nickname 标识（非密钥）；
- V4 _rec_account 从 outcome.account 取值（含 relay/trae 回归）；
- V5 make_recorder 把 account 落到 activity_log.record；
- V6 build_line 保留 account 键（字段序契约回归）；
- V7 端到端：dispatch → rec → 落盘行有 account，且不出现 AK/SK/token。
"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.unified_api import activity_log, chat_core, codearts_client, relay
from python_migration.unified_api.prod_dispatch import DispatchOutcome


class _Resp:
    status = 200
    body = b'data:{"choices":[{"delta":{"content":"ok"}}]}\n\n'
    headers = {"Content-Type": ["text/event-stream"]}


class _CA:
    def chat(self, cred, body, accept, model=""):
        return _Resp()


class _Faulty:
    def chat(self, cred, body, accept, model=""):
        raise RuntimeError("boom")


def _cred(name="hw0600921486850"):
    return {"name": name, "access_key_id": "AK-SECRET", "secret_access_key": "SK-SECRET",
            "security_token": "STS-SECRET", "expires_at": "2099-01-01T00:00:00Z"}


def test_v1_codearts_outcome_carries_account_name():
    out = codearts_client.dispatch_codearts(_CA(), _cred("codearts"), b"{}", "",
                                            "codearts", "a")
    assert out is not None and out.ok
    assert out.account == "codearts"


def test_v2_codearts_failure_no_credential_leak():
    out = codearts_client.dispatch_codearts(_Faulty(), _cred("codearts"), b"{}", "",
                                            "codearts", "a")
    assert out is not None and out.status == 502
    assert "AK-SECRET" not in out.account and "SK-SECRET" not in out.account


def test_v3_workbuddy_outcome_carries_account_label():
    from python_migration.unified_api import auth, workbuddy_client as wc

    class _WB:
        def chat(self, account, body, accept=""):
            return _Resp()

    acc = auth.Auth(uid="u-123", nickname="wb-号")
    out = wc.dispatch_workbuddy(_WB(), acc, b"{}", "", "workbuddy", "a")
    assert out is not None and out.ok
    assert "u-123" in out.account and "wb-号" in out.account


def test_v4_rec_account_reads_outcome_and_regression():
    class _Pool:
        def label_of(self, key):
            return "relay-label:" + key

    class _Client:
        def pool_ref(self):
            return _Pool()

    o = DispatchOutcome(200, {}, b"", "codearts", "a", account="hw0600921486850")
    assert chat_core._rec_account(_Client(), o) == "hw0600921486850"
    # trae 的账号在 dispatch 阶段已从 X-Trae-Account 填入 outcome.account（prod_dispatch.py:232），
    # _rec_account 只读该字段，不直接读头；这里验证 outcome.account 优先于 relay 头。
    o2 = DispatchOutcome(200, {"X-Relay-Key": ["rk"]}, b"", "trae", "a", account="trae-1")
    assert chat_core._rec_account(_Client(), o2) == "trae-1"
    o3 = DispatchOutcome(200, {"X-Relay-Key": ["rk"]}, b"", "relay", "a")
    assert chat_core._rec_account(_Client(), o3) == "relay-label:rk"


def test_v5_recorder_writes_account_to_activity(tmp_path: Path):
    log = activity_log.ActivityLog(tmp_path / "activity.jsonl")
    resolved = {"aliases": {"a": {"providers": ["codearts"]}}, "providers": {"codearts": {"model": "m"}}}
    rec = chat_core.make_recorder(
        relay.Client(relay.Pool(relay.Options(state_file=""), state={})),
        log, "a", resolved, False, 0.0)
    out = DispatchOutcome(200, {}, b"ok", "codearts", "a", account="hw0600921486850")
    rec(200, "ok", out)
    row = json.loads((tmp_path / "activity.jsonl").read_text(encoding="utf-8").strip())
    assert row["account"] == "hw0600921486850"


def test_v6_build_line_keeps_account_key():
    line = activity_log.build_line(
        at="2026-12-09T19:00:00.000000+08:00", provider="codearts", model="m", alias="a",
        account="hw0600921486850", status=200, ms=1, stream=False)
    assert json.loads(line)["account"] == "hw0600921486850"


def test_v7_end_to_end_no_secret_in_line(tmp_path: Path):
    cred = _cred()
    out = codearts_client.dispatch_codearts(_CA(), cred, b"{}", "", "codearts", "a")
    log = activity_log.ActivityLog(tmp_path / "activity.jsonl")
    resolved = {"aliases": {"a": {"providers": ["codearts"]}}, "providers": {"codearts": {"model": "m"}}}
    rec = chat_core.make_recorder(
        relay.Client(relay.Pool(relay.Options(state_file=""), state={})),
        log, "a", resolved, False, 0.0)
    rec(200, "ok", out)
    text = (tmp_path / "activity.jsonl").read_text(encoding="utf-8")
    assert json.loads(text.strip())["account"] == "hw0600921486850"
    for secret in ("AK-SECRET", "SK-SECRET", "STS-SECRET"):
        assert secret not in text
