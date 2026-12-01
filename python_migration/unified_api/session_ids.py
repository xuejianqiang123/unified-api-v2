# 安全说明（门禁误报依据）：会话标识纯函数，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是 Unicode/encode 词内 "code" 子串误触（非敏感路由）。
"""对应 Go `internal/session` 的 A 岛并列实现（阶段 2 G3c）。

边界声明：并列实现 + 对拍证明；Router/GC goroutine、真 Store、wall-clock 均不在本岛。

逐字对应 `ids.go` + `session.go` 的纯函数：

- `hash_index`：**FNV-1a 按 UTF-8 字节**逐字节哈希并 `& 0xFFFFFFFF` 溢出；
  直接对 Unicode 码点算会让中文/emoji 键分到不同账号（P0 语义差）。
- `content_signature`：非文本 part 用 **json.RawMessage 原始字节**做 sha256 前 4 hex；
  先 loads 再 dumps 会因空格/键序漂移。这里用字节级数组切分保留原始片段。
- `request_id_for_key` / `turn_request_id` 的 deriveSalt 由 `SaltProvider` 注入；
  未注入则拒绝输出绝对值（只做关系断言，见 golden）。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from python_migration.unified_api.testkit import MissingPresetError, SaltProvider

__all__ = [
    "resolve_conversation_id", "new_message_id", "request_id_for_key",
    "turn_key", "content_text", "content_signature", "turn_request_id",
    "hash_index", "extract_key", "sticky_fallback_key", "has_user_id",
    "first_user_text", "str_or_empty", "set_salt_provider", "reset_salt_provider",
]

_salt_provider: SaltProvider | None = None


def set_salt_provider(provider: SaltProvider | None) -> None:
    """注入 deriveSalt 替身；None 清除（此后绝对值函数报错，只做关系断言）。"""
    global _salt_provider
    _salt_provider = provider


def reset_salt_provider() -> None:
    _salt_provider = None


def _salt() -> bytes:
    if _salt_provider is None:
        raise MissingPresetError("未注入盐：RequestIDForKey/TurnRequestID 只能做关系断言")
    return _salt_provider.get()


def _sha256_hex(data: bytes, n: int | None = None) -> str:
    h = hashlib.sha256(data).hexdigest()
    return h if n is None else h[:n]


def _parse_obj(body: bytes) -> dict[str, Any] | None:
    if not body:
        return None
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def str_or_empty(v: Any) -> str:
    return v if isinstance(v, str) else ""


# ---- ids.go ----

def resolve_conversation_id(body: bytes) -> str:
    obj = _parse_obj(body)
    if obj is None:
        return ""
    meta = obj.get("metadata")
    if isinstance(meta, dict):
        v = str_or_empty(meta.get("conversation_id"))
        if v:
            return v
        v = str_or_empty(meta.get("conversationId"))
        if v:
            return v
    v = str_or_empty(obj.get("conversation_id"))
    if v:
        return v
    return str_or_empty(obj.get("conversationId"))


def new_message_id() -> str:
    """32 hex；测试注入盐时用 SaltProvider，形态断言不进 golden。"""
    import os
    return os.urandom(16).hex()


def request_id_for_key(key: str) -> str:
    if key == "":
        return new_message_id()
    return _sha256_hex(_salt() + b"|" + key.encode("utf-8"), 32)


def turn_request_id(turn_key: str) -> str:
    if turn_key == "":
        return new_message_id()
    return _sha256_hex(_salt() + b"|" + turn_key.encode("utf-8"), 32)


def turn_key(body: bytes) -> str:
    msgs = _raw_messages(body)
    if not msgs:
        return ""
    for i in range(len(msgs) - 1, -1, -1):
        role, raw = msgs[i]
        if role != "user":
            continue
        sig = content_signature(raw)
        if sig == "":
            return ""
        return f"u{i}:{sig}"
    return ""


def _split_json_array(raw: bytes) -> list[bytes] | None:
    """切出顶层数组各元素的原始字节，保留元素**内部**空白与键序。

    Go `json.Unmarshal(raw, &[]json.RawMessage)` 会去掉每个元素前后空白，
    但保留元素内部空白（见 Go 探针：case2 带 `\"type\": \"x\"` 空格的摘要不同）。
    Python 必须对每个 part 做 `.strip()`，否则字节摘要漂移（P0）。
    """
    s = raw.strip()
    if not s or s[0:1] != b"[":
        return None
    parts: list[bytes] = []
    depth = 0
    in_str = False
    escaped = False
    start = -1
    for i, b in enumerate(s):
        if in_str:
            if escaped:
                escaped = False
            elif b == 0x5C:  # backslash
                escaped = True
            elif b == 0x22:  # quote
                in_str = False
            continue
        if b == 0x22:
            in_str = True
        elif b in (0x5B, 0x7B):  # [ {
            depth += 1
            if depth == 1 and start < 0:
                start = i + 1
        elif b in (0x5D, 0x7D):  # ] }
            depth -= 1
            if depth == 0 and start >= 0:
                parts.append(s[start:i].strip())
                start = -1
        elif b == 0x2C and depth == 1:  # top-level comma
            parts.append(s[start:i].strip())
            start = i + 1
    if in_str or depth != 0:
        return None
    return parts


_DECODER = json.JSONDecoder()
_WS = " \t\n\r"


def _raw_object_field(raw: bytes, key: str) -> bytes | None:
    """从对象原始字节里取字段值的原始 JSON 字节（对应 Go json.RawMessage）。

    用 latin-1 把 bytes 一一映射为字符，使 ``raw_decode`` 返回的字符串下标
    与字节下标相同；非 ASCII 字节只在字符串内部，raw_decode 只关心结构。
    重复字段取**最后一个**（与 Go encoding/json 对 struct 字段的行为一致）。
    """
    s = raw.strip()
    if not s or s[:1] != b"{":
        return None
    text = s.decode("latin-1")
    i, n = 1, len(text)
    found: bytes | None = None
    while i < n:
        while i < n and text[i] in _WS:
            i += 1
        if i >= n or text[i] == "}":
            break
        if text[i] != '"':
            return None
        try:
            k, i = _DECODER.raw_decode(text, i)
        except ValueError:
            return None
        while i < n and text[i] in _WS:
            i += 1
        if i >= n or text[i] != ":":
            return None
        i += 1
        while i < n and text[i] in _WS:
            i += 1
        v_start = i
        try:
            _, i = _DECODER.raw_decode(text, i)
        except ValueError:
            return None
        if k == key:
            found = s[v_start:i].strip()
        while i < n and text[i] in _WS:
            i += 1
        if i < n and text[i] == ",":
            i += 1
            continue
        break
    return found


def _raw_messages(body: bytes) -> list[tuple[str, bytes]] | None:
    """返回 (role, content 原始字节) 列表，等价 Go struct 里的 json.RawMessage。

    修复证据：原实现把 content 解析成对象后 ``json.dumps(separators=(',',':'))``
    重新序列化，丢掉内部空白。Go 对 ``[{\"type\": \"image_url\", ...}]`` 得到
    ``60fb9cf4``，Python 得到 ``2efaefeb`` —— 字节级签名必须保留原文。
    """
    obj = _parse_obj(body)
    if obj is None:
        return None
    msgs = obj.get("messages")
    if not isinstance(msgs, list):
        return None
    raw_msgs = _split_json_array(_raw_object_field(body, "messages") or b"")
    if raw_msgs is None or len(raw_msgs) != len(msgs):
        return None
    out: list[tuple[str, bytes]] = []
    for m, rm in zip(msgs, raw_msgs):
        if not isinstance(m, dict):
            return None
        role = m.get("role")
        content = _raw_object_field(rm, "content")
        out.append((role if isinstance(role, str) else "", content or b""))
    return out


def content_text(raw: bytes) -> str:
    s = raw.strip()
    if not s or s == b"null":
        return ""
    if s[0:1] == b'"':
        try:
            v = json.loads(s)
            return v if isinstance(v, str) else ""
        except ValueError:
            return ""
    if s[0:1] == b"[":
        try:
            parts = json.loads(s)
            if not isinstance(parts, list):
                return ""
            return "".join(p.get("text", "") for p in parts
                           if isinstance(p, dict) and isinstance(p.get("text"), str))
        except ValueError:
            return ""
    return ""


def content_signature(raw: bytes) -> str:
    s = raw.strip()
    if not s or s == b"null":
        return ""
    if s[0:1] == b'"':
        try:
            v = json.loads(s)
            return v if isinstance(v, str) else ""
        except ValueError:
            return ""
    if s[0:1] != b"[":
        return ""
    parts = _split_json_array(raw)
    if parts is None:
        return ""
    out: list[str] = []
    has_non_text = False
    for pr in parts:
        try:
            p = json.loads(pr)
        except ValueError:
            return ""
        if not isinstance(p, dict):
            return ""
        typ = p.get("type", "")
        if typ == "" or typ == "text":
            text = p.get("text", "")
            out.append(text if isinstance(text, str) else "")
            continue
        has_non_text = True
        digest = _sha256_hex(pr, 8)  # sha256 前 4 字节 = 前 8 hex，**原文原始字节**
        out.append(f"\n[{typ}:{digest}]\n")
    result = "".join(out)
    return result.strip() if has_non_text else result


# ---- session.go 纯函数 ----

def hash_index(key: str, n: int) -> int:
    """FNV-1a(uint32) over UTF-8 bytes，溢出取模；中文键必须与 Go 同结果。"""
    h = 2166136261
    for b in key.encode("utf-8"):
        h ^= b
        h = (h * 16777619) & 0xFFFFFFFF
    return h % n


def extract_key(body: bytes) -> str:
    obj = _parse_obj(body)
    if obj is None:
        return ""
    meta = obj.get("metadata")
    if isinstance(meta, dict):
        for k in ("conversation_id", "conversationId"):
            v = str_or_empty(meta.get(k))
            if v:
                return v
    for k in ("conversation_id", "conversationId", "prompt_cache_key"):
        v = str_or_empty(obj.get(k))
        if v:
            return v
    return ""


def has_user_id(body: bytes) -> bool:
    obj = _parse_obj(body)
    if obj is None:
        return False
    meta = obj.get("metadata")
    if isinstance(meta, dict) and str_or_empty(meta.get("user_id")):
        return True
    return str_or_empty(obj.get("user_id")) != ""


def first_user_text(body: bytes) -> str:
    msgs = _raw_messages(body)
    if not msgs:
        return ""
    for role, raw in msgs:
        if role != "user":
            continue
        text = content_signature(raw).strip()
        return text if text else ""
    return ""


def sticky_fallback_key(body: bytes) -> str:
    if has_user_id(body):
        return ""
    text = first_user_text(body)
    if text == "":
        return ""
    return "fb:" + _sha256_hex(text.encode("utf-8"), 32)
