"""G3c session A 岛单测：中文 FNV-1a、RawMessage 原始字节签名、盐关系断言。

expected 值全部来自 Go 录流器真实调用（golden/session.json），不手写。
"""
from __future__ import annotations

import pytest

from python_migration.unified_api import session_ids as s
from python_migration.unified_api.testkit import MissingPresetError, SaltProvider


def b(text: str) -> bytes:
    return text.encode("utf-8")


# ---- FNV-1a 按 UTF-8 字节 + uint32 溢出（P0）----

@pytest.mark.parametrize("key,n,expected", [
    ("中文会话键", 9, 8),       # SESSION-G19（Go 真实 Router.ResolveForModel）
    ("会话键-conv-42", 7, 0),   # SESSION-G20
    ("😀emoji-key", 5, 4),      # SESSION-G21
])
def test_hash_index_matches_go(key, n, expected):
    assert s.hash_index(key, n) == expected


def test_hash_index_is_byte_not_codepoint():
    """若按 Unicode 码点算会得到不同结果——这里锁死字节口径。"""
    key = "中文"
    by_bytes = 2166136261
    for x in key.encode("utf-8"):
        by_bytes = ((by_bytes ^ x) * 16777619) & 0xFFFFFFFF
    by_points = 2166136261
    for x in key:
        by_points = ((by_points ^ ord(x)) * 16777619) & 0xFFFFFFFF
    assert by_bytes != by_points
    assert s.hash_index(key, 97) == by_bytes % 97


# ---- contentSignature 原始字节（P0）----

def test_content_signature_inner_spaces_are_preserved():
    """Go 探针：内部空白的 part 摘要 60fb9cf4；紧凑版是 2efaefeb。"""
    inner = b('{"messages":[{"role":"user","content":['
              '{"type": "image_url", "image_url": {"url": "x"}}]}]}')
    outer = b('{"messages":[{"role":"user","content":['
              ' {"type":"image_url","image_url":{"url":"x"}} ]}]}')
    compact = b('{"messages":[{"role":"user","content":['
                '{"type":"image_url","image_url":{"url":"x"}}]}]}')
    assert s.turn_key(inner) == "u0:[image_url:60fb9cf4]"      # SESSION-G13
    assert s.turn_key(outer) == "u0:[image_url:2efaefeb]"      # SESSION-G14
    assert s.turn_key(compact) == "u0:[image_url:2efaefeb]"    # SESSION-G12


def test_content_signature_string_and_parts():
    assert s.content_signature(b('"你好"')) == "你好"
    assert s.content_signature(b('[{"text":"a"},{"type":"text","text":"b"}]')) == "ab"
    assert s.content_signature(b("null")) == ""
    assert s.content_signature(b("[]")) == ""
    assert s.content_text(b('[{"text":"a"},{"text":"b"}]')) == "ab"


# ---- 提取函数（Go 真实输出）----

@pytest.mark.parametrize("fn,body,expected", [
    ("resolve_conversation_id", '{"metadata":{"conversation_id":"conv-1","user_id":"u1"}}', "conv-1"),
    ("resolve_conversation_id", '{"conversationId":123}', ""),
    ("extract_key", '{"prompt_cache_key":"cache-only"}', "cache-only"),
    ("extract_key", '{"user_id":"u-42"}', ""),
    ("turn_key", '{"messages":[{"role":"user","content":"第一问"},'
                 '{"role":"assistant","content":"答"},{"role":"user","content":"第二问"}]}', "u2:第二问"),
    ("turn_key", '{"messages":[{"role":"user","content":null}]}', ""),
    ("sticky_fallback_key",
     '{"metadata":{"user_id":"u-42"},"messages":[{"role":"user","content":"首条消息"}]}', ""),
])
def test_extract_functions_match_go(fn, body, expected):
    assert getattr(s, fn)(b(body)) == expected


def test_sticky_fallback_stable_with_history():
    first = b('{"messages":[{"role":"user","content":"开场白"}]}')
    longer = b('{"messages":[{"role":"user","content":"开场白"},'
               '{"role":"assistant","content":"好的"},{"role":"user","content":"继续"}]}')
    assert s.sticky_fallback_key(first) == s.sticky_fallback_key(longer) != ""


def test_new_message_id_shape():
    v = s.new_message_id()
    assert len(v) == 32 and all(c in "0123456789abcdef" for c in v)


# ---- 盐：未注入只做关系断言（P0）----

def test_request_id_requires_salt_unless_key_empty():
    s.reset_salt_provider()
    with pytest.raises(MissingPresetError):
        s.request_id_for_key("conv-a")
    # 空 key 走 NewMessageID，不碰盐
    assert len(s.request_id_for_key("")) == 32


def test_salt_injection_relations():
    s.set_salt_provider(SaltProvider(b"synthetic-salt-for-golden-relations"))
    try:
        a, b1 = s.request_id_for_key("conv-a"), s.request_id_for_key("conv-a")
        c, d = s.request_id_for_key("conv-b"), s.request_id_for_key("conv-c")
        assert a == b1 and a != c and a != d and len(a) == 32
        assert s.turn_request_id("u0:同一个问题") == s.turn_request_id("u0:同一个问题")
    finally:
        s.reset_salt_provider()
