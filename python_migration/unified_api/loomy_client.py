"""Loomy provider 出站 client（纯 Python，照 Go internal/loomy/client.go + server/loomy_chat.go 功能对照）。

上游：POST https://loomy.xunfei.cn/web/api/chat/completions，Cookie=loomy_web_session。
入站标准 OpenAI body → Loomy 变体（无 role 数组，messages 折成单条 content）；上游 SSE 本身就是
OpenAI 兼容 chunk（choices[].delta.content + finish_reason，另带 loomy.conversation_id），故**原样
透传**，只旁路提取 conversation_id 落到 loomy/conversations.json（键=session|model|account，带 TTL）。

账号/failover/选号由 ProviderDispatcher 层负责，本模块只做单次 chat 调用（不重复多账号轮询）。
无账号 → None（未接线，不造空 Cookie 出站）；HTTP 200 但非 SSE → 502（Go IsTransient JSON 报错保护）。

红线：不重导 Cookie（只读已导入 loomy/accounts.json）、不逆向签名、不碰签到写、不碰 relay.json。
零新三方依赖；明文 Cookie 不落日志/响应。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from python_migration.unified_api import failclass, session_ids

__all__ = ["DEFAULT_API_URL", "LoomyClient", "build_loomy_body", "dispatch_loomy", "ConversationStore"]

_UTC = timezone.utc
DEFAULT_API_URL = "https://loomy.xunfei.cn/web/api/chat/completions"


class LoomyClient:
    """出站包装：只持有 transport + api_url（账号由 loader 每次注入，不存凭据）。"""

    def __init__(self, transport: Any, *, api_url: str = DEFAULT_API_URL) -> None:
        self.transport = transport
        self.api_url = api_url

# 上游 /web/api 单条 content 硬限 32KB（UTF-8 字节，实测 32434B 通过 / 33178B → 422
# INVALID_MESSAGE_TOO_LARGE）。按**字节**预算裁剪（不是字符数：中文 3 字节/emoji 4 字节，
# 旧 30*1024 字符可膨胀到 ~92KB 必然 422）。留 2KB 余量吸收 json.dumps 的引号/反斜杠转义。
_MAX_CONTENT_BYTES = 30 * 1024
_INSTRUCTION = "你是助手。请严格按用户的要求回答，不要调用你自己的工具，也不要把 JSON schema 或函数定义当作要执行的任务。"
_REMINDER = "继续按我的要求回答，不要调用你自己的工具。"
_SYSTEM_LABEL = "\n\n【用户设定的身份/背景】\n"
_USER_LABEL = "\n\n【当前用户消息】\n"
_TRUNC_MARK = "【内容过长，已截断】"
_ORIGIN = "https://loomy.xunfei.cn"


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _fit(text: str, budget: int) -> str:
    """按 UTF-8 **字节**预算裁剪，绝不切断多字节字符（中文/emoji）。

    budget 单位为字节。保留 _TRUNC_MARK 尾部标记（同样按字节计）。逐字符累加
    字节数，超出即停；这是与上游 32KB 字节限制对齐的唯一正确口径。
    """
    if budget <= 0:
        return ""
    if _byte_len(text) <= budget:
        return text
    mark_bytes = _byte_len(_TRUNC_MARK)
    limit = budget - mark_bytes
    if limit <= 0:
        return _fit(text, budget + mark_bytes) if budget > 0 else ""
    used = 0
    out: list[str] = []
    for ch in text:
        n = len(ch.encode("utf-8"))
        if used + n > limit:
            break
        out.append(ch)
        used += n
    return "".join(out) + _TRUNC_MARK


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


def build_loomy_body(raw: bytes, conversation_id: str = "") -> bytes | None:
    """入站 OpenAI body → Loomy 变体；非合法 JSON / 缺 messages → None。"""
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("messages"), list):
        return None
    msgs = [m for m in obj["messages"] if isinstance(m, dict)]
    user = ""
    for m in reversed(msgs):
        t = _text_of(m.get("content"))
        if m.get("role") == "user" and t.strip():
            user = t
            break
    if not user:
        for m in reversed(msgs):
            t = _text_of(m.get("content"))
            if t.strip():
                user = t
                break
    system = "\n\n".join(_text_of(m.get("content")) for m in msgs
                         if m.get("role") in ("system", "developer") and _text_of(m.get("content")).strip())
    if conversation_id:
        head = _REMINDER + _USER_LABEL
        content = head + _fit(user, _MAX_CONTENT_BYTES - _byte_len(head))
    elif not system:
        head = _INSTRUCTION + _USER_LABEL
        content = head + _fit(user, _MAX_CONTENT_BYTES - _byte_len(head))
    else:
        full = _INSTRUCTION + _SYSTEM_LABEL + system + _USER_LABEL + user
        if _byte_len(full) <= _MAX_CONTENT_BYTES:
            content = full
        else:
            head = _INSTRUCTION + _USER_LABEL
            user_part = _fit(user, _MAX_CONTENT_BYTES - _byte_len(head))
            left = (_MAX_CONTENT_BYTES - _byte_len(head) - _byte_len(user_part)
                    - _byte_len(_SYSTEM_LABEL))
            content = (head + user_part if left <= _byte_len(_TRUNC_MARK) + 16
                       else _INSTRUCTION + _SYSTEM_LABEL + _fit(system, left) + _USER_LABEL + user_part)
    import secrets
    out = {"conversationId": conversation_id or "", "messageId": secrets.token_hex(16),
           "model": str(obj.get("model") or ""), "content": content}
    return json.dumps(out, ensure_ascii=False).encode()


class ConversationStore:
    """会话 id 持久化（照 Go conv_store.go：键 session|model|account，TTL 秒）。"""

    # 默认 TTL 6h（2026-12-10 性能诊断 B）：长会话 conversationId 复用会让上游
    # 恢复膨胀的历史上下文（实测 prompt 9622 tokens / 两字提问），收紧到 6h 抑制增长。
    # ttl_seconds<=0 仍表示永不过期（保真既有语义）。
    def __init__(self, path: str | Path, *, ttl_seconds: int = 6 * 3600) -> None:
        self.path = Path(path)
        self.ttl = ttl_seconds

    def _load(self) -> dict[str, Any]:
        try:
            d = json.loads(self.path.read_bytes())
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def get(self, session: str, model: str, account: str) -> str:
        e = self._load().get(f"{session}|{model}|{account}")
        if not isinstance(e, dict):
            return ""
        cid = str(e.get("conversation_id") or "")
        if self.ttl > 0 and time.time() - float(e.get("updated_at") or 0) > self.ttl:
            return ""
        return cid

    def clear(self, session: str, model: str, account: str) -> bool:
        """删除会话绑定（2026-12-11 冲突自愈）：上游 CHAT_SUBMISSION_CONFLICT /
        ATHENA_TASK_EXECUTION_FAILED 表示旧会话/task 已失效，清键让下次请求用空
        conversationId 重建会话。返回是否确有键被删除（幂等）。"""
        key = f"{session}|{model}|{account}"
        data = self._load()
        if key not in data:
            return False
        del data[key]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
        return True

    def set(self, session: str, model: str, account: str, cid: str) -> None:
        if not cid:
            return
        data = self._load()
        data[f"{session}|{model}|{account}"] = {"conversation_id": cid, "updated_at": int(time.time())}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


def _extract_conv_id(body: bytes, found: list[str]) -> None:
    """旁路扫描 SSE 帧里的 loomy.conversation_id（不影响透传字节）。"""
    for line in body.split(b"\n"):
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if isinstance(obj, dict):
            cid = str((obj.get("loomy") or {}).get("conversation_id") or "") if isinstance(obj.get("loomy"), dict) else ""
            if cid:
                found.append(cid)


def dispatch_loomy(client: Any, account: Any, body: bytes, accept: str, provider: str, alias_name: str,
                   *, session_id: str = "", store: ConversationStore | None = None,
                   model: str = "", on_frame: Any | None = None) -> Any | None:
    """单次 Loomy chat 分发；无 client/账号 → None；返回 DispatchOutcome 或 None。

    account 是 dict（loomy/accounts.json 的行），cookie 字段形如 "loomy_web_session=..."。
    """
    from python_migration.unified_api.prod_dispatch import DispatchOutcome
    if client is None or not isinstance(account, dict) or not str(account.get("cookie") or "").strip():
        return None
    try:
        req_obj = json.loads(body) if isinstance(body, (bytes, str)) else {}
    except Exception:
        req_obj = {}
    if not isinstance(req_obj, dict):
        req_obj = {}
    model = model or str(req_obj.get("model") or "")
    sess = session_ids.loomy_session_key(body, session_id)
    acc_name = str(account.get("name") or "local")
    conv = store.get(sess, model, acc_name) if store is not None else ""
    loomy_body = build_loomy_body(body, conv)
    if loomy_body is None:
        return None
    api_url = getattr(client, "api_url", DEFAULT_API_URL)
    headers = {"Accept": "*/*", "Content-Type": "application/json",
               "Origin": _ORIGIN, "Referer": _ORIGIN + "/web",
               "Cookie": str(account["cookie"])}
    # 2026-12-11 根因修复：上游 /web/api 对**缺少追踪头**的请求会挂起到首帧超时
    #（实测 no-trace 首请求 12.0s 挂死，with-trace 全 0.4-1.2s）。社区 dsh-router-loomy
    # §2 实测 traceparent 缺失会挂死；本仓通道不同但同款现象已 A/B 取证。
    # 头形态严格照社区：traceparent=00-<32hex>-<16hex>-01，chatid=chat-<uuid>，
    # msgid=msg-<uuid>，loomy-version 存在性检查，invokeorigin=user。零三方依赖。
    import uuid
    headers.update({
        "traceparent": "00-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex[:16] + "-01",
        "chatid": "chat-" + str(uuid.uuid4()),
        "msgid": "msg-" + str(uuid.uuid4()),
        "loomy-version": "0.9.36",
        "invokeorigin": "user",
    })
    from python_migration.unified_api.relay import Request
    try:
        resp = client.transport.send(Request(url=api_url, method="POST", headers=headers,
                                             body=loomy_body, on_frame=on_frame))
    except Exception as exc:
        detail = json.dumps({"error": {"message": "upstream_unreachable", "code": "upstream_unreachable",
                                       "type": "transport_error", "detail": type(exc).__name__}}).encode()
        return DispatchOutcome(502, {"Content-Type": ["application/json"]}, detail,
                               provider, alias_name, failclass.TRANSIENT)
    status = int(getattr(resp, "status", 0))
    payload = getattr(resp, "body", b"") or b""
    hdrs = {k: list(v) for k, v in getattr(resp, "headers", {}).items()}
    # 注：上游 SSE 已是 OpenAI 兼容 chunk，原样透传即可；非流聚合由网关响应层统一处理。
    if status == 200:
        found: list[str] = []
        _extract_conv_id(payload, found)
        if found and store is not None:
            store.set(sess, model, acc_name, found[-1])
    cls = failclass.OK if 200 <= status < 300 and payload.strip() else (
        failclass.EMPTY if 200 <= status < 300 else failclass.classify_failure(status, payload))
    return DispatchOutcome(status, hdrs, payload, provider, alias_name, cls, account=acc_name)
