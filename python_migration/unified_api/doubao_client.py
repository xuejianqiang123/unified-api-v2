"""豆包 provider 出站 client（纯 Python，照 Go internal/doubaoprotocol/doubao.go +
dbserver/handler.go + browserbridge/bridge.go 功能对照）。

生产链路（2026-12-04 现状）：
  入站 OpenAI body → 取最后一条 user 纯文本 + 会话键（doubao_conversation_key 五档）
  → POST 8909 browser sidecar /chat（a_bogus/msToken 由页面 JS 注入，**不逆向签名**）
  → sidecar 回豆包原始 SSE envelope（data: <escaped-frame>\\n\\n）
  → 解 envelope + Pump 解析 → OpenAI 兼容 SSE / completion。

账号/failover 由 ProviderDispatcher 负责，本模块只做单次 chat。账号取 accounts.json
里第一条有 cookie 的记录（含 msToken）；会话 id 落 doubao/conversations.json（键=conv_key，TTL）。

红线：不重导 Cookie（只读已导入 accounts.json）、不逆向签名、不碰签到写、不碰 relay.json；
明文 cookie 不落日志/响应。零新三方依赖。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from python_migration.unified_api import failclass

__all__ = [
    "DEFAULT_SIDECAR_URL", "DoubaoClient", "ConversationStore", "last_user_text",
    "build_history_prompt",
    "decode_sidecar_stream", "pump_events", "render_sse", "render_completion", "dispatch_doubao",
]

DEFAULT_SIDECAR_URL = "http://127.0.0.1:8909/chat"


class ConversationStore:
    """会话 id 持久化（键=conv_key，TTL 秒；照 Go dbserver convs map + 落盘）。"""

    def __init__(self, path: str | Path, *, ttl_seconds: int = 14 * 86400) -> None:
        self.path = Path(path)
        self.ttl = ttl_seconds

    def _load(self) -> dict[str, Any]:
        try:
            d = json.loads(self.path.read_bytes())
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def get(self, key: str) -> str:
        e = self._load().get(key)
        if not isinstance(e, dict):
            return ""
        cid = str(e.get("conversation_id") or "")
        if self.ttl > 0 and time.time() - float(e.get("updated_at") or 0) > self.ttl:
            return ""
        return cid

    def set(self, key: str, cid: str) -> None:
        if not cid or not key:
            return
        data = self._load()
        data[key] = {"conversation_id": cid, "updated_at": int(time.time())}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


class DoubaoClient:
    """出站包装：只持有 transport + sidecar URL + doubao config（不含 cookie）。

    config 来自 doubao2api/config.json：model_aliases（model→model_item_key）、
    work_mode（reasoning_effort / bot_id / enabled）。账号由 loader 每次注入。
    """

    def __init__(self, transport: Any, *, sidecar_url: str = DEFAULT_SIDECAR_URL,
                 config: dict[str, Any] | None = None) -> None:
        self.transport = transport
        self.sidecar_url = sidecar_url
        self.config = config or {}

    @staticmethod
    def load_config(path: str | Path) -> dict[str, Any]:
        try:
            obj = json.loads(Path(path).read_bytes())
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def model_item_key(self, model: str) -> str:
        aliases = self.config.get("model_aliases")
        if isinstance(aliases, dict) and isinstance(model, str):
            v = aliases.get(model)
            if isinstance(v, str) and v:
                return v
        return model or ""

    def work_mode_params(self) -> tuple[str, str, bool]:
        wm = self.config.get("work_mode")
        if not isinstance(wm, dict):
            return "", "", True
        return (str(wm.get("reasoning_effort") or ""),
                str(wm.get("bot_id") or ""),
                bool(wm.get("enabled", True)))

    def chat(self, account: dict[str, Any], text: str, conv_id: str, model: str) -> Any:
        """POST sidecar /chat；只发账号 cookie、文本与会话参数，不落日志。"""
        from python_migration.unified_api.relay import Request
        reasoning, bot_id, work_mode = self.work_mode_params()
        payload = {
            "account": str(account.get("name") or "default"),
            "cookie": str(account.get("cookie") or ""),
            "text": text,
            "conversation_id": conv_id,
            "model_item_key": self.model_item_key(model),
            "reasoning_effort": reasoning,
            "bot_id": bot_id,
            "work_mode": work_mode,
        }
        body = json.dumps(payload, ensure_ascii=False).encode()
        # 头族只送 sidecar 需要的 Content-Type（无鉴权头：sidecar 是本机 loopback）。
        return self.transport.send(Request(
            url=self.sidecar_url, method="POST",
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            body=body))


def _text_of(content: Any) -> str:
    """message.content：字符串直取；数组取 text/input_text part 拼接。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("text", "input_text") and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "".join(parts)
    return ""


def last_user_text(body: bytes) -> str:
    """最后一条 user 消息纯文本（Go BuildBody lastUser；无 user 回退最后有文本的消息）。"""
    try:
        obj = json.loads(body)
    except Exception:
        return ""
    if not isinstance(obj, dict) or not isinstance(obj.get("messages"), list):
        return ""
    msgs = [m for m in obj["messages"] if isinstance(m, dict)]
    for m in reversed(msgs):
        if m.get("role") == "user":
            t = _text_of(m.get("content"))
            if t.strip():
                return t
    for m in reversed(msgs):
        t = _text_of(m.get("content"))
        if t.strip():
            return t
    return ""


# ---- 会话连续性：无状态重放（2026-12-11，社区 ThinkLoop-Zero 路线 B）----
# 豆包网页端 sidecar 只收单条 text（塞进 messages[0].content_block），多轮上下文
# 此前完全依赖 conversation_id 让页面自己恢复，实测页面状态不同步 → 答非所问。
# 本函数把最近若干条历史折叠成带角色标签的纯文本，随每次请求发出，不依赖页面状态。
_HISTORY_MAX_TURNS = 10          # 社区 ThinkLoop-Zero 取最近 10 条
_HISTORY_MAX_BYTES = 30000       # UTF-8 字节上限（保守，避免踩豆包单条消息长度限制）
_HISTORY_LABELS = {"user": "用户", "assistant": "助手", "tool": "工具"}


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def build_history_prompt(body: bytes, *, max_turns: int = _HISTORY_MAX_TURNS,
                         max_bytes: int = _HISTORY_MAX_BYTES) -> str:
    """入站 messages → 带角色标签的单条文本 prompt（无状态重放）。

    纪律：
    - system/developer 抽到【系统设定】段（全部，不占 max_turns）；
    - 其余有文本的消息按「用户:/助手:」折叠，取最近 max_turns 条；
    - **最后一条有文本的 user 消息作为【当前问题】固定放末尾、绝不截断**；
    - 超 max_bytes 时从最早历史开始丢，补「…前文已省略」标记；
    - content 为 str 或 parts 数组均支持（复用 _text_of）；空文本跳过。

    该函数是纯函数（零 IO/网络），只消费入站 body。
    """
    try:
        obj = json.loads(body)
    except Exception:
        return ""
    if not isinstance(obj, dict) or not isinstance(obj.get("messages"), list):
        return ""
    msgs = [m for m in obj["messages"] if isinstance(m, dict)]

    system_parts: list[str] = []
    history: list[tuple[str, str]] = []  # (role_label, text)
    current = ""  # 最后一条有文本的 user
    current_idx = -1  # current 在 history 中的下标（用于去重）
    for m in msgs:
        role = str(m.get("role") or "").lower()
        text = _text_of(m.get("content")).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            system_parts.append(text)
            continue
        label = _HISTORY_LABELS.get(role, role or "消息")
        if role == "user":
            current = text  # 倒序覆盖 → 最后一条 user
            current_idx = len(history)
        history.append((label, text))

    if not current:
        # 无 user：回退最后一条有文本消息（与 last_user_text 同口径），作为当前问题
        if not history:
            return "\n".join(system_parts)
        current = history[-1][1]
        current_idx = len(history) - 1

    # 当前问题已在【当前问题】单独呈现，历史里按**下标**去掉它避免重复（不靠文本比对，
    # 连续相同 user 消息也不会误删）；历史只取最近 max_turns 条（当前问题不占额度）。
    if current_idx >= 0 and current_idx < len(history):
        history.pop(current_idx)
    recent = history[-max(0, max_turns):] if max_turns > 0 else []

    def render(recent_items: list[tuple[str, str]], dropped: bool) -> str:
        lines: list[str] = []
        if system_parts:
            lines.append("【系统设定】" + "\n".join(system_parts))
        if dropped:
            lines.append("【对话历史】…前文已省略")
        elif recent_items:
            lines.append("【对话历史】")
        for label, txt in recent_items:
            lines.append(f"{label}: {txt}")
        lines.append("【当前问题】" + current)
        return "\n".join(lines)

    out = render(recent, False)
    if _utf8_bytes(out) <= max_bytes or not recent:
        return out
    # 超限：从最早历史开始丢，直到达标；当前问题与系统设定保留
    while recent and _utf8_bytes(render(recent, True)) > max_bytes:
        recent.pop(0)
    return render(recent, True)


def decode_sidecar_stream(raw: bytes) -> bytes:
    """sidecar envelope → 标准 SSE 帧；[DONE] 止。

    sidecar 的 send 把整帧（含 `id:`/`event:`/`data:` 结构换行）统一 `\\n` 转义压成一行。
    2026-12-11 修复：**只能把 SSE 结构分隔符的 `\\n` 还原为换行**，`data:` payload 内部的
    `\\n` 是 JSON 字符串合法转义（markdown 标题/正文换行），必须保留字面，否则：
      - json.loads 报 Unterminated string → 整帧被跳过 → markdown 标题片丢失（接续句开头）；
      - payload 内 `\\n\\n` 还原成空行 → pump_events 按 `\\n\\n` 分帧时提前切断。

    实现：按字面 `\\n` 切出结构段，逐段只还原段首 `key:` 的边界，`data:` 后内容不还原。
    """
    out: list[bytes] = []
    for line in raw.split(b"\n"):
        line = line.rstrip(b"\r")
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload == b"[DONE]":
            break
        if not payload:
            continue
        # 一 envelope 行 = 一帧：`id: N\nevent: X\ndata: {json}`（\n 均为字面转义）。
        # 帧头（data: 之前）的 \n 还原为结构换行；data: 之后的 JSON 含 markdown 换行
        # 转义（字面 \n），必须保持原样，否则 json.loads 报 Unterminated string。
        marker = payload.find(b"data:")
        if marker < 0:
            frame = payload.replace(b"\\n", b"\n")
        else:
            head = payload[:marker].replace(b"\\n", b"\n")
            rest = payload[marker:]
            while rest.endswith(b"\\n"):  # 去掉 sidecar 帧尾的字面 \n\n
                rest = rest[:-2]
            frame = head + rest
        if frame.strip():
            out.append(frame + b"\n\n")
    return b"".join(out)


def pump_events(raw: bytes) -> tuple[list[tuple[str, str]], str]:
    """解析豆包**新端点 /chat/completion** SSE → [(kind, text)] + conversation_id。

    2026-12-11 正文聚合（社区 SeiShonagon520 新端点同款原则）：
    - CHUNK_DELTA.text（无 block_id 的裸增量片）与 STREAM_CHUNK 10000 text_block.text
      （带 block_id 的增量分片）**都无条件收，按帧到达顺序拼接，不做文本去重**。
    - 旧 `saw_delta` 吞并（有 delta 就丢 chunk）会把新端点互补正文丢掉；上轮的文本
      去重会把不同 block 片段错配成语义断裂——两者都已废弃。
    - 10000 text_block 三种形态：{text}=正文 / {summary}=中间态跳过 / {}=空跳过。
    - 10040 thinking→reasoning；10019 file_operation→content 提示；
      SSE_ACK 取 conversation_id；SSE_REPLY_END 的 brief 在正文为空时兜底。
    - 保真说明：Go 旧端点语义不同，此处按新端点协议调整（用户授权语义变更）。
    """
    events: list[tuple[str, str]] = []
    conv_id = ""
    seen_tools: set[str] = set()
    event = ""
    data_lines: list[str] = []

    def as_obj(payload: str) -> dict[str, Any]:
        try:
            obj = json.loads(payload)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def dispatch() -> None:
        nonlocal conv_id, event
        payload = "\n".join(data_lines)
        ev = event
        event = ""
        data_lines.clear()
        if not payload:
            return
        if ev == "CHUNK_DELTA":
            text = str(as_obj(payload).get("text") or "")
            if text:
                events.append(("content", text))  # 无条件收：新端点裸增量片
        elif ev == "STREAM_CHUNK":
            obj = as_obj(payload)
            for op in obj.get("patch_op") or []:
                if not isinstance(op, dict):
                    continue
                pv = op.get("patch_value") or {}
                blocks = pv.get("content_block") or [] if isinstance(pv, dict) else []
                for b in blocks:
                    if not isinstance(b, dict):
                        continue
                    content = b.get("content") or {}
                    if not isinstance(content, dict):
                        continue
                    bt = b.get("block_type")
                    if bt == 10000:
                        # 无条件收：新端点带 block_id 的增量分片；{summary}/{}=非正文。
                        tb = content.get("text_block") or {}
                        if isinstance(tb, dict) and tb.get("text"):
                            events.append(("content", str(tb["text"])))
                    elif bt == 10040:
                        th = content.get("thinking_block") or {}
                        if isinstance(th, dict):
                            t = th.get("streaming_title") or th.get("finish_title") or ""
                            if t:
                                events.append(("reasoning", str(t)))
                    elif bt == 10019:
                        fo = content.get("file_operation_block") or {}
                        if isinstance(fo, dict):
                            summary = (fo.get("header") or {}).get("summary") or ""
                            line = "[工具] " + str(summary)
                            if line not in seen_tools:
                                seen_tools.add(line)
                                events.append(("content", line))
                    # 10024 等通用工具块：Go emitActivity 只刷新 stall，无正文，忽略。
        elif ev == "SSE_ACK":
            meta = as_obj(payload).get("ack_client_meta") or {}
            if isinstance(meta, dict) and meta.get("conversation_id"):
                conv_id = str(meta["conversation_id"])
        elif ev == "SSE_REPLY_END":
            obj = as_obj(payload)
            brief = (obj.get("msg_finish_attr") or {}).get("brief") or ""
            if isinstance(obj.get("msg_finish_attr"), dict) and brief and not any(k == "content" for k, _ in events):
                events.append(("content", str(brief)))

    for line in raw.decode("utf-8", "replace").split("\n"):
        line = line.rstrip("\r")
        if line == "":
            dispatch()
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    dispatch()
    return events, conv_id


def _chunk(cid: str, created: int, delta: dict[str, Any], finish: str | None = None,
           model: str = "") -> bytes:
    obj = {"id": cid, "object": "chat.completion.chunk", "created": created,
           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if model:
        obj["model"] = model
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n"


def render_sse(events: list[tuple[str, str]], model: str, conv_key: str) -> bytes:
    """事件 → OpenAI SSE：逐 content/reasoning 增量 + finish + [DONE]。"""
    cid = "chatcmpl-" + hashlib.sha256(conv_key.encode("utf-8")).hexdigest()[:12]
    created = int(time.time())
    out: list[bytes] = []
    for kind, text in events:
        delta = {"content": text} if kind == "content" else {"reasoning_content": text}
        out.append(_chunk(cid, created, delta, model=model))
    out.append(_chunk(cid, created, {}, finish="stop", model=model))
    out.append(b"data: [DONE]\n\n")
    return b"".join(out)


def render_completion(events: list[tuple[str, str]], model: str, conv_key: str) -> bytes:
    """事件 → OpenAI 非流式 completion（reasoning 走可选 reasoning_content 字段）。"""
    text = "".join(t for k, t in events if k == "content")
    reasoning = "".join(t for k, t in events if k == "reasoning")
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if reasoning:
        message["reasoning_content"] = reasoning
    obj = {"id": "chatcmpl-" + hashlib.sha256(conv_key.encode("utf-8")).hexdigest()[:12],
           "object": "chat.completion", "created": int(time.time()), "model": model,
           "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
           "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
    return json.dumps(obj, ensure_ascii=False).encode()


def dispatch_doubao(client: Any, account: Any, body: bytes, accept: str, provider: str,
                    alias_name: str, *, conv_key: str = "", store: Any = None,
                    model: str = "") -> Any | None:
    """单次豆包分发；无 client / 无账号 cookie → None（未接线，不造空 Cookie 出站）。

    conv_key 由 _call_provider 用 doubao_conversation_key 五档派生好后传入；本函数
    只消费它查/存会话 id，不重复派生（派单硬约束：与 loomy 二档不合并 helper）。
    """
    from python_migration.unified_api.prod_dispatch import DispatchOutcome
    if client is None or not isinstance(account, dict) or not str(account.get("cookie") or "").strip():
        return None
    # 2026-12-11 路线 B：折叠最近 N 条历史进单条 text（无状态重放），
    # 不再只取最后一条 user 押注 conversation_id 恢复上下文。
    text = build_history_prompt(body)
    if not text:
        return DispatchOutcome(400, {"Content-Type": ["application/json"]},
                               json.dumps({"error": {"message": "missing user message",
                                                     "type": "invalid_request_error",
                                                     "code": "bad_request"}}).encode(),
                               provider, alias_name, failclass.classify_failure(400, b""))
    try:
        stream = bool(json.loads(body).get("stream")) or "text/event-stream" in (accept or "")
    except Exception:
        stream = "text/event-stream" in (accept or "")

    conv_id = store.get(conv_key) if store is not None else ""
    try:
        resp = client.chat(account, text, conv_id, model)
    except Exception as exc:
        detail = json.dumps({"error": {"message": "upstream_unreachable",
                                       "code": "upstream_unreachable",
                                       "type": "transport_error",
                                       "detail": type(exc).__name__}}).encode()
        return DispatchOutcome(502, {"Content-Type": ["application/json"]}, detail,
                               provider, alias_name, failclass.TRANSIENT)

    status = int(getattr(resp, "status", 0))
    raw = getattr(resp, "body", b"") or b""
    hdrs = {k: list(v) for k, v in getattr(resp, "headers", {}).items()}
    if not (200 <= status < 300):
        return DispatchOutcome(status, hdrs, raw, provider, alias_name,
                               failclass.classify_failure(status, raw))
    plain = decode_sidecar_stream(raw)
    events, new_conv = pump_events(plain)
    if new_conv and store is not None:
        store.set(conv_key, new_conv)
    body_out = render_sse(events, model, conv_key) if stream else render_completion(events, model, conv_key)
    ct = "text/event-stream" if stream else "application/json"
    cls = failclass.OK if events else failclass.EMPTY
    return DispatchOutcome(status, {"Content-Type": [ct]}, body_out, provider, alias_name, cls,
                           account=str(account.get("name") or ""))
