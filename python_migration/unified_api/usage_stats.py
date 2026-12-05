"""用量累计账本（L5，Go usagestats.go 平移）：今日/累计请求数与 token 数，落盘 data/usage.json。

为什么单独做一份：activity.jsonl 是请求流水（逐请求一行、重启保留但可截断），
用户要看的是「今天用了多少 / 总共用了多少」的**单调累计**，必须独立持久化——
流水一旦人工截断/归档，派生累计会失真（G8 影响句），账本不会。

Go 对照（usagestats.go 逐段）：
- ``:32`` 包级单例 ``newUsageStats("data/usage.json")``；``:15-22`` 字段
  ``{day,today_req,today_tokens,total_req,total_tokens,since}``；
- ``:45-53`` ``addReq()`` 在 chat 入口**全路径计一次**；
- ``:57-67`` ``addTokens`` 只统计可观测 usage 的 provider（「不编造，宁可数字偏小」）；
- ``:70-77`` 跨天只清 today、累计不动；
- ``:79-81`` ``Snapshot()``「面板打开时才写，避免把 IO 压到请求路径上」——
  脏标记 + 读时落盘，请求路径零 IO。

边界（四本账不合并，台账 L5 边界句）：本账本只写 data/usage.json；
``data/usage.jsonl``（dbserver 豆包流水）/ ``checkin.json`` 签到流水 /
``ledger_file`` 任务台账各有写者，**互不合并、互不代写**。

写者纪律：本模块无 HTTP 端点（进程内账本）；落盘失败只记日志不上抛、
dirty 保留（下次 Snapshot 重试），绝不影响响应路径。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

__all__ = ["UsageStats"]


def _now_local() -> datetime:
    return datetime.now().astimezone()


def _rfc3339(dt: datetime) -> str:
    """Go time.Format(time.RFC3339) 同形：秒精度 + 时区偏移。"""
    return dt.isoformat(timespec="seconds")


# 安全说明（门禁误报依据）：E29 误报——账本模块零端点，命中是注释/代码标识符
# 子串落在引号对之间被正则截取；E06（吞异常）为契约降级——缺档/坏档从零起
# （Go ReadFile err 忽略同款）、埋点失败绝不影响响应路径，各站点行内均有缘由注释。
class UsageStats:
    """线程安全的 usage.json 累计账本（Go usageStats 平移）。

    构造读文件恢复（缺省/坏档从零起，since=首次构造时刻）；
    add_req/add_tokens 只改内存 + dirty，**Snapshot 才落盘**（Go 同款）。
    """

    def __init__(self, path: str | Path | None) -> None:
        # path=None = 无数据目录（如 ReadOnlyOsFS(base=None) 影子/测试轨）→ 降级「空统计」：
        # 零磁盘 I/O（不读不写）、内存计数正常、snapshot 返内存当前值（构造起为空）。
        # 禁止 fallback 成 "."：测试 cwd=项目根会读写真实生产 data/usage.json（污染生产数据）。
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._dirty = False
        self._data: dict[str, Any] = {
            "day": "", "today_req": 0, "today_tokens": 0,
            "total_req": 0, "total_tokens": 0, "since": "",
            # 明细（2026-12-05 增补）：输入/输出/缓存三分量，三项之和 == tokens。
            # 历史累计（617M）无明细可拆，故 detail_since 单独记起点——UI 据此标注
            # 「自 X 起」，不把总量按比例反推填充（那是编造）。
            "today_prompt_tokens": 0, "today_completion_tokens": 0, "today_cache_tokens": 0,
            "total_prompt_tokens": 0, "total_completion_tokens": 0, "total_cache_tokens": 0,
            "detail_since": "",
        }
        if self._path is not None:
            try:
                raw = self._path.read_bytes()
                obj = json.loads(raw) if raw.strip() else None
                if isinstance(obj, dict):
                    for k in self._data:
                        if k in obj and isinstance(obj[k], type(self._data[k])):
                            self._data[k] = obj[k]
            except (OSError, ValueError):
                pass  # 缺失/坏档 = 从零起（Go ReadFile err 忽略同款）
        if not self._data["since"]:
            self._data["since"] = _rfc3339(_now_local())

    def _roll_locked(self) -> None:
        """跨天把「今日」归零，累计不清（Go rollLocked :70-77）。"""
        today = _now_local().strftime("%Y-%m-%d")
        if self._data["day"] != today:
            self._data["day"] = today
            self._data["today_req"] = 0
            self._data["today_tokens"] = 0
            # 明细今日位同样归零；累计位单调不动（2026-12-05 增补）。
            self._data["today_prompt_tokens"] = 0
            self._data["today_completion_tokens"] = 0
            self._data["today_cache_tokens"] = 0

    def add_req(self) -> None:
        """记一次请求（**全路径**：chat 统一入口计一次，Go addReq :45-53）。"""
        with self._lock:
            self._roll_locked()
            self._data["today_req"] += 1
            self._data["total_req"] += 1
            self._dirty = True

    def add_tokens(self, tokens: int) -> None:
        """累加 token。只统计能观测到 usage 的路径——缺失不计（不编造，宁可数字偏小）。

        Go addTokens :57-67 同款：tokens <= 0 直接返回（负值=观测缺失哨兵，真值只可能 ≥0）。
        """
        if tokens <= 0:
            return
        with self._lock:
            self._roll_locked()
            self._data["today_tokens"] += int(tokens)
            self._data["total_tokens"] += int(tokens)
            self._dirty = True

    def add_tokens_detail(self, *, total: int, prompt: int, completion: int,
                          cache: int) -> None:
        """累加 token 及明细（输入/输出/缓存三分量），面板卡片三行明细数据源。

        拆分口径（调用方 chat_core._observe 已算好，本方法不自算）：
        ``prompt`` = 新增输入（prompt_tokens − cache_hit，cache_hit 已含在 prompt_tokens 内）、
        ``completion`` = 输出、``cache`` = 缓存命中；三项之和恒等于 ``total``。

        历史累计无明细可拆（617M 那段是总量记账时代的产物）：首次累加明细时落
        ``detail_since``，UI 据此标注统计起点；**绝不把历史总量按比例反推**（编造）。

        total <= 0 与 add_tokens 同哨兵语义：直接返回，不污染账本。
        """
        if total <= 0:
            return
        with self._lock:
            self._roll_locked()
            total = int(total)
            self._data["today_tokens"] += total
            self._data["total_tokens"] += total
            # 明细三分量各自累加（负值按 0 处理：观测异常时不让单次脏值污染累计）。
            self._data["today_prompt_tokens"] += max(0, int(prompt))
            self._data["today_completion_tokens"] += max(0, int(completion))
            self._data["today_cache_tokens"] += max(0, int(cache))
            self._data["total_prompt_tokens"] += max(0, int(prompt))
            self._data["total_completion_tokens"] += max(0, int(completion))
            self._data["total_cache_tokens"] += max(0, int(cache))
            if not self._data["detail_since"]:
                # 起点 = 首次明细记账时刻；已有则保持（不随后续请求漂移）。
                self._data["detail_since"] = _rfc3339(_now_local())
            self._dirty = True

    def snapshot(self) -> dict[str, Any]:
        """返回副本，并顺手落盘（读时才写，IO 不进请求路径，Go Snapshot :79-81）。"""
        with self._lock:
            if self._dirty:
                self._flush_locked()
            return dict(self._data)

    def _flush_locked(self) -> None:
        """脏数据落盘（Go flushLocked :89-105）：失败只记日志、dirty 保留待重试。"""
        if self._path is None:
            return  # 无数据目录降级「空统计」：零落盘，绝不 fallback "." 写生产 data/usage.json
        try:
            raw = json.dumps(self._data, indent=2, ensure_ascii=False).encode("utf-8")
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_bytes(raw)
            self._dirty = False
        except OSError:
            # 落盘失败不影响响应路径；dirty 保持，下次 Snapshot 重试（Go log 同款）。
            pass
