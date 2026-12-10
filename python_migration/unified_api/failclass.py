"""SSE failover 门闩的失败分类器：Go ``internal/server/failclass.go`` 的确定化平移。

阶段 4 S4-1：门闩本体（``failover_stream.py``）的 ``failClass()`` 依赖本模块。
纯函数、零 I/O、零 wall-clock；golden 可逐条对拍 Go 的 ``classifyFailure``。

语义逐条照搬 Go：
- 分类优先级：error.code → error.type+message → HTTP 状态码。
- 只有 BadRequest / Refused 不可切换（Retryable=False）；其余一律保守可切。
- 400/422 分辨不出时按 Transient（可切）；2026-12-09 用户显式改判据：仅当 HTTP 400
  且错误体**明确**是参数错（OpenAI invalid_request 系 / 上游结构化 error 体非空码或
  消息，如 codearts 华为 InferHub.001001020*）才归 BAD_REQUEST 短路 failover。
  422 与裸 400 仍可切。
"""
from __future__ import annotations

import json
from typing import Any

__all__ = [
    "FailClass", "OK", "TRANSIENT", "AUTH", "QUOTA", "RATE_LIMIT",
    "MODEL_UNAVAILABLE", "UNSUPPORTED_INPUT", "BAD_REQUEST", "REFUSED", "EMPTY",
    "retryable", "classify_failure", "classify_sse_error", "classify_2xx_error",
    "open_ai_error_fields",
]

OK = "ok"
TRANSIENT = "transient"
AUTH = "auth"
QUOTA = "quota"
RATE_LIMIT = "rate_limit"
SESSION_LIMIT = "session_limit"  # TM.00001041 并发会话上限（D′-1 2026-12-10：与真限流区分）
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
    "upstream_concurrency_limit": SESSION_LIMIT,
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
    SESSION_LIMIT = SESSION_LIMIT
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


# 明确参数错 400 短路（2026-12-09 用户显式改判据；20:09 现网复验后收紧口径）。
# 初版只认顶层 error_code=InferHub.001001020*，现网 20:09 五家全败链里 codearts
# 400 仍判 transient——真实 body 形态未命中该窄前缀。改为与 translate_error 同口径：
# 顶层 error_code/error_msg 或嵌套 error.code/message/type 任一非空 → 上游已明确
# 拒绝请求，换 provider 无用。已知可切码（AUTH/QUOTA/RATE_LIMIT）在下方先映射，
# 裸 400 / error:{} / 非 JSON 仍可切（红线：不扩大到 422，不误伤可恢复场景）。
_HUAWEI_PARAM_PREFIXES = ("InferHub.001001020",)


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _json_huawei_code(body: bytes) -> str:
    """从错误体提取华为码（顶层 error_code / 嵌套 error.code），非 dict 或不可解析返回空。"""
    try:
        obj: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(obj, dict):
        return ""
    code = obj.get("error_code")
    if isinstance(code, str) and code.strip():
        return code.strip()
    err = obj.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        if isinstance(code, str) and code.strip():
            return code.strip()
    return ""


def huawei_code_class(code: str) -> str:
    """华为码 → failclass，单一真值源（HTTP 400 外壳 / 2xx SSE 帧共用）。

    码表来源：codearts_client.translate_error（Go codearts_chat.go:307-370）。
    未知码返回空串，由调用方按各自兜底处理。2026-12-09 21:49 现网缺陷：
    同一码在两条路径分类不同（TM.000010051 外壳短路 vs SSE 可切），此处合一。
    """
    if not isinstance(code, str) or not code.strip():
        return ""
    code = code.strip()
    if code.startswith("InferHub.001001020"):
        return BAD_REQUEST  # 图片参数错，明确拒绝
    return _HUAWEI_SSE_CODE_MAP.get(code, "")


def _explicit_400_error(status: int, body: bytes) -> bool:
    """HTTP 400 + 上游结构化错误（非空 code/msg/type）→ 明确参数错。纯函数、无副作用。

    已知华为码先由 huawei_code_class 分类（可切码不再误短路）；未知结构化错误
    仍归 BAD_REQUEST（保住 20:09 五家全败链的修复）。
    """
    if status != 400 or not body:
        return False
    try:
        obj: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(obj, dict):
        return False
    code = obj.get("error_code")
    code = code.strip() if isinstance(code, str) else ""
    if huawei_code_class(code):
        return False  # 已知码交给 classify_failure 用码表分类
    if _nonempty_str(code) or _nonempty_str(obj.get("error_msg")):
        return True
    err = obj.get("error")
    if not isinstance(err, dict):
        return False
    nested = err.get("code")
    nested = nested.strip() if isinstance(nested, str) else ""
    if huawei_code_class(nested):
        return False
    return any(_nonempty_str(err.get(k)) for k in ("code", "message", "type"))


def classify_failure(status: int, body: bytes) -> str:
    """按错误体 + 状态码给出分类；对应 Go ``classifyFailure``。

    2026-12-09 改判据（用户显式授权）：HTTP 400 + 明确参数错（OpenAI invalid_request
    系 / codearts 华为 InferHub.001001020* / 上游结构化 error 体）→ BAD_REQUEST，
    短路 failover 减少无效调用。已知可切码先映射；422 / 裸 400 / error:{} / 非 JSON
    仍按既有语义可切（只收窄，不扩大到 422）。
    """
    if 200 <= status < 300:
        return EMPTY
    code, msg, typ = open_ai_error_fields(body)
    if code or typ or msg:
        if code in _CODE_MAP:
            return _CODE_MAP[code]
        cls, ok = _class_from_error_text(typ + " " + msg)
        if ok:
            return cls
    # 已知华为码：单一码表，外壳 400 与 2xx SSE 帧同分类（21:49 可靠性缺陷修复）。
    huawei = _json_huawei_code(body)
    if huawei:
        kc = huawei_code_class(huawei)
        if kc:
            return kc
    if _explicit_400_error(status, body):
        return BAD_REQUEST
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


# 2xx SSE 内嵌业务错误（2026-12-09 积分耗尽不切换根因）：上游把失败包在
# ``data: {"error":{...}}`` 帧里、HTTP 外壳仍 200。裸 2xx 归 EMPTY 的语义不动，
# 这里只多一条「帧内 error 对象」识别口，供 dispatch 复检调用。
_QUOTA_TEXT = (
    "quota", "exceeded", "credit", "insufficient", "balance", "额度", "积分", "余额",
)
_AUTH_TEXT = (
    "unauthorized", "unauthorised", "invalid api key", "credential", "token expired",
    "forbidden", "authentication", "未授权", "鉴权", "登录",
)
_RATE_TEXT = (
    "rate limit", "too many requests", "concurrency", "throttl", "限流", "频繁",
)
_MODEL_TEXT = (
    "model", "模型", "not found", "not enabled", "no benefit", "不在您的可用范围",
    "不可用", "不在可用范围",
)
# 成功码 envelope：code 为这些值时不算失败（loomy/国内平台常见 0/"0"/"200"/"ok"）。
_SUCCESS_CODES = frozenset({"0", "200", "ok", "success", "true", "00000"})

# 2026-12-09 20:20 全量排查补漏：codearts 把错误塞在 2xx SSE 帧**顶层** error_code
# （无嵌套 error 对象），如 data:{"text":"[DONE]","error_code":"TM.000010051",...}。
# 码表与 codearts_client.translate_error 同款（保真，不另造分类）：
_HUAWEI_SSE_CODE_MAP = {
    "ModelArts.81114": QUOTA,            # 上游 TPM 限流
    "TM.00000001": BAD_REQUEST,          # WAF 拦截
    "TM.00001041": SESSION_LIMIT,        # 并发会话上限 3 个（D′-1：非 TPM 限流）
    "TM.000010051": MODEL_UNAVAILABLE,   # 模型未启用/无权益
    "APIG.0301": AUTH,                   # 签名错
    "APIG.0602": AUTH,                   # 凭据过期
    "InferHub.4004.200": MODEL_UNAVAILABLE,
}


def _class_from_embedded_text(text: str) -> str:
    """内嵌 error 的文本兜底分类（code 命中 _CODE_MAP 时优先 code）。"""
    t = text.lower()
    cls, ok = _class_from_error_text(t)
    if ok:
        return cls
    if any(k in t for k in _MODEL_TEXT):
        return MODEL_UNAVAILABLE
    if any(k in t for k in _QUOTA_TEXT):
        return QUOTA
    if any(k in t for k in _AUTH_TEXT):
        return AUTH
    if any(k in t for k in _RATE_TEXT):
        return RATE_LIMIT
    # error 对象存在但语义不明：保守可切（与 classify_failure 兜底一致）。
    return TRANSIENT


def classify_sse_error(body: bytes) -> str:
    """扫描 2xx 响应体的 ``data:`` 帧，返回内嵌业务错误的分类；无错误帧返回 OK。

    只认「data: 行的顶层 JSON 对象含 error 字段且 error 为 dict」这一种形态：
    - ``[DONE]``、非 data: 行、解析失败帧一律跳过；
    - error 藏在 choices[].delta.content 内的文本不算（防正常回复误切）；
    - code 命中 _CODE_MAP 直接用码分类，否则走文本兜底。

    纯函数、零 I/O。本函数**不**改变 classify_failure 对裸 2xx→EMPTY 的既有语义，
    两者职责分离：前者查「帧内藏的错」，后者查「HTTP 外壳的错」。
    """
    if not body:
        return OK
    for raw in body.splitlines():
        line = raw.strip()
        if isinstance(line, bytes):
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
        else:
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip().encode("utf-8")
        if not payload or payload == b"[DONE]":
            continue
        try:
            obj: Any = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        err = obj.get("error")
        if not isinstance(err, dict):
            # codearts 2xx 帧顶层 error_code/error_msg（无嵌套 error 对象）。
            top_code = obj.get("error_code")
            top_msg = obj.get("error_msg")
            top_code = top_code.strip() if isinstance(top_code, str) else ""
            top_msg = top_msg.strip() if isinstance(top_msg, str) else ""
            if top_code or top_msg:
                kc = huawei_code_class(top_code)
                if kc:
                    return kc
                return _class_from_embedded_text(top_msg or top_code)
            continue
        raw_code = err.get("code")
        code = raw_code.strip() if isinstance(raw_code, str) else ""
        if code in _CODE_MAP:
            return _CODE_MAP[code]
        msg = err.get("message")
        typ = err.get("type")
        text = " ".join(x for x in (typ, msg) if isinstance(x, str)).strip()
        if not code and not text:
            continue  # error:{} 空对象：不构成失败信号，防误切
        return _class_from_embedded_text(text)
    return OK


def classify_2xx_error(body: bytes) -> str:
    """2xx 响应体内嵌业务错误的统一分类口（SSE 帧 + 裸 JSON envelope）。

    两层扫描，命中即返回、都不命中返回 OK：
    1. SSE ``data:`` 帧内 error 对象 → 转 ``classify_sse_error``（既有语义不动）；
    2. 裸 JSON envelope：整段 body 解析为 dict，以下任一构成失败信号——
       - ``error`` 为 dict（非空，code/文本分类）；
       - ``success`` 显式 false；
       - ``code`` 非成功码（不在 _SUCCESS_CODES）且伴随 desc/message/msg/error_msg 文本。

    防误切（关键）：正常 chat 响应带非空 ``choices`` 一律 OK；``data:{}``、
    仅 ``trace_id``、成功码 envelope（0/"0"/"200"/"ok"）一律 OK。
    code 字段单独出现无错误文本不算（很多平台 code 是业务流水号，非错误码）。

    纯函数、零 I/O。dispatch 复检统一走本口，覆盖 trae SSE 与 loomy 裸 JSON 两形态。
    """
    sse_cls = classify_sse_error(body)
    if sse_cls != OK:
        return sse_cls
    if not body:
        return OK
    try:
        obj: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return OK
    if not isinstance(obj, dict):
        return OK
    # 正常 chat 响应：非空 choices → 成功，绝不误切。
    choices = obj.get("choices")
    if isinstance(choices, list) and choices:
        return OK
    # error 对象（非 data: 帧的裸 JSON 形态）。
    err = obj.get("error")
    if isinstance(err, dict):
        raw_code = err.get("code")
        code = raw_code.strip() if isinstance(raw_code, str) else ""
        if code in _CODE_MAP:
            return _CODE_MAP[code]
        msg = err.get("message")
        typ = err.get("type")
        text = " ".join(x for x in (typ, msg) if isinstance(x, str)).strip()
        if code and code.lower() not in _SUCCESS_CODES:
            return _class_from_embedded_text(text or code)
        if text:
            return _class_from_embedded_text(text)
    # success 显式 false。
    if obj.get("success") is False:
        text = " ".join(str(obj.get(k, "")) for k in ("desc", "message", "msg", "error_msg"))
        return _class_from_embedded_text(text.strip() or str(obj.get("code", "")))
    # code 非成功码 + 错误文本（loomy 100003 形态）。
    raw_code = obj.get("code")
    code = str(raw_code).strip() if isinstance(raw_code, (str, int, float)) else ""
    if code and code.lower() not in _SUCCESS_CODES:
        desc = " ".join(str(obj.get(k, "")) for k in ("desc", "message", "msg", "error_msg"))
        if desc.strip():
            if code in _CODE_MAP:
                return _CODE_MAP[code]
            return _class_from_embedded_text(desc.strip())
    return OK
