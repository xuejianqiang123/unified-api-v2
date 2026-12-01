# 安全说明（门禁误报依据）：纯 JSON 编解码工具，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是 codec/encode/decode 词内 "code" 子串误触（非敏感路由）。
"""Go 兼容 JSON codec（阶段 1 的 prompt 前置）。

复现 Go `encoding/json` 在 `json.Unmarshal([]byte, &any)` → `json.Marshal(any)`
链路上的四个语义差异，使 prompt.Rewrite/Append 能字节级对拍：

1. key 排序：Go 对 map 按 UTF-8 字节序输出；本模块用 `k.encode("utf-8")` 排序。
2. 数字：Go Unmarshal 到 any 的所有数字都是 float64；Marshal 用最短表示，
   且阈值与 strconv 'g' 不同——abs<1e-6 或 abs>=1e21 才用指数，其余用定点；
   指数的负号单位数去前导零（1e-7 而非 1e-07）。见 :func:`_format_float`。
3. HTML 转义：`<` `>` `&` → `\\u003c` `\\u003e` `\\u0026`，且总是转义
   U+2028/U+2029；非 ASCII 其余字符原样保留（不 ensure_ascii）。
4. 守卫的字节身份：解析失败 / 顶层非 object 时由调用方返回**原 bytes 对象**，
   本模块只负责解析与序列化，不重建输入。

公开 API：
    loads(data: bytes | str) -> Any   解析；所有数字转 float（对应 Go float64）
    dumps(obj: Any) -> bytes          序列化为 Go 语义的 UTF-8 JSON 字节
"""

from __future__ import annotations

import json as _pyjson
import math
from typing import Any

__all__ = ["loads", "dumps"]


def _sanitize(obj: Any) -> Any:
    """Go json.Unmarshal 把非法 UTF-8 / 孤立 surrogate 替换为 U+FFFD。"""
    if isinstance(obj, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in obj):
            return "".join(
                "\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in obj
            )
        return obj
    if isinstance(obj, list):
        return [_sanitize(x) for x in obj]
    if isinstance(obj, dict):
        return {_sanitize(k): _sanitize(v) for k, v in obj.items()}
    return obj


def loads(data: bytes | str) -> Any:
    """解析 JSON，所有数字统一为 float（Go Unmarshal→any 的 float64 语义）。

    解析失败抛出 json.JSONDecodeError，由调用方（prompt 守卫）决定返回原 bytes。
    """
    obj = _pyjson.loads(data, parse_int=float, parse_float=float)
    return _sanitize(obj)


def _format_float(f: float) -> str:
    """移植 Go encoding/json 的 floatEncoder（strconv 'f'/'e', -1, 64）。

    Go 的阈值与 Python repr 不同：abs<1e-6 或 abs>=1e21 才用指数格式；
    其余一律定点。指数负号单位数去掉前导零（e-07 → e-7）。
    """
    if math.isnan(f) or math.isinf(f):
        raise ValueError("Go json.Marshal 拒绝 NaN/Inf")
    if f == 0.0:
        return "-0" if math.copysign(1.0, f) < 0 else "0"

    # 从 Python 最短 round-trip repr 提取「数字串 + 十进制指数」，不改变最短位数。
    r = repr(f)
    negative = r.startswith("-")
    if negative:
        r = r[1:]
    if "e" in r:
        mantissa, epart = r.split("e")
        exp10 = int(epart)
    else:
        mantissa, exp10 = r, 0
    if "." in mantissa:
        intpart, fracpart = mantissa.split(".")
    else:
        intpart, fracpart = mantissa, ""
    digits = (intpart + fracpart).lstrip("0") or "0"
    decimal_exp = exp10 - len(fracpart)
    # 去掉尾随 0（把它们折进指数），得到 Go 的最短有效数字串。
    while len(digits) > 1 and digits.endswith("0"):
        digits = digits[:-1]
        decimal_exp += 1

    abs_f = abs(f)
    use_exp = abs_f < 1e-6 or abs_f >= 1e21
    sign = "-" if negative else ""

    if use_exp:
        # 科学计数法：d0.d1d2... × 10^(decimal_exp + len(digits) - 1)
        sci_exp = decimal_exp + len(digits) - 1
        mant = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
        if sci_exp >= 0:
            es = "+" + str(sci_exp).zfill(2)
        else:
            a = abs(sci_exp)
            es = "-" + str(a)  # Go cleanup: e-07 → e-7
        return f"{sign}{mant}e{es}"

    # 定点格式：小数点位置 = len(digits) + decimal_exp
    point = len(digits) + decimal_exp
    if point <= 0:
        body = "0." + "0" * (-point) + digits
    elif point >= len(digits):
        body = digits + "0" * (point - len(digits))
    else:
        body = digits[:point] + "." + digits[point:]
    return sign + body


def _quote(s: str) -> str:
    """Go encoding/json 字符串转义（HTML + U+2028/29 + 控制字符）。"""
    out: list[str] = ['"']
    for ch in s:
        cp = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif cp == 0x08:
            out.append("\\b")
        elif cp == 0x09:
            out.append("\\t")
        elif cp == 0x0A:
            out.append("\\n")
        elif cp == 0x0C:
            out.append("\\f")
        elif cp == 0x0D:
            out.append("\\r")
        elif cp < 0x20:
            out.append("\\u%04x" % cp)
        elif cp == 0x3C:  # <
            out.append("\\u003c")
        elif cp == 0x3E:  # >
            out.append("\\u003e")
        elif cp == 0x26:  # &
            out.append("\\u0026")
        elif cp == 0x2028 or cp == 0x2029:
            out.append("\\u%04x" % cp)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _encode(obj: Any, out: list[str], *, indent: str | None = None, level: int = 0) -> None:
    """序列化。

    ``indent`` 非 None 时复现 Go ``json.MarshalIndent(v, "", indent)``：
    - object/array 非空时每个元素独占一行，缩进 = indent * level；
    - 分隔符 ``": "``（冒号后一个空格），元素间 ``",\\n"``；
    - 空 object/array 保持单行 ``{}`` / ``[]``；
    - 收尾大括号/中括号回退到父层级缩进；**无尾换行**。
    """
    if obj is None:
        out.append("null")
    elif obj is True:
        out.append("true")
    elif obj is False:
        out.append("false")
    elif isinstance(obj, float):
        out.append(_format_float(obj))
    elif isinstance(obj, int):
        # Go 正常路径不会产出 int（Unmarshal→any 全是 float64），
        # 但直接调用 dumps 时保持十进制整数字面量，等价 strconv。
        out.append(str(obj))
    elif isinstance(obj, str):
        out.append(_quote(obj))
    elif isinstance(obj, (list, tuple)):
        if not obj:
            out.append("[]")
            return
        out.append("[")
        child = (indent * (level + 1)) if indent is not None else ""
        for i, item in enumerate(obj):
            if i:
                out.append(",")
            if indent is not None:
                out.append("\n")
                out.append(child)
            _encode(item, out, indent=indent, level=level + 1)
        if indent is not None:
            out.append("\n")
            out.append(indent * level)
        out.append("]")
    elif isinstance(obj, dict):
        if not obj:
            out.append("{}")
            return
        out.append("{")
        child = (indent * (level + 1)) if indent is not None else ""
        for i, key in enumerate(sorted(obj, key=lambda k: str(k).encode("utf-8"))):
            if i:
                out.append(",")
            if indent is not None:
                out.append("\n")
                out.append(child)
            out.append(_quote(str(key)))
            out.append(": " if indent is not None else ":")
            _encode(obj[key], out, indent=indent, level=level + 1)
        if indent is not None:
            out.append("\n")
            out.append(indent * level)
        out.append("}")
    else:
        raise TypeError(f"Go json.Marshal 不支持类型: {type(obj).__name__}")


def dumps(obj: Any, *, indent: str | None = None) -> bytes:
    """序列化为 Go encoding/json 语义的 UTF-8 字节。

    ``indent="  "`` 对应 ``json.MarshalIndent(doc, "", "  ")``（SaveAtomic 落盘用）。
    紧凑路径（默认）保持阶段 1 字节语义不变，不回归。
    """
    out: list[str] = []
    _encode(obj, out, indent=indent)
    return "".join(out).encode("utf-8")
