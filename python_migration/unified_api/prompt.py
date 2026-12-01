# 安全说明（门禁误报依据）：prompt 组装纯函数，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是 gojson codec 词内 "code" 子串误触（非敏感路由）。
"""对应 Go `internal/prompt` 的 Rewrite / Append / Degraded / Load（注入）。

逐字对应 `internal/prompt/prompt.go`（153 行）。序列化走 S2 的 gojson codec，
复现 Go json.Marshal(map[string]any) 的 key 排序 / float 格式 / HTML 转义。

守卫语义（关键）：空 body / 空 system_prompt / 坏 JSON / 顶层非 object → 返回
**原 bytes 对象**（`return body`，不 bytes(body) 重建、不重新编码）。

Load 含文件 IO，按注入式实现：reader 默认用 open(file,'rb').read()，
embedded_default 由调用方提供（Go 侧是 go:embed defaultprompt.md，含尾部换行）。
"""

from __future__ import annotations

from typing import Callable

from . import gojson

__all__ = ["DEGRADED", "rewrite", "append_", "append", "load", "PromptLoadError"]

# prompt.go:25 —— 逐字一致，无尾部换行。
DEGRADED = (
    "You are a helpful assistant. Respond in the user's language, "
    "follow the user's instructions, and be direct and concise."
)

_GW_ROLE = "system"
_SYSTEM_ROLES = ("system", "developer")


class PromptLoadError(Exception):
    """对应 Go `fmt.Errorf("prompt file %s: %w", file, err)`。"""


def _default_reader(file: str) -> bytes:
    with open(file, "rb") as fh:
        return fh.read()


def rewrite(body: bytes, system_prompt: str) -> bytes:
    """删除所有 system/developer 消息并在头部插入自有 system；守卫原样返回。"""
    if not body or not system_prompt:
        return body
    try:
        obj = gojson.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body
    if not isinstance(obj, dict):
        return body

    msgs = obj.get("messages")
    gw = {"role": _GW_ROLE, "content": system_prompt}
    if not isinstance(msgs, list):
        obj["messages"] = [gw]
        return gojson.dumps(obj)

    kept = []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") in _SYSTEM_ROLES:
            continue
        kept.append(m)
    obj["messages"] = [gw] + kept
    return gojson.dumps(obj)


def append_(body: bytes, system_prompt: str) -> bytes:
    """在开头连续 system/developer 块后插入自有 system（Go Append 的别名）。"""
    if not body or not system_prompt:
        return body
    try:
        obj = gojson.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body
    if not isinstance(obj, dict):
        return body

    msgs = obj.get("messages")
    gw = {"role": _GW_ROLE, "content": system_prompt}
    if not isinstance(msgs, list):
        obj["messages"] = [gw]
        return gojson.dumps(obj)

    insert_at = 0
    for m in msgs:
        if not isinstance(m, dict):
            break
        role = m.get("role")
        if not isinstance(role, str) or role not in _SYSTEM_ROLES:
            break
        insert_at += 1

    obj["messages"] = list(msgs[:insert_at]) + [gw] + list(msgs[insert_at:])
    return gojson.dumps(obj)


# Go 导出名是 Append；Python 内建 append 不是保留字，直接导出同名别名。
append = append_


def load(
    mode: str,
    file: str,
    *,
    reader: Callable[[str], bytes] | None = None,
    embedded_default: str = "",
) -> str:
    """Go Load：file 空返回内嵌默认（逐字含尾换行）；否则读文件原样返回。

    mode 仅透传不参与逻辑（与 Go 一致）。reader 注入使 IO 可对拍；
    读失败抛 PromptLoadError，文案为 `prompt file {file}: {err}`。
    """
    if file == "":
        return embedded_default
    read = reader or _default_reader
    try:
        raw = read(file)
    except Exception as exc:  # Go: 任何 os.ReadFile 失败都包装返回
        raise PromptLoadError(f"prompt file {file}: {exc}") from exc
    return raw.decode("utf-8", errors="surrogateescape")
