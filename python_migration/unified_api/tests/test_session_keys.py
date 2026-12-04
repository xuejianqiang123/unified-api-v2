"""G19 会话键派生 + G19①/G19b 外发头族（包 C）。

钉死四件事：
1. 三档派生（session_id.go:27-36）：入站 TrimSpace 原样 → "client-"+**16 hex**
   （digest()[:8]，hexdigest()[:8]=8 字符是截断坑，禁）→ "default"。
2. 豆包五档（dbserver/handler.go:988-1012）：c:（metadata 优先于头）→ s: → u: →
   h:（24 hex，不看文本空否）→ r:（24 hex）。
3. loomy 二档（loomy_chat.go:115-120+481-491）：原始入站头原样（**不经三档**）→
   loomyLocalSessionKey：sha1 digest()[:8]=16 hex、判空 TrimSpace、哈希原文；
   扫过空白 user 继续找下一条（Go for 循环语义），无则 "local-default"。
   豆包五档与 loomy 二档**不得合并 helper**（派单硬约束）——取值面刻意不同。
4. G19① 拆外发：trae/relay chat 出站头族不带 X-Session-Id（Chat 三头 vs
   TestKey 两头是保真项刻意不同，不许统一）；G19③ doubao/loomy 分支把派生键
   按 Go 语义喂好（接线即用），仍返回 None（未接线守卫）。
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import prod_config, prod_dispatch, relay, session_ids  # noqa: E402
from python_migration.unified_api.testkit import FakeFS  # noqa: E402

# 哈希字面量（独立算出后钉死，防 digest()/hexdigest() 截断坑回潮）：
#   sha256("sk-test")[:8]  -> f3abf2a6cc4f0098（16 hex）
#   sha256("sk-test").hexdigest()[:8] -> f3abf2a6（8 字符截断坑，不许是它）
#   sha256("hello")[:12]   -> 2cf24dba5fb0a30e26e83b2a（24 hex）
#   sha256("")[:12]        -> e3b0c44298fc1c149afbf4c8
#   sha256(b'{"model":"m","messages":[]}')[:12] -> 0bfcf1c873fe23e873669691
#   sha1("hello")[:8]      -> aaf4c61ddcc5e8a2（16 hex）
#   sha1("  hi  ")[:8]     -> a35b9c7e58f34d87（原文哈希，非 TrimSpace 后）
_CLIENT_KEY = "client-f3abf2a6cc4f0098"
_H_HELLO = "h:2cf24dba5fb0a30e26e83b2a"
_H_EMPTY = "h:e3b0c44298fc1c149afbf4c8"
_R_BODY = "r:0bfcf1c873fe23e873669691"
_LOCAL_HELLO = "local-aaf4c61ddcc5e8a2"
_LOCAL_RAW_SPACES = "local-a35b9c7e58f34d87"


def _body(obj) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _msgs(*msgs):
    return _body({"model": "m", "messages": list(msgs)})


def _cfg():
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test",
        "aliases": {"glm-5.3": {"providers": ["trae"], "model": "glm-5.3"}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000",
                               "api_key": "tk-1"}},
    }).encode()
    return prod_config.load_prod_config(raw)


# ---- 三档（session_id.go） ----

def test_derive_session_key_tier1_inbound_trimmed_passthrough():
    assert session_ids.derive_session_key("sk-test", "  panel-test  ") == "panel-test"


def test_derive_session_key_tier2_client_16hex_not_truncated():
    got = session_ids.derive_session_key("sk-test", "")
    assert got == _CLIENT_KEY == "client-" + hashlib.sha256(b"sk-test").digest()[:8].hex()
    assert len(got) == len("client-") + 16  # digest()[:8] = 前 8 字节 = 16 hex
    assert got != "client-" + hashlib.sha256(b"sk-test").hexdigest()[:8]  # 8 字符截断坑
    # 入站仅空白 = 无入站（TrimSpace 判据）
    assert session_ids.derive_session_key("sk-test", "   ") == _CLIENT_KEY


def test_derive_session_key_tier3_default():
    assert session_ids.derive_session_key("", "") == "default"
    assert session_ids.derive_session_key("", "  ") == "default"


# ---- 豆包五档（dbserver/handler.go:988-1012） ----

def test_doubao_tier1_metadata_beats_header():
    b = _body({"metadata": {"conversation_id": "v1"}, "messages": []})
    assert session_ids.doubao_conversation_key(b, "panel-test") == "c:v1"
    b = _body({"metadata": {"conversationId": "v2"}, "messages": []})
    assert session_ids.doubao_conversation_key(b, "panel-test") == "c:v2"
    b = _body({"metadata": {"session_id": "v3"}, "messages": []})
    assert session_ids.doubao_conversation_key(b, "panel-test") == "c:v3"
    # metadata 键内优先级：conversation_id > conversationId > session_id
    b = _body({"metadata": {"conversation_id": "a", "conversationId": "b",
                           "session_id": "c"}, "messages": []})
    assert session_ids.doubao_conversation_key(b) == "c:a"


def test_doubao_tier2_session_stable_id():
    # "s:panel-test" 正向（dbserver/handler.go:999 对齐项）
    assert session_ids.doubao_conversation_key(_msgs(), "  panel-test  ") == "s:panel-test"
    # 会话键优先于 user
    assert session_ids.doubao_conversation_key(_msgs(), "sid", "u1") == "s:sid"


def test_doubao_tier3_user():
    assert session_ids.doubao_conversation_key(_msgs(), "", "u1") == "u:u1"


def test_doubao_tier4_first_user_text_24hex_even_empty():
    b = _msgs({"role": "assistant", "content": "x"}, {"role": "user", "content": "hello"})
    assert session_ids.doubao_conversation_key(b) == _H_HELLO  # 24 hex 硬编码
    # parts 文本拼接 = Go m.Text() 文本面
    b = _msgs({"role": "user", "content": [{"type": "text", "text": "hello"}]})
    assert session_ids.doubao_conversation_key(b) == _H_HELLO
    # 不看文本空否：空文本照样走④，不落⑤
    b = _msgs({"role": "user", "content": ""})
    assert session_ids.doubao_conversation_key(b) == _H_EMPTY


def test_doubao_tier5_raw_body():
    body = b'{"model":"m","messages":[]}'
    assert session_ids.doubao_conversation_key(body) == _R_BODY  # 24 hex 硬编码
    # 取**首条** user 不管空否（Go :1005-1008）：空文本照样④，不扫下一条、不落⑤
    #（与 loomy「扫过空白 user」刻意不同——两族不得合并 helper）
    b = _msgs({"role": "user", "content": ""}, {"role": "user", "content": "world"})
    assert session_ids.doubao_conversation_key(b) == _H_EMPTY


# ---- loomy 二档（loomy_chat.go:115-120+481-491） ----

def test_loomy_tier1_raw_inbound_header():
    # 原样取原始入站头，**不经三档派生**（与豆包取值面刻意不同）
    assert session_ids.loomy_session_key(_msgs(), "  panel-test  ") == "panel-test"


def test_loomy_tier2_local_sha1_16hex_raw_text():
    b = _msgs({"role": "user", "content": "hello"})
    assert session_ids.loomy_session_key(b) == _LOCAL_HELLO  # sha1 16 hex 硬编码
    assert session_ids.loomy_session_key(b) != "local-" + hashlib.sha1(b"hello").hexdigest()[:8]
    # 判空用 TrimSpace、哈希用原文："  hi  " 哈希的是带空格原文
    b = _msgs({"role": "user", "content": "  hi  "})
    assert session_ids.loomy_session_key(b) == _LOCAL_RAW_SPACES


def test_loomy_local_scans_past_blank_user_and_defaults():
    # Go for 循环扫过空白 user 继续找下一条非空白 user
    b = _msgs({"role": "user", "content": "   "}, {"role": "user", "content": "hello"})
    assert session_ids.loomy_local_session_key(b) == _LOCAL_HELLO
    # 全空白 / 无 user / 无消息 → "local-default"
    assert session_ids.loomy_local_session_key(_msgs({"role": "user", "content": "  "})) == "local-default"
    assert session_ids.loomy_local_session_key(_msgs({"role": "assistant", "content": "hello"})) == "local-default"
    assert session_ids.loomy_local_session_key(b"not-json") == "local-default"


def test_doubao_and_loomy_helpers_stay_divergent():
    # 同一入参两族键形不同（不许合并 helper 的可观察面）：豆包 "s:"/"h:"，loomy "local-"
    b = _msgs({"role": "user", "content": "hello"})
    assert session_ids.doubao_conversation_key(b, "x").startswith(("h:", "s:", "c:", "u:", "r:"))
    assert session_ids.loomy_session_key(b).startswith("local-")


# ---- G19① 拆外发：出站头族不带 X-Session-Id ----

def test_g19_trae_outbound_header_family():
    t = relay.FakeTransport([relay.Response(
        200, b'{"choices":[{"text":"ok"}]}', {"Content-Type": ["application/json"]})])
    out = prod_dispatch._call_provider(
        "trae", _msgs(), "application/json", "glm-5.3", "glm-5.3",
        cfg=_cfg(), trae_transport=t, relay_client=None, session_id="panel-test")
    assert out is not None and out.status == 200
    # Chat 头族（保真）恰三头；session_id 喂了入参也不许出现在出站头
    assert t.calls[0]["headers"] == {"Content-Type": "application/json",
                                    "Accept": "application/json",
                                    "Authorization": "Bearer tk-1"}


def test_g19_relay_chat_three_headers_test_key_two():
    opts = relay.Options(seed=[{"name": "s1", "base_url": "https://s1.example.com/v1",
                                "keys": [{"key": "sk-1111111111111111"}]}])
    clock = FakeClock()
    pool = relay.Pool(opts, clock=clock, fs=FakeFS(clock))
    fp = relay.fingerprint("sk-1111111111111111")
    t = relay.FakeTransport([
        relay.Response(200, b'{"choices":[{"text":"ok"}]}', {"Content-Type": ["application/json"]}),
        relay.Response(200, b"{}", {"Content-Type": ["application/json"]}),
    ])
    c = relay.Client(pool, transport=t)

    # chat：签名不收 session_id（G19① 拆外发的结构面）
    assert "session_id" not in inspect.signature(relay.Client.chat).parameters
    c.chat(b'{"model":"m","messages":[]}', accept="application/json")
    chat_headers = t.calls[0]["headers"]
    assert set(chat_headers) == {"Content-Type", "Accept", "Authorization"}  # 三头
    assert "X-Session-Id" not in chat_headers

    # test_key：两头（保真项刻意不同，不许统一）
    c.test_key(fp)
    tk_headers = t.calls[1]["headers"]
    assert set(tk_headers) == {"Content-Type", "Authorization"}  # 两头
    assert "X-Session-Id" not in tk_headers
    assert set(chat_headers) != set(tk_headers)


# ---- G19③ doubao/loomy 分支接线即用（派生好键、仍未接线） ----

def test_g19_doubao_branch_derives_five_tier_input(monkeypatch):
    seen: list[tuple[bytes, str]] = []
    monkeypatch.setattr(session_ids, "doubao_conversation_key",
                        lambda b, s="", user="": seen.append((b, s)) or "X")
    body = _msgs()
    out = prod_dispatch._call_provider(
        "doubao", body, "", "", "", cfg=_cfg(), trae_transport=None,
        relay_client=None, session_id="  panel-test  ")
    assert out is None  # 未接线守卫保持（DISPATCH_WIRED.doubao=False）
    # 喂给五档的会话键 = 三档① TrimSpace 原样
    assert seen[-1] == (body, "panel-test")


def test_g19_doubao_branch_feeds_client_key_when_no_inbound(monkeypatch):
    seen: list[str] = []
    real = session_ids.doubao_conversation_key
    monkeypatch.setattr(session_ids, "doubao_conversation_key",
                        lambda b, s="", user="": seen.append(s) or "X")
    prod_dispatch._call_provider(
        "doubao", _msgs(), "", "", "", cfg=_cfg(), trae_transport=None,
        relay_client=None, session_id="")
    # 无入站 → 三档② "client-"+16 hex 进五档（最终 "s:client-…" 形）
    assert seen[-1] == _CLIENT_KEY
    assert real(_msgs(), seen[-1]) == "s:" + _CLIENT_KEY  # 真函数全链（桩已还原前取引用）


def test_g19_loomy_branch_receives_raw_inbound(monkeypatch):
    seen: list[tuple[bytes, str]] = []
    monkeypatch.setattr(session_ids, "loomy_session_key",
                        lambda b, s="": seen.append((b, s)) or "X")
    body = _msgs()

    class _Client:
        api_url = "http://loomy.test/api"

        def __init__(self):
            self.transport = relay.FakeTransport([relay.Response(200, b"data: {}\n\n")])

    # 2026-12-04 loomy 真接线：注入 client + 账号让分支真消费（无注入仍 None 未接线）。
    out = prod_dispatch._call_provider(
        "loomy", body, "", "", "", cfg=_cfg(), trae_transport=None,
        relay_client=None, session_id="  panel-test  ",
        loomy_client=_Client(), loomy_account={"cookie": "loomy_web_session=x", "name": "local"})
    assert out is not None and out.status == 200
    # loomy 收原始入站头（自家 TrimSpace），不经三档——与豆包取值面刻意不同
    assert seen[-1] == (body, "  panel-test  ")
