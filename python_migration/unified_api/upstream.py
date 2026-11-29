"""阶段 3 S3：Go ``internal/upstream``（25 文件 / 6,533 行）整包 Python 等价实现。

边界：并列实现 + golden 对拍，不接生产流量。

覆盖：
  * 纯函数岛 —— cache_key / payload / sanitize / hint / context_catalog /
    effort_catalog / Classify / ParseRetryAfter / ParseRateReset / SSE Aggregate /
    模型形态判定 / 静态表 / 时区与补签自然日。
  * 5 处全局 mu → 实例属性 + ``reset()``（GlobalModelsCache / ModelCatalogCache /
    ModelsDevCache / ClientMemo / DeviceTokenCache）。
  * 4 类 goroutine → ``TaskScheduler`` + ``FakeClock.tick()`` 受控调度。
  * 三段协议壳复用 ``upstream_refresh.py``，不重复实现。

golden 中 id/created（time.Now().UnixNano 派生）忽略；重置时间固定 UTC+8。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import auth, gojson, logfmt, upstream_refresh
from python_migration.unified_api.testkit import FakeFS

__all__ = [
    "UTC8", "ErrKind", "Classify", "GatewayHint", "FrameKind", "Aggregate",
    "EmptyStreamError", "inject_prompt_cache_key", "prepare_body",
    "parse_retry_after", "parse_rate_reset", "GlobalModelsCache",
    "ModelCatalogCache", "ModelsDevCache", "ClientMemo", "DeviceTokenCache",
    "TaskScheduler", "Client",
]

UTC8 = timezone(timedelta(hours=8), "UTC+8")
ZERO = datetime(1, 1, 1, tzinfo=timezone.utc)


# ---- ErrKind（字符串与 Go ErrKind.String() 一一对应）----

class ErrKind:
    NONE = "none"
    HARD_CREDIT = "hard_credit"
    SOFT_RATE = "soft_rate"
    SESSION_DEAD = "session_dead"
    NOT_FOUND = "not_found"
    SERVER = "server"
    CONTENT_BLOCKED = "content_blocked"
    BAD_PARAMS = "bad_params"
    ACCOUNT_FAULT = "account_fault"
    MODEL_BLOCKED = "model_blocked"
    WAF_BLOCK = "waf_block"
    PROMPT_TOO_LONG = "prompt_too_long"
    IMAGE_INVALID = "image_invalid"
    TOOL_CALL_MISMATCH = "tool_call_mismatch"
    CLIENT = "client"


_MODE = {"fold": 0, "exact": 1, "lower": 2}


def _hit(body: str, lower: str, patterns: tuple[str, ...] | list[str], mode: int) -> bool:
    for pat in patterns:
        if mode == _MODE["fold"]:
            if pat.lower() in lower or pat in body:
                return True
        elif mode == _MODE["exact"]:
            if pat in body:
                return True
        else:
            if pat in lower:
                return True
    return False


_HARD_RULE = (
    "insufficient credit", "no credit", "credit exhausted", "credits exhausted",
    "out of credit", "quota exceeded", "quota exhaust", "payment required",
    "credit not enough", "not enough credit",
    "积分不足", "额度不足", "余额不足", "积分用完", "额度用尽", "没有积分",
)
_SOFT_RULE = (
    "rate limit", "rate-limiting", "rate-limited", "too many requests", "too many",
    "usage limit", "请求过于频繁", "限流",
)
_SESSION_DEAD = ("Offline user session not found", "12153")
_ACCOUNT_FAULT = ("request illegal", "trial not activated", "trial version is not yet activated")
_CONTENT_BLOCKED = ("blocked by security policy", "unapproved channel", "illegal api invocation")
_BAD_PARAMS = ("Unmarshal chat params failed", '"code":11101')
_INVALID_IMAGE = ("invalid image_url content", "invalid_image_data", "replace the image")
_PROMPT_TOO_LONG = ('"code":11115', '"code":"11115"', "prompt is too long")
_MODEL_BLOCK_MSG = "service info not found"
_RE_MODEL_RATE = re.compile(r'"code"\s*:\s*"?6004"?')
_RE_RESET_CN = re.compile(r"将在 (.+?) 重置")
_RE_RESET_EN = re.compile(r"reset at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", re.I)


def is_model_rate_limit(body: str) -> bool:
    return bool(_RE_MODEL_RATE.search(body))


def _json_nodes(body: str) -> list[dict[str, Any]]:
    try:
        root = json.loads(body)
    except Exception:
        return []
    if not isinstance(root, dict):
        return []
    nodes = [root]
    inner = root.get("error")
    if isinstance(inner, dict):
        nodes.append(inner)
    return nodes


def is_model_blocked(status: int, body: str) -> bool:
    if status not in (400, 404) or not body:
        return False
    if "11102" not in body and _MODEL_BLOCK_MSG not in body.lower():
        return False
    code, msg = "", ""
    for node in _json_nodes(body):
        for key in ("code", "errCode", "error_code"):
            if key in node and node[key] is not None and not code:
                code = str(node[key]).strip()
        for key in ("msg", "message"):
            v = node.get(key)
            if isinstance(v, str) and v and not msg:
                msg = v.strip()
    return code == "11102" or _MODEL_BLOCK_MSG in msg.lower()


def has_business_envelope(body: str) -> bool:
    return '"code":' in body or '"msg":' in body


def is_waf_blocked(status: int, body: str) -> bool:
    return status == 403 and not has_business_envelope(body)


def _has_business_code(body: str, want: str) -> bool:
    def walk(node: Any) -> bool:
        if isinstance(node, dict):
            if "code" in node and str(node["code"]).strip() == want:
                return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    return walk(json.loads(body)) if body else False


def _is_prompt_too_long_status(status: int) -> bool:
    return status in (400, 404, 413)


def classify(status: int, body: str) -> str:
    """对应 Go Classify：判定顺序从严到宽，与 client.go:546 逐层对齐。"""
    if is_model_blocked(status, body):
        return ErrKind.MODEL_BLOCKED
    if status == 402:
        return ErrKind.HARD_CREDIT
    lower = body.lower()
    if _hit(body, lower, _SESSION_DEAD, _MODE["exact"]):
        return ErrKind.SESSION_DEAD
    if _hit(body, lower, _ACCOUNT_FAULT, _MODE["fold"]):
        return ErrKind.ACCOUNT_FAULT
    if status == 429 and _has_business_code(body, "14018"):
        return ErrKind.HARD_CREDIT
    if status == 429:
        return ErrKind.SOFT_RATE
    if _hit(body, lower, _HARD_RULE, _MODE["fold"]):
        return ErrKind.HARD_CREDIT
    if _hit(body, lower, _SOFT_RULE, _MODE["fold"]):
        return ErrKind.SOFT_RATE
    if _is_prompt_too_long_status(status) and _hit(body, lower, _PROMPT_TOO_LONG, _MODE["fold"]):
        return ErrKind.PROMPT_TOO_LONG
    if status == 404:
        return ErrKind.NOT_FOUND
    if status >= 500:
        return ErrKind.SERVER
    if is_waf_blocked(status, body):
        return ErrKind.WAF_BLOCK
    if status == 400 and (_hit(body, lower, _INVALID_IMAGE, _MODE["fold"]) or
                          bool(re.search(r'"code"\s*:\s*"?11135"?', body))):
        return ErrKind.IMAGE_INVALID
    if status == 400 and ("tool calls and tool results do not match" in lower or
                          "tool_call_sequence_broken" in lower or
                          bool(re.search(r'"code"\s*:\s*"?11148"?', body))):
        return ErrKind.TOOL_CALL_MISMATCH
    if status >= 400:
        if _hit(body, lower, _CONTENT_BLOCKED, _MODE["lower"]):
            return ErrKind.CONTENT_BLOCKED
        if _hit(body, lower, _BAD_PARAMS, _MODE["exact"]):
            return ErrKind.BAD_PARAMS
        return ErrKind.CLIENT
    return ErrKind.NONE


# ---- hint ----

_HINT_BY_KIND = {
    ErrKind.PROMPT_TOO_LONG: "request context exceeds the model's limit; reduce history/message size",
    ErrKind.IMAGE_INVALID: "image request was rejected by upstream; check image_url format and image data",
    ErrKind.WAF_BLOCK: "upstream WAF blocked the gateway; retry after the block window",
    ErrKind.SOFT_RATE: "rate limited by upstream; retry after reset",
    ErrKind.ACCOUNT_FAULT: "account-level fault at upstream (auth/quota state); the gateway will rotate or disable this account",
    ErrKind.SESSION_DEAD: "account session expired at upstream; the account is disabled until re-login",
    ErrKind.HARD_CREDIT: "account credits exhausted at upstream; waiting for daily check-in to restore",
    ErrKind.MODEL_BLOCKED: "upstream has no such model on this backend; switch model or retry on another account",
    ErrKind.CONTENT_BLOCKED: "request content was rejected by content policy; adjust the prompt and retry",
}
NO_HEALTHY_ACCOUNT_HINT = "no healthy account available in pool; check /status or retry later"


def _is_model_param_invalid(body: str) -> bool:
    lower = body.lower()
    return ("11133" in lower or "model_param_invalid" in lower or
            "invalid request parameters" in lower or
            "request parameters do not meet the current model requirements" in lower)


def _is_invalid_image_data(body: str) -> bool:
    lower = body.lower()
    return ("11135" in lower or "invalid_image_data" in lower or
            "replace the image" in lower or "invalid image data" in lower)


def gateway_hint(kind: str, msg: str, ctx: dict[str, Any] | None = None) -> str:
    ctx = ctx or {}
    if _is_model_param_invalid(msg):
        if (ctx.get("has_image") and ctx.get("model_in_catalog") and
                not ctx.get("model_supports_images")):
            return ("model " + str(ctx.get("model", "")) +
                    " does not support images; pick one with supports_images=true from /v1/models")
        return ("request parameters were rejected by the model provider; "
                "check message format and model capabilities")
    if _is_invalid_image_data(msg):
        return "image data rejected by upstream; use a real/valid image, may need a new conversation"
    return _HINT_BY_KIND.get(kind, "")


def frame_kind(payload: str) -> str:
    if not payload or payload == "[DONE]":
        return ErrKind.NONE
    if is_model_rate_limit(payload):
        return ErrKind.SOFT_RATE
    try:
        obj = json.loads(payload)
    except Exception:
        return ErrKind.NONE
    msg = (obj.get("error") or {}).get("message", "") if isinstance(obj, dict) else ""
    if not msg:
        return ErrKind.NONE
    return classify(400, msg)


# ---- context / effort 静态表 ----

DEFAULT_CONTEXT_WINDOW = 1_000_000
_CONTEXT_CAP: dict[str, tuple[int, int]] = {
    "glm-5.2": (1_000_000, 131072), "glm-5.1": (200_000, 131072),
    "glm-5.3": (1_000_000, 131072), "glm-5.3-flash": (1_000_000, 131072),
    "glm-5v-turbo": (200_000, 131072),
    "kimi-k2.7": (256_000, 65536), "kimi-k2.6": (256_000, 262144),
    "kimi-k2.5": (164_000, 262144), "kimi-k3": (1_048_576, 131072),
    "kimi-k2.8-preview": (1_048_576, 0),
    "minimax-m3": (512_000, 512000), "hy3": (192_000, 64000),
    "hy3-preview": (262_144, 64000), "hy4-preview": (1_000_000, 64000),
    "hy4-preview-x": (1_000_000, 64000),
    "deepseek-v4-pro": (1_000_000, 384000), "deepseek-v4-flash": (1_000_000, 384000),
    "deepseek-v4.1-flash": (1_000_000, 384000),
    "gpt-6-astra": (1_050_000, 128000), "gpt-5.6-sol": (1_050_000, 128000),
    "gpt-5.6-terra": (1_050_000, 128000), "gpt-5.6-luna": (1_050_000, 128000),
    "gpt-5.5": (1_050_000, 128000), "gpt-5.4": (1_050_000, 128000),
    "gpt-5.3-codex": (400_000, 128000), "gemini-3.5-flash": (1_048_576, 65536),
    "auto": (168_000, 0),
}
_CN_EFFORT: dict[str, tuple[list[str], str]] = {
    "deepseek-v4-flash": (["low", "high", "max"], ""),
    "deepseek-v4.1-flash": (["low", "high", "max"], "high"),
    "deepseek-v4-pro": (["low", "high", "xhigh"], "high"),
    "hy4-preview": (["high"], "high"), "hy4-preview-x": (["high"], ""),
    "hy3": (["low", "high"], "high"), "hy3-x": (["low", "high"], "high"),
    "glm-5.3": (["low", "high", "max"], "high"),
    "glm-5.3-flash": (["low", "high", "max"], "high"),
    "glm-5.2": (["high", "xhigh"], "high"), "glm-5.1": (["medium"], ""),
    "glm-5v-turbo": (["medium"], ""), "kimi-k3-1": (["medium"], ""),
    "kimi-k2.7": (["medium"], ""), "kimi-k2.6": (["medium"], ""),
    "minimax-m3": (["medium"], ""),
}
_GLOBAL_EFFORT: dict[str, tuple[list[str], str]] = {
    "fast-model": (["medium"], ""), "balanced-model": (["medium"], ""),
    "primary-model": (["high"], ""), "hy4-preview-f": (["high"], "high"),
    "hy3": (["low", "high"], "high"), "deepseek-v4.1-flash": (["high"], ""),
    "gpt-6-astra": (["low", "medium", "high", "xhigh", "max"], "high"),
    "gpt-5.6-sol": (["low", "medium", "high", "xhigh", "max"], "high"),
    "gpt-5.6-terra": (["low", "medium", "high", "xhigh", "max"], "high"),
    "gpt-5.6-luna": (["low", "medium", "high", "xhigh", "max"], "high"),
    "gpt-5.5": (["low", "medium", "high", "xhigh"], "high"),
    "gpt-5.4": (["low", "medium", "high", "xhigh"], "high"),
    "gpt-5.3-codex": (["medium"], ""), "gemini-3.5-flash": (["medium"], ""),
    "glm-5.3": (["low", "high", "max"], "high"),
    "glm-5.2": (["high", "xhigh"], "high"), "kimi-k3": (["medium"], ""),
    "kimi-k2.6": (["medium"], ""),
}


def context_window_listing(model: str, remote: int) -> int:
    if remote > 0:
        return remote
    cap = _CONTEXT_CAP.get(model)
    return cap[0] if cap and cap[0] > 0 else DEFAULT_CONTEXT_WINDOW


def max_output_tokens_listing(model: str, remote: int) -> tuple[int, bool]:
    if remote > 0:
        return remote, True
    cap = _CONTEXT_CAP.get(model)
    if cap and cap[1] > 0:
        return cap[1], True
    return 0, False


def _realm_key(realm: str) -> str:
    return "global" if str(realm).strip().lower() == "global" else "cn"


def effort_listing(realm: str, model: str, remote_efforts: list[str] | None,
                   remote_default: str) -> tuple[list[str] | None, str]:
    if remote_efforts:
        efforts, default = list(remote_efforts), remote_default
    else:
        table = _GLOBAL_EFFORT if _realm_key(realm) == "global" else _CN_EFFORT
        efforts, default = table.get(model, ([], ""))
        efforts = list(efforts)
    if not efforts:
        return None, ""
    return efforts, (default if default and default in efforts else "")


# ---- cache key / payload ----

def inject_prompt_cache_key(body: bytes, uid: str, conversation_id: str) -> bytes:
    if not body:
        return body
    try:
        obj = json.loads(body)
    except Exception:
        return body
    if not isinstance(obj, dict):
        return body
    existing = obj.get("prompt_cache_key")
    if isinstance(existing, str) and existing:
        return body
    conv = conversation_id
    for key in ("conversation_id", "conversationId"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            conv = v.strip()
            break
    uid8 = uid[:8] if uid else "-"
    digest = hashlib.sha256((uid + "|" + conv).encode("utf-8")).hexdigest()[:32]
    obj["prompt_cache_key"] = "wb2a-" + uid8 + "-" + digest
    return gojson.dumps(obj)


_EFFORT_RANK = {"off": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}


def _normalize_effort(obj: dict[str, Any], efforts: dict[str, list[str]] | None,
                      defaults: dict[str, str] | None) -> None:
    model = obj.get("model")
    if not isinstance(model, str) or not model:
        return
    if not efforts:
        return
    supported = efforts.get(model)
    if not supported:
        return
    key = ""
    if "reasoning_effort" in obj:
        key = "reasoning_effort"
    elif "reasoningEffort" in obj:
        key = "reasoningEffort"
    if not key:
        d = (defaults or {}).get(model, "")
        if d:
            obj["reasoning_effort"] = d
            key = "reasoning_effort"
        else:
            return
    want = str(obj[key]).strip().lower()
    if want in supported:
        return
    rank = _EFFORT_RANK.get(want, -1)
    lower = [s for s in supported if _EFFORT_RANK.get(s, -1) <= rank and _EFFORT_RANK.get(s, -1) >= 0]
    obj[key] = max(lower, key=lambda s: _EFFORT_RANK[s]) if lower else min(
        supported, key=lambda s: _EFFORT_RANK.get(s, 99))


def _normalize_tool_choice(obj: dict[str, Any]) -> None:
    if "tool_choice" not in obj:
        return
    tc = obj["tool_choice"]
    if isinstance(tc, str):
        if tc.strip().lower() == "none":
            del obj["tool_choice"]
            obj.pop("tools", None)
            obj.pop("functions", None)
        return
    if not isinstance(tc, dict):
        del obj["tool_choice"]
        return
    typ = str(tc.get("type", "")).strip().lower()
    if typ == "none":
        del obj["tool_choice"]
        obj.pop("tools", None)
        obj.pop("functions", None)
    elif typ in ("auto", "required"):
        obj["tool_choice"] = typ
    elif typ == "function":
        fn = tc.get("function")
        name = ""
        if isinstance(fn, dict):
            name = str(fn.get("name", ""))
        if not name:
            name = str(tc.get("name", ""))
        obj["tool_choice"] = name.strip() if name.strip() else "auto"
    else:
        del obj["tool_choice"]


def prepare_body(src: bytes, sanitize: bool = False,
                 efforts: dict[str, list[str]] | None = None,
                 defaults: dict[str, str] | None = None) -> bytes:
    """对应 Go PrepareBodyOptWithEffortsAndDefault 的确定性改写管线。"""
    if not src:
        return src
    try:
        obj = json.loads(src)
    except Exception:
        return src
    if not isinstance(obj, dict):
        return src
    obj["stream"] = True
    # max_completion_tokens → max_tokens（别名一律删；显式优先；非正不翻译）
    if "max_completion_tokens" in obj:
        alias = obj.pop("max_completion_tokens")
        if "max_tokens" not in obj and isinstance(alias, (int, float)) and not isinstance(alias, bool):
            if alias > 0 and alias == int(alias):
                obj["max_tokens"] = int(alias)
    if "stream_options" not in obj:
        obj["stream_options"] = {"include_usage": True}
    _normalize_tool_choice(obj)
    # 图片 URL 归一化：上游只认 OpenAI 对象形态
    msgs = obj.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict) or part.get("type") != "image_url":
                        continue
                    iu = part.get("image_url")
                    if isinstance(iu, str):
                        part["image_url"] = {"url": iu}
        if sanitize:
            for m in msgs:
                if isinstance(m, dict):
                    for k in ("reasoning_content", "reasoning", "thinking"):
                        if k in m and m.get("role") == "user":
                            del m[k]
    _normalize_effort(obj, efforts, defaults)
    return gojson.dumps(obj)


# ---- retry-after / rate reset / 时区 ----

def parse_retry_after(headers: dict[str, str] | None, now: datetime | None = None) -> tuple[float, bool]:
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    for name, scale in (("retry-after", 1.0), ("retry-after-ms", 0.001)):
        v = str(hdrs.get(name, "")).strip()
        if not v or not v.isdigit():
            continue
        n = int(v)
        if n <= 0 or n * scale > 7200:
            continue
        return n * scale, True
    v = str(hdrs.get("x-ratelimit-reset", "")).strip()
    if v.isdigit() and len(v) <= 16:
        n = int(v)
        sec = n // 1000 if len(v) >= 12 else n
        base = (now or datetime.now(timezone.utc)).timestamp()
        remain = sec - base
        if 0 < remain <= 7200:
            return remain, True
    return 0.0, False


def _fmt_utc(dt: datetime) -> str:
    return (f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T"
            f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}Z")


def parse_rate_reset(body: str) -> tuple[str, bool]:
    m = _RE_RESET_CN.search(body) or _RE_RESET_EN.search(body)
    if not m:
        return _fmt_utc(ZERO), False
    ts = m.group(1).strip()
    if ts.endswith(" UTC+8"):
        ts = ts[:-len(" UTC+8")]
    try:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC8)
    except ValueError:
        return _fmt_utc(ZERO), False
    return _fmt_utc(dt.astimezone(timezone.utc)), True


def soft_rate_reset_loc() -> str:
    return "UTC+8"


def growth_yesterday_date(now: datetime | str) -> str:
    if isinstance(now, str):
        now = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    d = now.astimezone(UTC8).date() - timedelta(days=1)
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def heatmap_day_score(cells: list[dict[str, Any]], date: str) -> tuple[int, bool]:
    for c in cells:
        if str(c.get("date", ""))[:10] == date:
            return int(c.get("score", 0)), True
    return 0, False


# ---- SSE Aggregate ----

class EmptyStreamError(RuntimeError):
    pass


def aggregate(sse: str | bytes) -> dict[str, Any]:
    """对应 Go sse.Aggregate；id/created 不产出（golden 忽略 wall-clock）。"""
    text = sse.decode("utf-8", "replace") if isinstance(sse, bytes) else sse
    valid = 0
    content: list[str] = []
    reasoning: list[str] = []
    finish = "stop"
    usage: dict[str, Any] | None = None
    model = ""
    saw_done = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            saw_done = True
            continue
        try:
            obj = json.loads(data)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        valid += 1
        if isinstance(obj.get("model"), str):
            model = obj["model"]
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else (
                ch.get("message") if isinstance(ch.get("message"), dict) else {})
            if isinstance(delta.get("content"), str) and delta["content"]:
                content.append(delta["content"])
            if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                reasoning.append(delta["reasoning_content"])
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    if valid == 0:
        raise EmptyStreamError("upstream stream contained no valid data events")
    message: dict[str, Any] = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    out: dict[str, Any] = {
        "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage is not None:
        out["usage"] = usage
    return out


# ---- 5 处全局 mu → 实例属性 + reset ----

class _Stateful:
    """所有缓存共用的实例级锁 + reset 契约（替代 5 处 Go 包级 mu）。"""

    def __init__(self) -> None:
        self._mu = threading.RLock()
        self.reset()

    def reset(self) -> None:
        raise NotImplementedError


class GlobalModelsCache(_Stateful):
    def reset(self) -> None:
        with self._mu:
            self.models: list[dict[str, Any]] = []
            self.fingerprint = ""
            self.updated_at: datetime | None = None
            self.inflight = False

    def set(self, models: list[dict[str, Any]], fingerprint: str = "") -> None:
        with self._mu:
            self.models = list(models)
            self.fingerprint = fingerprint
            self.updated_at = datetime.now(timezone.utc)


class ModelCatalogCache(_Stateful):
    def reset(self) -> None:
        with self._mu:
            self.catalog: dict[str, Any] = {}
            self.loaded = False
            self.inflight = False


class ModelsDevCache(_Stateful):
    def reset(self) -> None:
        with self._mu:
            self.entries: dict[str, Any] = {}
            self.etag = ""
            self.inflight = False


class ClientMemo(_Stateful):
    def reset(self) -> None:
        with self._mu:
            self.responses: dict[str, Any] = {}
            self.pending: dict[str, Any] = {}
            self.device_token = ""


class DeviceTokenCache(_Stateful):
    def reset(self) -> None:
        with self._mu:
            self.tokens: dict[str, str] = {}
            self.inflight = False


# ---- 4 类 goroutine → TaskScheduler + FakeClock.tick 受控调度 ----

GOROUTINE_TASKS = ("client_refresh", "global_models_refresh", "modelsdev_refresh", "idle_monitor")


class TaskScheduler:
    """受控调度器：不启真线程，显式 tick 推进 4 类后台任务。"""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.clock = clock or FakeClock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self.runs: list[str] = []

    def register(self, name: str, fn: Callable[[], None], interval: float) -> None:
        if name not in GOROUTINE_TASKS:
            raise ValueError(f"未知后台任务 {name}")
        self._tasks[name] = {"fn": fn, "interval": interval, "next": self.clock.now() + timedelta(seconds=interval)}

    def cancel(self, name: str) -> None:
        self._tasks.pop(name, None)

    def pending(self) -> list[str]:
        now = self.clock.now()
        return sorted(n for n, t in self._tasks.items() if t["next"] <= now)

    def tick(self) -> list[str]:
        now = self.clock.now()
        due = self.pending()
        for name in due:
            t = self._tasks[name]
            t["fn"]()
            t["next"] = now + timedelta(seconds=t["interval"])
            self.runs.append(name)
        return due

    def advance(self, seconds: float) -> list[str]:
        self.clock.advance(seconds)
        return self.tick()


# ---- Client：复用三段协议壳，聚合实例缓存与调度 ----

class Client:
    def __init__(self, clock: FakeClock | None = None, fs: FakeFS | None = None) -> None:
        self.clock = clock or FakeClock()
        self.fs = fs or FakeFS(self.clock)
        self.global_models = GlobalModelsCache()
        self.model_catalog = ModelCatalogCache()
        self.modelsdev = ModelsDevCache()
        self.memo = ClientMemo()
        self.device_token = DeviceTokenCache()
        self.scheduler = TaskScheduler(self.clock)

    def reset_all(self) -> None:
        """对应 5 处全局 mu 的实例 reset，避免测试间串扰。"""
        for cache in (self.global_models, self.model_catalog, self.modelsdev,
                      self.memo, self.device_token):
            cache.reset()
        self.scheduler.runs.clear()

    def refresh_token(self, a: auth.Auth, transport: Any,
                      now_fn: Callable[[], float] | None = None):
        """复用阶段 2 三段协议壳；不重复实现。"""
        return upstream_refresh.refresh_token(a, transport, now_fn=now_fn)
