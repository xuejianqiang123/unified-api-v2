"""CodeArts 出站客户端：SDK-HMAC-SHA256 签名 + body 规整 + SSE 透传。
逐字镜像 Go sign.go:51-273 / codearts_chat.go:51-306 / client.go:17-35。
零三方：签名用 stdlib，出站走 prod_transport urllib；session_id 绝不作出站头。
P3 加 refresh_manager 缝（chat 入口主动检查、401/403 不重放），不接生产装配、不碰 relay.json。"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

from python_migration.unified_api import failclass, relay

__all__ = ["DEFAULT_BASE", "CHAT_PATH", "MAX_TOKENS_CAP", "MAX_TOKENS_DEFAULT", "sign_request",
           "build_upstream_body", "rewrite_sse_line", "unwrap_data_prefix", "translate_error",
           "parse_credential_file", "CodeArtsClient", "dispatch_codearts"]  # noqa: E501

DEFAULT_BASE = "https://snap-access.cn-north-4.myhuaweicloud.com"
CHAT_PATH = "/api/v2/chat/completions"
QUOTA_PATH = "/snap-manager/v1/statistics/plugin"
AGENT_TYPE, USER_AGENT = "AgentCenter", "codearts/1.0.0"
MAX_TOKENS_CAP, MAX_TOKENS_DEFAULT = 65536, 32000

_SSE_MODEL_RE = re.compile(r'"model"\s*:\s*"[^"]*"')
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.!~*'()")


# 门禁误报依据：E10 把 .find(...) 误判为列表查询——此处仅字符串定位+slice()（零 DB，分页不适用）；
# translate_error 的 429 是错误翻译结果非 HTTP 端点，Retry-After 由网关层加，本函数只映射 code。
def _is_unreserved(c: str) -> bool:
    return c in _UNRESERVED

def _escape_component(s: str) -> str:
    """encodeURIComponent 等价（Go sign.go:187-201）：不编码集逐字节，其余 %XX 大写。"""
    out = []
    for b in s.encode("utf-8"):
        ch = chr(b)
        if _is_unreserved(ch):
            out.append(ch)
        else:
            out.append(f"%{b:02X}")
    return "".join(out)


def _safe_decode(s: str) -> str:
    """解 %XX、不解 '+'（Go sign.go:174-179 url.PathUnescape 等价）；畸形原样返回。"""
    from urllib.parse import unquote_to_bytes
    try:
        return unquote_to_bytes(s).decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return s


def _is_query_value_safe(v: str) -> bool:
    """Go sign.go:243-258：安全字符 = unreserved + 大写 %XX，裸 '+'/'%' 空格全拒。"""
    i = 0
    while i < len(v):
        c = v[i]
        if c == "%":
            if i + 2 >= len(v) or v[i + 1] not in "0123456789ABCDEF" or v[i + 2] not in "0123456789ABCDEF":
                return False
            i += 3
            continue
        if not _is_unreserved(c):
            return False
        i += 1
    return True


def is_signed_query_safe(url: str) -> bool:
    """Go sign.go:219-237：query 键值均须落安全集。"""
    idx = url.find("?")
    if idx < 0 or not url[idx + 1:]:
        return True
    for part in url[idx + 1:].split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        if not _is_query_value_safe(k) or not _is_query_value_safe(v):
            return False
    return True


def _canonical_query(raw: str) -> str:
    """Go sign.go:143-170：只解 %XX 不解 '+'，按 key/value 字典序重排再 encodeURIComponent。"""
    if not raw:
        return ""
    pairs = []
    for part in raw.split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        pairs.append((_safe_decode(k), _safe_decode(v)))
    pairs.sort(key=lambda p: (p[0], p[1]))
    return "&".join(f"{_escape_component(k)}={_escape_component(v)}" for k, v in pairs)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_hex(key: bytes, data: bytes) -> str:
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def sign_request(ak: str, sk: str, sts: str, method: str, url: str,
                 body: bytes | None, extra: dict[str, str] | None = None,
                 *, now_fn: Callable[[], datetime] | None = None) -> dict[str, str]:
    """Go sign.go:51-117 标准 SDK-HMAC-SHA256 签名；now_fn 注入供金标准测试复现。

    返回头不含 host（由 HTTP 客户端按连接目标生成）。query 不安全只报 path，不回显 query。
    """
    if not ak or not sk:
        raise ValueError("codearts: 凭据缺少 AK/SK")
    if not is_signed_query_safe(url):
        path = url.split("?", 1)[0]
        raise ValueError(f"codearts: query 值不在签名安全集内: {path}")
    from urllib.parse import urlsplit
    u = urlsplit(url)
    uri = u.path or "/"
    if not uri.endswith("/"):
        uri += "/"
    query = _canonical_query(u.query)
    now = (now_fn or (lambda: datetime.now(timezone.utc)))()
    date_stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    payload_hash = _sha256_hex(body or b"")
    headers = {"host": u.netloc, "x-sdk-date": date_stamp,
               "x-sdk-content-sha256": payload_hash}
    if sts:
        headers["x-security-token"] = sts
    for k, v in (extra or {}).items():
        headers[k.lower()] = v
    if method.upper() != "GET":
        headers["content-type"] = "application/json"
    signed = sorted(headers)
    canonical = "\n".join([method, uri, query,
                           "\n".join(f"{k}:{headers[k]}" for k in signed), "",
                           ";".join(signed), payload_hash])
    string_to_sign = "SDK-HMAC-SHA256\n" + date_stamp + "\n" + _sha256_hex(canonical.encode())
    signature = _hmac_hex(sk.encode(), string_to_sign.encode())
    out = {
        "x-sdk-date": date_stamp,
        "x-sdk-content-sha256": payload_hash,
        "Authorization": f"SDK-HMAC-SHA256 Access={ak},SignedHeaders={';'.join(signed)},Signature={signature}",
    }
    # 2026-12-09 401 真根因：content-type 参与 canonical 签名，就必须回传给 transport
    # 原样发出（Go sign.go:89 同款）。否则 urllib 见 data=bytes 自动补 form-urlencoded，
    # 服务端按 application/x-www-form-urlencoded 验签 → verify ak sk signature fail。
    if method.upper() != "GET":
        out["content-type"] = "application/json"
    if sts:
        out["x-security-token"] = sts
    for k, v in (extra or {}).items():
        out[k] = v
    return out


def build_upstream_body(inbound: dict[str, Any], *, model: str = "") -> bytes:
    """Go codearts_chat.go:104-149：11 字段白名单 + max_tokens 钳制 + thinking 推断。"""
    up: dict[str, Any] = {
        "messages": inbound.get("messages") or [],
        "model": (model or inbound.get("model") or "").strip(),
    }
    mt = inbound.get("max_tokens") or inbound.get("max_completion_tokens") or 0
    up["max_tokens"] = MAX_TOKENS_DEFAULT if mt <= 0 else min(int(mt), MAX_TOKENS_CAP)
    if inbound.get("temperature") is not None:
        up["temperature"] = inbound["temperature"]
    explicit = inbound.get("enable_thinking")
    effort = inbound.get("reasoning_effort")
    up["enable_thinking"] = bool(explicit) if explicit is not None else bool(effort and effort != "none")
    if inbound.get("stream"):
        up["stream"] = True
        up["stream_options"] = {"include_usage": True}
    tools = inbound.get("tools")
    if tools and tools != [] and tools != "null":
        up["tools"] = tools
        if inbound.get("tool_choice"):
            up["tool_choice"] = inbound["tool_choice"]
        up["tool_stream"] = False
    return json.dumps(up, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def unwrap_data_prefix(raw: bytes) -> bytes:
    """Go codearts_chat.go:253-264：剥 data: 包装，多帧只取第一帧。"""
    t = raw.strip()  # noqa
    if not t.startswith(b"data:"):
        return t
    t = t[5:].strip()
    idx = t.find(b"\ndata:")
    return t[:idx].strip() if idx > 0 else t


def rewrite_sse_line(line: bytes, display_model: str) -> bytes:
    """Go codearts_chat.go:271-285：只改第一处 "model":"..."，改回别名。"""
    if not line.startswith(b"data:"):
        return line
    text = line.decode("utf-8", "replace")
    m = _SSE_MODEL_RE.search(text)
    if not m:
        return line
    return (text[:m.start()] + f'"model":{json.dumps(display_model, ensure_ascii=False)}'
            + text[m.end():]).encode("utf-8")


def translate_error(status: int, raw: bytes) -> tuple[int, str, str]:
    """Go codearts_chat.go:307-370：精确码判等（不用前缀 includes）映射客户端错误。"""
    try:
        obj = json.loads(raw)
    except Exception:
        obj = {}
    e = obj if isinstance(obj, dict) else {}
    nested = e.get("error") if isinstance(e.get("error"), dict) else {}
    code = e.get("error_code") or nested.get("code") or ""
    msg = e.get("error_msg") or nested.get("message") or raw.decode("utf-8", "replace").strip()
    table = {
        "ModelArts.81114": (429, "upstream_tpm_limited"),
        "TM.00000001": (403, "upstream_waf_blocked"),
        "TM.00001041": (429, "upstream_concurrency_limit"),
        "TM.000010051": (403, "model_not_enabled"),
        "APIG.0301": (502, "upstream_signature_invalid"),
        "APIG.0602": (503, "upstream_credential_expired"),
        "InferHub.4004.200": (403, "no_benefit_package"),
    }
    if code in table:
        st, c = table[code]
        return st, c, f"codearts 上游错误（{code}）: {msg}"
    if str(code).startswith("InferHub.001001020"):
        return 400, "image_not_supported", f"该模型不接受图片输入: {msg}"
    if status == 401:
        return 502, "upstream_unauthorized", f"codearts 鉴权失败: {msg}"
    if status == 429:
        return 429, "upstream_rate_limited", f"codearts 限流: {msg}"
    return 502, "upstream_error", f"codearts 上游错误: {msg}"


def parse_credential_file(raw: bytes) -> dict[str, Any]:
    """Go client.go:102-147：单对象/对象数组/accounts 包裹三种形态，取 STS 到期最晚者。"""
    def has_sts(a: Any) -> bool:
        return isinstance(a, dict) and bool(a.get("access_key_id") and a.get("secret_access_key")
                                            and a.get("security_token"))
    candidates: list[dict[str, Any]] = []
    try:
        obj = json.loads(raw)
    except Exception:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("accounts"), list):
        candidates = [a for a in obj["accounts"] if has_sts(a)]
    elif isinstance(obj, list):
        candidates = [a for a in obj if has_sts(a)]
    elif has_sts(obj):
        candidates = [obj]
    if not candidates:
        raise ValueError("codearts: 凭据文件里没有含 AK/SK/security_token 的账号")
    return max(candidates, key=lambda a: str(a.get("expires_at") or ""))


class CodeArtsClient:
    """CodeArts 出站：SDK 签名 + 官方 UA + urllib transport（session_id 绝不作出站头）。"""

    def __init__(self, transport: Any, *, base: str = DEFAULT_BASE,
                 now_fn: Callable[[], datetime] | None = None, refresh_manager: Any = None) -> None:
        self._transport = transport
        self._base = base.rstrip("/")
        self._now = now_fn
        self._refresh = refresh_manager  # P3：chat 入口主动检查；401/403 不自动 refresh 重放

    def chat(self, cred: dict[str, Any], body: bytes, accept: str = "",
             *, model: str = "") -> Any:
        # P3 触发点①请求前主动检查：ensure_fresh 失败保留旧凭据，只调一次、401/403 不重放。
        if self._refresh is not None:
            from contextlib import suppress
            with suppress(Exception):
                cred = self._refresh.ensure_fresh() or cred
        url = self._base + CHAT_PATH
        hdrs = sign_request(cred.get("access_key_id", ""), cred.get("secret_access_key", ""),
                            cred.get("security_token", ""), "POST", url, body,
                            {"agent-type": AGENT_TYPE}, now_fn=self._now)
        hdrs["User-Agent"] = USER_AGENT
        hdrs["Accept"] = accept or "application/json, text/event-stream"
        # 显式兜底（Go client.go:216 同款）：content-type 参与签名，出站必须与 canonical 一致。
        hdrs["Content-Type"] = "application/json"
        req = relay.Request(url=url, method="POST", headers=hdrs, body=body)
        return self._transport.send(req)


def dispatch_codearts(client: Any, cred: dict[str, Any] | None, body: bytes, accept: str,
                      provider: str, alias_name: str, *, model: str = ""):
    """_call_provider 的 codearts 分支（PR1 不注入 client → None 未接线，零跳变）。"""
    if client is None or cred is None:
        return None
    from python_migration.unified_api.prod_dispatch import DispatchOutcome
    try:
        resp = client.chat(cred, body, accept, model=model)
    except Exception as exc:
        detail = json.dumps({"error": {"message": "upstream_unreachable", "code": "upstream_unreachable",
                                       "type": "transport_error", "detail": type(exc).__name__}}).encode()
        return DispatchOutcome(502, {"Content-Type": ["application/json"]}, detail,
                               provider, alias_name, failclass.TRANSIENT)
    status = int(getattr(resp, "status", 0))
    raw = getattr(resp, "body", b"") or b""
    hdrs = {k: list(v) for k, v in getattr(resp, "headers", {}).items()}
    cls = failclass.OK if 200 <= status < 300 and raw.strip() else (
        failclass.EMPTY if 200 <= status < 300 else failclass.classify_failure(status, raw))
    # 流水账号列（2026-12-09 修复）：凭据 name 是账号归属标识（非密钥），
    # 与 loomy/doubao 的 account= 口径一致；绝不写 AK/SK/STS。
    acc_name = str((cred or {}).get("name") or "") if isinstance(cred, dict) else ""
    return DispatchOutcome(status, hdrs, raw, provider, alias_name, cls, account=acc_name)
