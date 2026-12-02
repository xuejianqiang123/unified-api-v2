"""请求流水只读查询与聚合（契约表四 §4.1/§4.2，v1.4）：GET /api/panel/requests 数据层。

纪律（v1.4 钉死）：
- **只读 `data/activity.jsonl`，绝不读 `data/admin_audit.log`**——请求流水（数据面）与
  面板审计（管理面）维度/行 schema/隐私面三重不同，合并 = 联合类型污染 items 行契约；
  审计读端点 M3 另签（test_requests_reader 有机械断言钉这条）。
- 读方容忍旧/坏行：坏行跳过并计数 WARN，不炸整读（§4.1 读侧纪律）。
- 行对象**原样透传**：items 元素 = 文件行解析产物，不重命名、不补键（如不补 model_name）、
  不做 account 翻译（历史裸指纹的展示翻译属前端适配面，文件与读端点均不改写）。
- 纯读视图：无写路径、无锁、无副作用；本模块不暴露 HTTP（无登录/短信/支付类
  敏感端点，rate_limit 不适用；子串匹配为 Python `in`，无 SQL/命令拼接面）。

两处形状口径（实现注记 F7；架构师裁决已落契约活规格，v1.4 定案）：
- `summary.window.count` = min(**有效行数**（记录数）, 500)，坏行不计入
  （契约 :356 已正名「有效行数」，与 items/total 同一总体）；
- `account`/`model`/`q` 三个子串参数**大小写不敏感**（比较前双方 lower，契约 :348）；
  精确匹配参数（provider/alias/status/stream/superseded/failclass）保持字节精确。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

__all__ = ["WINDOW_CAPACITY", "Filters", "query", "read_rows"]

_log = logging.getLogger(__name__)

WINDOW_CAPACITY = 500  # 沿 Go activityCap（activity.go:31 取证）

# §4.1 九核心键：类型不符/缺失即坏行（account 可选、superseded/failclass 可选）。
_CORE_STR = ("at", "provider", "model", "alias")
_CORE_INT = ("status", "ms", "tokens")


def _parse_at(s: Any) -> datetime | None:
    """ISO8601（含 Z / +08:00 / 6-7 位小数秒）→ aware datetime；naive/非法返回 None。

    §4.1：消费方按 ISO8601 解析、不做字符串等长比较；naive 视为坏行（现档恒带时区）。
    """
    if not isinstance(s, str) or not s.strip():
        return None
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def _parse_row(line: str) -> dict[str, Any] | None:
    """一行 JSON → 行对象；坏行（非对象/缺核心键/类型不符/at 不可解析）返回 None。"""
    try:
        obj = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    for k in _CORE_STR:
        if not isinstance(obj.get(k), str):
            return None
    for k in _CORE_INT:
        v = obj.get(k)
        if not isinstance(v, int) or isinstance(v, bool):
            return None
    if not isinstance(obj.get("stream"), bool):
        return None
    if _parse_at(obj["at"]) is None:
        return None
    if "account" in obj and not isinstance(obj["account"], str):
        return None
    if "superseded" in obj and not isinstance(obj["superseded"], bool):
        return None
    if "failclass" in obj and not isinstance(obj["failclass"], str):
        return None
    # G7 新增可选键（行契约 v1.2）：chars（响应体量 int，恒写）/ key（密钥标识 str，
    # 空省略）。旧行（668 行 + v1.1 行）无此二键照读；键在则类型必须对（坏行口径同上）。
    if "chars" in obj and (not isinstance(obj["chars"], int) or isinstance(obj["chars"], bool)):
        return None
    if "key" in obj and not isinstance(obj["key"], str):
        return None
    return obj


@dataclass
class Filters:
    """§4.2 查询参数的已校验形态（校验在 API 层，本层只消费）。"""

    provider: str | None = None
    alias: str | None = None
    account: str | None = None
    model: str | None = None
    status: int | None = None
    stream: bool | None = None
    superseded: bool | None = None
    failclass: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    q: str | None = None


@dataclass
class _Row:
    no: int          # 行号（1 起）：sort 同刻稳定序
    obj: dict[str, Any]
    at: datetime = field(init=False)

    def __post_init__(self) -> None:
        self.at = _parse_at(self.obj["at"])  # 读入时已校验可解析


def read_rows(path: Path) -> tuple[list[_Row], int]:
    """读 activity.jsonl → (有效行[], 坏行数)。文件缺失/不可读 = ([], 0)，不抛。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return [], 0
    rows: list[_Row] = []
    bad = 0
    for i, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        obj = _parse_row(line)
        if obj is None:
            bad += 1
            continue
        rows.append(_Row(no=i, obj=obj))
    if bad:
        _log.warning("activity.jsonl 读取跳过 %d 条坏行（%s）", bad, path)
    return rows, bad


def _matches(r: _Row, f: Filters) -> bool:
    """行匹配。子串三参数（account/model/q）比较前双方 lower（契约 :348，
    大小写不敏感——模型名大小写跨 provider 不齐，搜索框是自由文本维度）；
    精确匹配参数（provider/alias/status/stream/superseded/failclass）字节精确。"""
    o = r.obj
    if f.provider is not None and o["provider"] != f.provider:
        return False
    if f.alias is not None and o["alias"] != f.alias:
        return False
    if f.account is not None and f.account.lower() not in o.get("account", "").lower():
        return False
    if f.model is not None and f.model.lower() not in o["model"].lower():
        return False
    if f.status is not None and o["status"] != f.status:
        return False
    if f.stream is not None and o["stream"] is not f.stream:
        return False
    if f.superseded is not None:
        sup = o.get("superseded") is True
        if sup is not f.superseded:
            return False
    if f.failclass is not None and o.get("failclass", "unclassified") != f.failclass:
        return False
    if f.since is not None and r.at < f.since:
        return False
    if f.until is not None and r.at > f.until:
        return False
    if f.q is not None:
        ql = f.q.lower()
        if not (ql in o.get("account", "").lower()
                or ql in o["model"].lower() or ql in o["alias"].lower()):
            return False
    return True


def _summary_models(rows: list[_Row]) -> list[dict[str, Any]]:
    """模型维聚合（v1.4 :355-358 公式钉死）：分组键 provider+model，服务端算好。"""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        o = r.obj
        g = groups.setdefault((o["provider"], o["model"]), {
            "model": o["model"], "provider": o["provider"], "alias": o["alias"],
            "requests": 0, "ok": 0, "ms_sum": 0, "tokens": 0, "chars": 0,
            "last_at": o["at"], "last_dt": r.at, "last_no": r.no,
        })
        g["requests"] += 1
        if 200 <= o["status"] < 400:
            g["ok"] += 1
        g["ms_sum"] += o["ms"]
        g["tokens"] += max(o["tokens"], 0)  # -1 = 未知不计
        # G7 chars 维度聚合（sum；旧行无键计 0，缺失≠负值）。
        g["chars"] += max(int(o.get("chars") or 0), 0)
        # last_at = 组内最大 at 原样透传；同刻取行号大者（最新写入）
        if (r.at, r.no) >= (g["last_dt"], g["last_no"]):
            g["last_at"], g["last_dt"], g["last_no"] = o["at"], r.at, r.no
            g["alias"] = o["alias"] or ""
    out = []
    for g in groups.values():
        out.append({
            "model": g["model"], "provider": g["provider"], "alias": g["alias"],
            "requests": g["requests"], "ok": g["ok"], "fail": g["requests"] - g["ok"],
            # round(sum/requests) 按 Go half-away-from-zero 落 int(x+0.5)，
            # 防 Python 银行家舍入在 .5 处跑偏（契约 :357 公式口径）
            "avg_ms": int(g["ms_sum"] / g["requests"] + 0.5),
            "tokens": g["tokens"], "chars": g["chars"], "last_at": g["last_at"],
        })
    out.sort(key=lambda m: (-m["requests"], m["provider"] + "|" + m["model"]))
    return out


def query(path: Path, f: Filters, *, page: int, limit: int,
          sort: str = "desc") -> dict[str, Any]:
    """全查询：过滤 → 排序 → 分页 items + summary（window 无视过滤，models 在过滤后全集）。

    降级（:362）：文件缺失/不可读 → 空载荷不 5xx。返回 data 载荷（不含信封）。
    """
    rows, _bad = read_rows(path)
    filtered = [r for r in rows if _matches(r, f)]
    # 按 at 排序；同刻按行号稳定（Python sorted 稳定，reverse 不翻同刻序）
    filtered.sort(key=lambda r: r.at, reverse=(sort == "desc"))
    total = len(filtered)
    offset = (page - 1) * limit
    items = [r.obj for r in filtered[offset:offset + limit]]
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "hasMore": offset + len(items) < total,
        "summary": {
            "window": {"count": min(len(rows), WINDOW_CAPACITY),
                       "capacity": WINDOW_CAPACITY},
            "models": _summary_models(filtered),
        },
    }
