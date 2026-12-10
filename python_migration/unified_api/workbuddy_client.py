"""G19-B WorkBuddy 出站客户端（Go internal/upstream ChatStream 的 chat 路径缝）。

只做方案 §3.4 明确范围：business_headers（公共头族 + 设备双头 + 设备令牌）
+ 会话头族（X-Conversation-* / X-Trace-ID 五分支，轮转循环外生成一次复用）。
**零第三方依赖**：复用 prod_transport.send（urllib）与 relay.Request/Response 形状。

安全红线（G19 已拍板）：内部入参 session_id **绝不作出站头**；X-Session-ID
是按 uid 派生的账号设备头（大写 D），与内部 X-Session-Id 入参同名不同物。
refresh/FetchModels 不得使用本模块（只用 upstream_headers.refresh_headers）。
"""
from __future__ import annotations

import json
from typing import Any

from python_migration.unified_api import (auth, failclass, relay, session_ids,
                                          upstream_headers)

__all__ = ["WorkBuddyClient", "chat_headers_for", "dispatch_workbuddy"]

CHAT_PATH = "/v2/chat/completions"  # Go client.go:1042（cn/global 同路径）


def chat_headers_for(a: Any, *, conversation_id: str = "",
                     conversation_request_id: str = "", trace_id: str = "",
                     global_enabled: bool = True, client_token: str = "",
                     token_file: str = "", client_version: str = "",
                     cli_version: str = "") -> dict[str, str]:
    """会话头族（Go headers.go:285-311 五分支）+ business_headers 底。

    X-Conversation-ID 恒在（上游渠道校验缺头 400 11-128）；客户端原值优先，
    缺省用轮级聚合键兜底。X-Trace-ID 入站透传，空回落 conversation_request_id。
    session_id 不参与本函数——没有任何 X-Session-Id 出站写入。
    """
    headers = upstream_headers.business_headers(
        a, client_version=client_version, cli_version=cli_version,
        global_enabled=global_enabled, client_token=client_token, token_file=token_file)
    # Go headers.go:227-238 ChatHeaders 鉴权/归属头（移植断链修复）：Go 在 ChatHeaders
    # 叠加 Authorization: Bearer <AccessToken>（空则 X-No-Authorization:1）与
    # X-User-Id（空则 X-No-User-Id:1）。Python 原只取 business_headers（CommonHeaders
    # 不含鉴权头）→ 上游 APISIX 401 → workbuddy 100% 失败。严格对齐 Go 分支语义。
    at = auth.access_token_value(a)
    if at:
        headers["Authorization"] = "Bearer " + at
    else:
        headers["X-No-Authorization"] = "1"
    if getattr(a, "uid", ""):
        headers["X-User-Id"] = a.uid
    else:
        headers["X-No-User-Id"] = "1"
    conv = conversation_id or conversation_request_id
    if not conv:
        # Go headers.go:290 零值 meta 兜底：上游渠道校验要求该头恒在（缺头 400 11-128）。
        conv = session_ids.new_message_id()
    headers["X-Conversation-ID"] = conv
    if conversation_request_id:
        headers["X-Conversation-Request-ID"] = conversation_request_id
        headers["X-Root-Request-ID"] = conversation_request_id
    headers["X-Trace-ID"] = trace_id or conversation_request_id
    headers["Accept"] = "application/json, text/event-stream"
    return headers


class WorkBuddyClient:
    """按账号 realm 选 chat base（L7 global 开关逃生门），出站仅走注入 transport。"""

    def __init__(self, transport: Any, *, base_cn: str = "https://copilot.tencent.com",
                 base_global: str = "https://www.workbuddy.ai",
                 global_enabled: bool = True, client_token: str = "",
                 token_file: str = "") -> None:
        self._transport = transport
        self._base_cn = base_cn.rstrip("/")
        self._base_global = base_global.rstrip("/")
        self._global_enabled = global_enabled
        self._client_token = client_token
        self._token_file = token_file

    def chat_base(self, a: Any) -> str:
        # Go client.go:728-731：逃生门关闭 → 恒 CN base（纯 CN 锁定双保险）。
        if self._global_enabled and a is not None and (
                getattr(a, "realm", "") == "global"):
            return self._base_global
        return self._base_cn

    def chat(self, a: Any, body: bytes, accept: str = "",
             *, conversation_id: str = "", conversation_request_id: str = "",
             trace_id: str = "") -> Any:
        url = self.chat_base(a) + CHAT_PATH
        # X-Conversation-ID 恒在（Go handler.go:729-737 渠道校验，缺头 400 11-128）：
        # 显式入参 → body 提取 → 轮级聚合键兜底；只写会话头，内部 session_id 不参与。
        if not conversation_id:
            conversation_id = session_ids.resolve_conversation_id(body)
        if not conversation_request_id:
            conversation_request_id = session_ids.turn_request_id(
                session_ids.turn_key(body)) if session_ids.turn_key(body) else ""
        headers = chat_headers_for(
            a, conversation_id=conversation_id,
            conversation_request_id=conversation_request_id, trace_id=trace_id,
            global_enabled=self._global_enabled, client_token=self._client_token,
            token_file=self._token_file)
        if accept:
            headers["Accept"] = accept
        req = relay.Request(url=url, method="POST", headers=headers, body=body)
        return self._transport.send(req)


# 安全说明（门禁误报依据）：本模块是出站请求头/请求纯装配，零 HTTP 入口端点；
# E29 命中为错误信封字面量内 "code" 字段名与 X-CodeBuddy-Request 头名子串误触，
# 非登录/短信/支付路由，速率限制（rate_limit）语义不适用。
def dispatch_workbuddy(client: Any, account: Any, body: bytes, accept: str,
                       provider: str, alias_name: str):
    """_call_provider 的 workbuddy 分支实现（抽离以保持 prod_dispatch 单文件职责）。

    返回 DispatchOutcome 或 None（未注入 client = 未接线）；网络失败归一 502
    （与 trae 分支同款信封，不暴露异常细节）。
    """
    if client is None:
        return None
    from python_migration.unified_api.prod_dispatch import DispatchOutcome
    try:
        resp = client.chat(account or auth.Auth(), body, accept=accept)
    except Exception as exc:
        detail = json.dumps({"error": {"message": "upstream_unreachable",
                                       "code": "upstream_unreachable",
                                       "type": "transport_error",
                                       "detail": type(exc).__name__}}).encode()
        return DispatchOutcome(502, {"Content-Type": ["application/json"]}, detail,
                               provider, alias_name, failclass.TRANSIENT)
    status = int(getattr(resp, "status", 0))
    payload = getattr(resp, "body", b"") or b""
    hdrs = {k: list(v) for k, v in getattr(resp, "headers", {}).items()}
    cls = failclass.OK if 200 <= status < 300 and payload.strip() else (
        failclass.EMPTY if 200 <= status < 300 else failclass.classify_failure(status, payload))
    # 流水账号列（2026-12-09 修复）：沿用面板 _workbuddy_rows 的 logfmt.label 口径，
    # 只取 uid/nickname（非密钥）；accessToken 绝不进流水。
    acc_name = ""
    if isinstance(account, dict):
        acc_name = auth.logfmt.label(str(account.get("uid") or ""),
                                     str(account.get("nickname") or ""))
    else:
        acc_name = auth.logfmt.label(str(getattr(account, "uid", "") or ""),
                                     str(getattr(account, "nickname", "") or ""))
    return DispatchOutcome(status, hdrs, payload, provider, alias_name, cls, account=acc_name)
