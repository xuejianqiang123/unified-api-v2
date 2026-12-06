"""签到流水双写者（与 Go 写者逐字段同构）。

两个落盘面、四个写者之一部分（缺口台账 L5 边界：四文件四写者不可合并）：

1. ``data/checkin.json`` —— 全量签到批次快照（Go ``internal/server/checkin_history.go``）：
   ``{"version": 1, "records": [...]}``，记录键序固定
   started_at/finished_at/total/ok/already/fail/skipped/results；
   裁剪 = 7 天（按 finished_at）+ 200 条头裁双条件；同目录 tmp→0600→rename 原子写；
   损坏文件改名 ``.corrupt-<ts>`` 留证、绝不静默覆盖；results 恒 []（前端 .map 不炸）。
   消费方：``panel/checkin_api.checkin_history_payload``（records 原样回放）。

2. ``data/usage_checkin.jsonl`` —— 豆包逐号流水（Go ``internal/dbserver/checkin.go``）：
   ``checkinResult`` 行 ``{"name","status","message","reward"?,"days"?,"ts"}``（omitempty
   语义：reward 空串、days 0 不落键），JSONL 追加。
   消费方：``panel/index.html`` doubao_log.records（{name,status,ts} 渲染）。

保真约束：
- Go 写的 7 位小数时间戳（RFC3339Nano）**原样保留**，Python 载入-回写不重排版；
  仅 Python 自己新写的时间戳走 :func:`format_rfc3339`（Go RFC3339Nano 尾零裁剪语义）。
- 记录键序、文件缩进（两空格）+ 尾换行与 Go ``json.MarshalIndent`` 对齐，
  面板与对拍脚本按原始字符串消费，不兼容键序漂移。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = [
    "MAX_KEEP",
    "MAX_AGE",
    "CheckinHistoryStore",
    "append_checkin_log",
    "doubao_log_records",
    "format_rfc3339",
]

# Go: checkinHistoryMaxAge = 7 * 24h；checkinHistoryMaxKeep = 200；version = 1。
MAX_AGE: timedelta = timedelta(days=7)
MAX_KEEP: int = 200
_HISTORY_VERSION: int = 1

# 记录字段序（Go CheckinRecord struct 序，json tag 序一致）。
_RECORD_KEYS = ["started_at", "finished_at", "total", "ok", "already", "fail", "skipped", "results"]
# JSONL 行字段序（Go checkinResult struct 序）；reward/days 为 omitempty。
_LOG_KEYS = ["name", "status", "message", "reward", "days", "ts"]
_LOG_OPTIONAL = ("reward", "days")

# usage_checkin.jsonl 追加锁：跨 CheckinHistoryStore 实例共享（脚本与调度器可能各自持店）。
_LOG_LOCK = threading.Lock()


def _get(item: Any, key: str) -> Any:
    """dict / 对象两种形态统取值（report 既可能来自 dict 也可能来自 dataclass）。"""
    if isinstance(item, dict):
        return item.get(key)
    return getattr(item, key, None)


def format_rfc3339(dt: datetime) -> str:
    """Go ``time.Format(time.RFC3339Nano)`` 语义：微秒尾零裁剪，无小数不带点。

    - 2026-12-05T09:00:00.714676+08:00 → 原样
    - 2026-12-05T09:00:00.500000+08:00 → 2026-12-05T09:00:00.5+08:00
    - 2026-12-05T09:00:00+08:00      → 原样（无小数）
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # Go time.Time 必带时区；naive 兜底按 UTC
    base = dt.strftime("%Y-%m-%dT%H:%M:%S")
    micro = dt.microsecond
    frac = "." + f"{micro:06d}".rstrip("0") if micro else ""
    off = dt.utcoffset() or timedelta(0)
    total = int(off.total_seconds())
    if total == 0:
        zone = "Z" if dt.tzinfo is timezone.utc else "+00:00"
    else:
        sign = "+" if total > 0 else "-"
        total = abs(total)
        zone = f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"
    return f"{base}{frac}{zone}"


def _ts_value(v: Any) -> Any:
    """时间戳字段：datetime → format_rfc3339；str 原样（保 Go 7 位小数）；其余原样。"""
    if isinstance(v, datetime):
        return format_rfc3339(v)
    return v


def _normalize_results(results: Any) -> List[Dict[str, Any]]:
    """Go nil → []（前端 .map 不炸）；逐项转 dict 并保留原始键序。"""
    if not results:
        return []
    out: List[Dict[str, Any]] = []
    for r in results:
        if isinstance(r, dict):
            out.append(dict(r))
        else:
            out.append({k: v for k, v in vars(r).items() if v is not None})
    return out


class CheckinHistoryStore:
    """data/checkin.json 的进程内副本 + 原子落盘（Go CheckinHistoryStore 同构）。

    线程安全：append/snapshot/load 全部经内部锁串行；落盘在锁外做（先取快照再写），
    避免慢盘阻塞读取方——与 Go 实现同一取舍。
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._recs: List[Dict[str, Any]] = []
        self._mu = threading.Lock()  # 串行「状态变更+落盘」，保证文件终态==最新快照

    # -- 载入 --

    def load(self) -> None:
        """启动载入。文件缺失 = 无历史（不报错）；解析失败改名 ``.corrupt-<ts>`` 留证后
        从空开始——绝不静默覆盖（Go Load 同构）。"""
        if not self._path:
            return
        p = Path(self._path)
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            return
        except OSError as exc:
            print(f"[checkin-history] 读取 {self._path} 失败：{exc}（从空历史开始）")
            return
        try:
            doc = json.loads(raw.decode("utf-8"))
            recs = doc.get("records") or []
            if not isinstance(recs, list):
                raise ValueError("records 非数组")
        except (ValueError, UnicodeDecodeError) as exc:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = Path(f"{self._path}.corrupt-{ts}")
            try:
                p.rename(bak)
                print(f"[checkin-history] 解析 {self._path} 失败：{exc}（已改名留证为 {bak}，从空历史开始）")
            except OSError as rerr:
                print(f"[checkin-history] 解析 {self._path} 失败：{exc}（改名留证也失败：{rerr}）")
            return
        # 保真：原始记录（含 Go 7 位小数时间戳字符串）原样保留，不重排版。
        with self._mu:
            self._recs = [dict(r) for r in recs]

    # -- 追加 --

    def append(self, report: Any, started: datetime, finished: datetime) -> None:
        """追加一次签到批次并落盘（Go Append 同构：锁内 append+prune+快照，锁外写盘）。"""
        rec = {
            "started_at": _ts_value(started),
            "finished_at": _ts_value(finished),
            "total": _get(report, "total") or 0,
            "ok": _get(report, "ok") or 0,
            "already": _get(report, "already") or 0,
            "fail": _get(report, "fail") or 0,
            "skipped": _get(report, "skipped") or 0,
            "results": _normalize_results(_get(report, "results")),
        }
        rec = {k: rec[k] for k in _RECORD_KEYS}  # 键序锚定 Go struct 序
        with self._mu:
            self._recs.append(rec)
            self._recs = _prune(self._recs, finished)  # 传 datetime（算 7 天窗），非格式化文本
            snapshot = [dict(r) for r in self._recs]
            # 落盘也在锁内：并发 append 时文件终态恒等于最新快照（Go 落盘单 goroutine 同效）。
            if self._path:
                try:
                    self._write_all(snapshot)
                except OSError as exc:
                    print(f"[checkin-history] 落盘 {self._path} 失败：{exc}（历史仅存内存，重启即失）")

    def snapshot(self) -> List[Dict[str, Any]]:
        """历史副本（调用方随意改，不影响内部状态）；无记录返回 []（非 None）。"""
        with self._mu:
            return [dict(r) for r in self._recs]

    # -- 落盘 --

    def _write_all(self, recs: List[Dict[str, Any]]) -> None:
        """原子写整份历史：同目录 tmp → chmod 0600 → rename（Go writeAll 同构）。

        0600 是硬要求：文件含全部账号昵称与 UID（与 state.json/auths 同级敏感）。
        """
        p = Path(self._path)
        p.parent.mkdir(parents=True, exist_ok=True)
        doc = {"version": _HISTORY_VERSION, "records": recs}
        body = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        tmp = Path(f"{self._path}.tmp")
        with open(str(tmp), "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        if os.name != "nt":
            try:
                os.chmod(str(tmp), 0o600)  # 显式再 chmod（WriteFile 权限受 umask 影响）
            except OSError:
                pass
        # Windows 下 chmod(0600) 映射为「只读」位，会卡死 replace；POSIX 才有 0600 语义。
        os.replace(str(tmp), str(p))


def _prune(recs: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """Go pruneCheckinRecords 双条件：7 天（按 finished_at）+ MAX_KEEP 条头裁。

    now 为本批 finished（datetime）。既有记录的 finished_at 是原始字符串（保 Go 7 位
    小数），统一按 ISO 文本比较：RFC3339 同时区偏移下字符串序 == 时间序。
    """
    cut = format_rfc3339(now - MAX_AGE)
    kept = [r for r in recs if str(r.get("finished_at", "")) > cut]
    if len(kept) > MAX_KEEP:
        kept = kept[len(kept) - MAX_KEEP:]
    return kept


# ---------------------------------------------------------------------------
# 豆包逐号流水（dbserver checkinResult JSONL）
# ---------------------------------------------------------------------------

def append_checkin_log(path: str, row: Dict[str, Any]) -> None:
    """JSONL 追加一行（Go appendCheckinLog 同构）。

    行键序 name/status/message/reward?/days?/ts；omitempty：reward 空串、days 0 不落键。
    """
    out: Dict[str, Any] = {}
    for k in _LOG_KEYS:
        v = row.get(k)
        if k in _LOG_OPTIONAL and (v is None or v == "" or v == 0):
            continue  # Go omitempty：reward 空串、days 0 不落键
        if k == "ts":
            out[k] = int(v) if v is not None else 0
        elif v is not None:
            out[k] = v
    line = json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _LOG_LOCK:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(str(p), "a", encoding="utf-8", newline="\n") as f:
            f.write(line)


def doubao_log_records(path: str, limit: int = 50) -> List[Dict[str, Any]]:
    """读 usage_checkin.jsonl，跳坏行，倒序（新→旧）返回最近 limit 条。

    消费方：panel/checkin_api 的 doubao_log.records（D2 缺口补全）。
    """
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue  # 跳坏行
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    if limit > 0:
        rows = rows[-limit:]
    return rows[::-1]
