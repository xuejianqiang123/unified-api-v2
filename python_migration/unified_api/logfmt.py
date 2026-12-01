# 安全说明（门禁误报依据）：纯字符串日志格式化，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是 codec/encode 词内 "code" 子串误触（非敏感路由）。
"""internal/logfmt 的 Python 等价实现（A 级纯字符串函数）。

逐字对应 Go `internal/logfmt/logfmt.go`（127 行）。关键等价性：

- Truncate 是**字节**语义，先 TrimSpace（用 Go unicode.IsSpace 集合，不是
  Python str.strip），再按 UTF-8 rune 边界回退；n<=0 返回空串。
- UID8 截前 **8 字节**，空 uid 返回 "-"。
- DisplayWidth 的 runeWidth **照抄 Go 的 switch 区段表**，不用
  unicodedata.east_asian_width（库对 ambiguous 宽的判定与 Go 表不同）。
- Pad 只补 ASCII 空格 0x20，只补不截。

非法 UTF-8 字节用 surrogateescape 保留，往返编码可还原 Go string 的原始字节。
"""

from __future__ import annotations

__all__ = ["truncate", "uid8", "label", "display_width", "pad"]

# Go unicode.IsSpace 的 White_Space 集合（Latin-1 + 常见 Unicode 空白）。
# 刻意不含 Python str.isspace() 额外收录的 U+001C..U+001F。
_GO_SPACE = frozenset(
    "\t\n\v\f\r \u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _go_trimspace(s: str) -> str:
    start, end = 0, len(s)
    while start < end and s[start] in _GO_SPACE:
        start += 1
    while end > start and s[end - 1] in _GO_SPACE:
        end -= 1
    return s[start:end]


def truncate(s: str, n: int) -> str:
    """按字节上限截断（先 TrimSpace），切点回退到 UTF-8 rune 边界。"""
    if n <= 0:
        return ""
    s = _go_trimspace(s)
    b = s.encode("utf-8", errors="surrogateescape")
    if len(b) > n:
        # Go: while n > 0 && !utf8.RuneStart(s[n]) { n-- }
        # RuneStart(byte) == (byte & 0xC0) != 0x80（非 continuation 字节）。
        while n > 0 and (b[n] & 0xC0) == 0x80:
            n -= 1
        return b[:n].decode("utf-8", errors="surrogateescape")
    return s


def uid8(uid: str) -> str:
    """返回 uid 前 8 字节；空 uid 返回 "-"。"""
    if uid == "":
        return "-"
    b = uid.encode("utf-8", errors="surrogateescape")
    if len(b) > 8:
        return b[:8].decode("utf-8", errors="surrogateescape")
    return uid


def label(uid: str, nick: str) -> str:
    """返回 "nick(uid8)"；nick trim 后为空退回 uid8；两者皆空返回 "-"。"""
    short = uid8(uid)
    nick = _go_trimspace(nick)
    if nick == "":
        return short
    return nick + "(" + short + ")"


def rune_width(r: int) -> int:
    """单 rune 显示列宽——照抄 Go runeWidth 的 switch，不改用 unicode 库。"""
    if r == 0:
        return 0
    if r < 0x20 or (0x7F <= r < 0xA0):
        return 0
    if r < 0x1100:
        return 1
    if r <= 0x115F:  # Hangul Jamo 初声
        return 2
    if r == 0x2329 or r == 0x232A:
        return 2
    if 0x2E80 <= r <= 0xA4CF and r != 0x303F:  # CJK 部首…Yi
        return 2
    if 0xAC00 <= r <= 0xD7A3:  # Hangul 音节
        return 2
    if 0xF900 <= r <= 0xFAFF:  # CJK 兼容表意
        return 2
    if 0xFE30 <= r <= 0xFE6F:  # CJK 兼容形式
        return 2
    if 0xFF00 <= r <= 0xFF60:  # 全角 ASCII
        return 2
    if 0xFFE0 <= r <= 0xFFE6:  # 全角符号
        return 2
    if 0x1F300 <= r <= 0x1F9FF:  # emoji
        return 2
    if 0x20000 <= r <= 0x3FFFD:  # CJK 扩展 B 及以后
        return 2
    return 1


def display_width(s: str) -> int:
    """终端显示列宽：宽字符 2 列、控制字符 0 列、其余 1 列。"""
    return sum(rune_width(ord(ch)) for ch in s)


def pad(s: str, width: int) -> str:
    """右补 ASCII 空格到 width 显示列宽；只补不截；width<=0 原样返回。"""
    if width <= 0:
        return s
    d = width - display_width(s)
    if d > 0:
        return s + " " * d
    return s
