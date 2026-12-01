"""SSE failover 门闩的失败分类器：Go ``internal/server/failclass.go`` 的确定化平移。

阶段 4 S4-1：门闩本体（``failover_stream.py``）的 ``failClass()`` 依赖本模块。
纯函数、零 I/O、零 wall-clock；golden 可逐条对拍 Go 的 ``classifyFailure``。

语义逐条照搬 Go：
- 分类优先级：error.code → error.type+message → HTTP 状态码。
- 只有 BadRequest / Refused 不可切换（Retryable=False）；其余一律保守可切。
- 400/422 分辨不出时按 Transient（可切），绝不因为「疑似参数错」短路 failover。
"""
from __future__ import annotations

import json
from typing import Any

__all__ = [
    "FailClass", "OK", "TRANSIENT", "AUTH", "QUOTA", "RATE_LIMIT",
    "MODEL_UNAVAILABLE", "UNSUPPORTED_INPUT", "BAD_REQUEST", "REFUSED", "EMPTY",
    "retryable", "classify_failure", "open_ai_error_fields",
]

OK = "ok"
TRANSIENT = "transient"
AUTH = "auth"
QUOTA = "quota"
RATE_LIMIT = "rate_limit"
MODEL_UNAVAILABLE = "model_unavailable"
UNSUPPORTED_INPUT = "unsupported_input"
BAD_REQUEST = "bad_request"
REFUSED = "refused"
EMPTY = "empty"

# 换到哪家都一样错的两类：不切换。其余一律可切（保守）。
_NON_RETRYABLE = frozenset({BAD_REQUEST, REFUSED})

# classFromErrorCode：adapter 已归一化的业务码 → 分类。
_CODE_MAP = {
    "invalid_request": BAD_REQUEST,
    "invalid_request_error": BAD_REQUEST,
    "bad_request": BAD_REQUEST,
    "upstream_waf_blocked": BAD_REQUEST,
    "model_not_found": MODEL_UNAVAILABLE,
    "model_not_enabled": MODEL_UNAVAILABLE,
    "no_benefit_package": MODEL_UNAVAILABLE,
    "upstream_concurrency_limit": RATE_LIMIT,
    "upstream_rate_limited": RATE_LIMIT,
    "rate_limit_exceeded": RATE_LIMIT,
    "quota_exceeded": QUOTA,
    "insufficient_quota": QUOTA,
    "credits_exhausted": QUOTA,
    "upstream_credential_expired": AUTH,
    "upstream_unauthorized": AUTH,
    "invalid_api_key": AUTH,
    "upstream_signature_invalid": AUTH,
    "image_not_supported": UNSUPPORTED_INPUT,
    "unsupported_input": UNSUPPORTED_INPUT,
    "content_filter": REFUSED,
    "content_policy_violation": REFUSED,
    "upstream_error": TRANSIENT,
}


class FailClass:
    """分类常量容器（对齐 Go 的 ``type FailClass string``）。"""

    OK = OK
    TRANSIENT = TRANSIENT
    AUTH = AUTH
    QUOTA = QUOTA
    RATE_LIMIT = RATE_LIMIT
    MODEL_UNAVAILABLE = MODEL_UNAVAILABLE
    UNSUPPORTED_INPUT = UNSUPPORTED_INPUT
    BAD_REQUEST = BAD_REQUEST
    REFUSED = REFUSED
    EMPTY = EMPTY


def retryable(cls: str) -> bool:
    """是否值得换下一家。只有 bad_request/refused 返回 False。"""
    return cls not in _NON_RETRYABLE


def open_ai_error_fields(body: bytes) -> tuple[str, str, str]:
    """读 OpenAI 风格错误体的 code/message/type；非字符串 code 一律忽略。

    对应 Go ``openAIErrorFields``：解析失败返回三个空串，不猜、不兜底。
    """
    if not body.strip():
        return "", "", ""
    try:
        obj: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "", "", ""
    if not isinstance(obj, dict):
        return "", "", ""
    err = obj.get("error")
    if not isinstance(err, dict):
        return "", "", ""
    raw_code = err.get("code")
    code = raw_code.strip() if isinstance(raw_code, str) else ""
    msg = err.get("message")
    typ = err.get("type")
    return (
        code,
        msg.strip() if isinstance(msg, str) else "",
        typ.strip() if isinstance(typ, str) else "",
    )


def _class_from_error_text(text: str) -> tuple[str, bool]:
    t = text.lower()
    if "invalid_request_error" in t:
        return BAD_REQUEST, True
    if "context_length_exceeded" in t or "maximum context length" in t or "prompt is too long" in t:
        return TRANSIENT, True
    if "content_filter" in t or "content policy" in t:
        return REFUSED, True
    if "rate limit" in t or "too many requests" in t:
        return RATE_LIMIT, True
    return "", False


def classify_failure(status: int, body: bytes) -> str:
    """按错误体 + 状态码给出分类；对应 Go ``classifyFailure``。"""
    if 200 <= status < 300:
        return EMPTY
    code, msg, typ = open_ai_error_fields(body)
    if code or typ or msg:
        if code in _CODE_MAP:
            return _CODE_MAP[code]
        cls, ok = _class_from_error_text(typ + " " + msg)
        if ok:
            return cls
    if status in (401, 403):
        return AUTH
    if status == 404:
        return MODEL_UNAVAILABLE
    if status == 429:  # E38 误报依据：此处只把上游 429 归类为 rate_limit，不合成 429 响应（对外 429 仅登录锁定且已带 Retry-After）
        return RATE_LIMIT
    if status >= 500:
        return TRANSIENT
    # 400/422 分辨不出：保守可切。其余兜底同样可切。
    return TRANSIENT
