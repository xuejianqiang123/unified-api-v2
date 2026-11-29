"""对应 Go `internal/taskledger` 的整包并列实现（阶段 2 G3b）。

边界声明：并列实现 + 对拍证明，Go 仍是唯一权威路径；不接生产流量。

逐字对应 `internal/taskledger/ledger.go`（333 行）：

- `PlanRetry` / `ArmedRetries` / `ConsumeRetry` 的 now **显式传入**（Go 本就如此）；
  仅 `Record` 与 `saveLocked` 的 `SavedAt` 读注入 `Clock.now()`；
- 固定 CST tzinfo = `timezone(timedelta(hours=8), "CST")`——不用 `ZoneInfo`，
  避免依赖 tzdata 与历史偏移；
- `RetryState.Next` 为 None 时**省略键**（不是 `"next": null`）；
- 落盘 tmp+rename、0600、MkdirAll，**无 fsync**；`SavedAt` 字节不可 golden，
  对拍只比较忽略该字段后的逻辑内容。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from python_migration.unified_api import gojson

__all__ = [
    "CST", "TriggerSchedule", "TriggerRetry", "TriggerManual",
    "ReasonDisabled", "ReasonMaxReached", "ReasonNextDay",
    "Run", "RetryState", "Decision", "Store", "day", "go_time",
]

CST = timezone(timedelta(hours=8), "CST")

TriggerSchedule = "schedule"
TriggerRetry = "retry"
TriggerManual = "manual"

ReasonDisabled = "disabled"
ReasonMaxReached = "max_reached"
ReasonNextDay = "next_day"

_PERSIST_LOG_EVERY = 100


class Clock(Protocol):
    def now(self) -> datetime: ...


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(CST)


def day(t: datetime) -> str:
    """ledger.go:34 —— CST 自然日 2006-01-02。"""
    return t.astimezone(CST).strftime("%Y-%m-%d")


def go_time(t: datetime) -> str:
    """Go time.Time 的 RFC3339Nano 序列化：整秒无小数，非零微秒去尾零。"""
    off = t.strftime("%z")
    suffix = (off[:3] + ":" + off[3:]) if off else "Z"
    frac = ""
    if t.microsecond:
        frac = "." + ("%06d" % t.microsecond).rstrip("0")
    return t.strftime("%Y-%m-%dT%H:%M:%S") + frac + suffix


@dataclass
class Run:
    kind: str = ""
    trigger: str = ""
    started: datetime | None = None
    finished: datetime | None = None
    elapsed: str = ""
    total: int = 0
    ok: int = 0
    already: int = 0
    fail: int = 0
    skipped: int = 0
    all_failed: bool = False
    note: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Run":
        def ts(key: str) -> datetime | None:
            v = d.get(key)
            return datetime.fromisoformat(v) if isinstance(v, str) and v else None

        return cls(
            kind=d.get("kind", ""), trigger=d.get("trigger", ""),
            started=ts("started"), finished=ts("finished"),
            elapsed=d.get("elapsed", ""), total=int(d.get("total", 0)),
            ok=int(d.get("ok", 0)), already=int(d.get("already", 0)),
            fail=int(d.get("fail", 0)), skipped=int(d.get("skipped", 0)),
            all_failed=bool(d.get("all_failed", False)), note=d.get("note", ""),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "trigger": self.trigger,
            "started": go_time(self.started) if self.started else None,
            "finished": go_time(self.finished) if self.finished else None,
            "elapsed": self.elapsed, "total": self.total, "ok": self.ok,
            "already": self.already, "fail": self.fail, "skipped": self.skipped,
            "all_failed": self.all_failed, "note": self.note,
        }


@dataclass
class RetryState:
    day: str = ""
    used: int = 0
    next: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"day": self.day, "used": self.used}
        if self.next is not None:  # None → 省略键（omitempty 语义）
            out["next"] = go_time(self.next)
        return out


@dataclass
class Decision:
    at: datetime | None = None
    used: int = 0
    reason: str = ""


class Store:
    """ledger.go:111 —— path 为空时纯内存；所有公开方法加锁。"""

    def __init__(self, path: str = "", *, fs: Any = None, clock: Clock | None = None,
                 log: Any = None) -> None:
        self.path = path
        self._fs = fs
        self._clock = clock or _SystemClock()
        self._log = log
        self._lock = threading.Lock()
        self.runs: dict[str, Run] = {}
        self.retry: dict[str, RetryState] = {}
        self.fails = 0
        self.load()

    # ---- 时间入口（收敛 Go 的两处 time.Now） ----

    def _now(self) -> datetime:
        return self._clock.now()

    # ---- 只读查询 ----

    def Runs(self) -> dict[str, Run]:
        with self._lock:
            return dict(self.runs)

    def RetryStates(self) -> dict[str, RetryState]:
        with self._lock:
            return {k: RetryState(v.day, v.used, v.next) for k, v in self.retry.items()}

    # ---- 写入 ----

    def Record(self, r: Run) -> None:
        with self._lock:
            self._roll_locked(self._now())
            self.runs[r.kind] = r
            self._save_locked()

    def PlanRetry(self, kind: str, now: datetime, delay: timedelta, max_: int) -> Decision:
        with self._lock:
            self._roll_locked(now)
            st = self._slot_locked(kind, now)
            if delay <= timedelta(0) or max_ <= 0:
                return Decision(used=st.used, reason=ReasonDisabled)
            if st.used >= max_:
                return Decision(used=st.used, reason=ReasonMaxReached)
            at = now + delay
            if day(at) != day(now):
                return Decision(used=st.used, reason=ReasonNextDay)
            st.used += 1
            st.next = at
            self._save_locked()
            return Decision(at=at, used=st.used)

    def ArmedRetries(self, now: datetime) -> dict[str, datetime]:
        with self._lock:
            self._roll_locked(now)
            return {k: v.next for k, v in self.retry.items() if v.next is not None}

    def ConsumeRetry(self, kind: str, now: datetime) -> bool:
        with self._lock:
            self._roll_locked(now)
            st = self.retry.get(kind)
            if st is None or st.next is None or st.next > now:
                return False
            st.next = None
            self._save_locked()
            return True

    # ---- 私有（调用方必须已持锁，不重复加锁） ----

    def _slot_locked(self, kind: str, now: datetime) -> RetryState:
        st = self.retry.get(kind)
        if st is None:
            st = RetryState(day=day(now))
            self.retry[kind] = st
        return st

    def _roll_locked(self, now: datetime) -> None:
        today = day(now)
        for st in self.retry.values():
            if st.day != today:
                st.day, st.used, st.next = today, 0, None

    # ---- 落盘（FakeFS 注入；SavedAt 忽略字节） ----

    def _doc(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "runs": {k: v.as_dict() for k, v in self.runs.items()},
            "saved_at": go_time(self._now()),
        }
        if self.retry:
            doc["retry"] = {k: v.as_dict() for k, v in self.retry.items()}
        return doc

    def load(self) -> None:
        if not self.path:
            return
        try:
            raw = self._fs.read_bytes(self.path) if self._fs else open(self.path, "rb").read()
            obj = gojson.loads(raw)
        except Exception:
            return  # 读/解析失败静默按空台账
        if not isinstance(obj, dict):
            return
        for k, v in (obj.get("runs") or {}).items():
            if isinstance(v, dict):
                self.runs[k] = Run.from_dict(v)
        for k, v in (obj.get("retry") or {}).items():
            if isinstance(v, dict):
                st = RetryState(
                    day=v.get("day", ""), used=int(v.get("used", 0)),
                    next=datetime.fromisoformat(v["next"]) if v.get("next") else None,
                )
                self.retry[k] = st

    def _save_locked(self) -> None:
        if not self.path:
            return
        try:
            raw = gojson.dumps(self._doc(), indent="  ")
            dirname = self.path.rsplit("/", 1)[0] if "/" in self.path else ""
            if dirname:
                if self._fs:
                    self._fs.makedirs(dirname, 0o755)
                else:
                    import os
                    os.makedirs(dirname, 0o755, exist_ok=True)
            tmp = self.path + ".tmp"
            if self._fs:
                self._fs.write_bytes(tmp, raw, 0o600)
                self._fs.rename(tmp, self.path)
            else:
                with open(tmp, "wb") as fh:
                    fh.write(raw)
                import os
                os.replace(tmp, self.path)
        except Exception as exc:
            self._note_fail(exc)
            return
        if self.fails > 0:
            self._warn(f"[taskledger] 台账落盘恢复（此前连续失败 {self.fails} 次）")
            self.fails = 0

    def _note_fail(self, err: BaseException) -> None:
        if self.fails == 0:
            self._warn(
                f"WARN: [taskledger] 台账落盘失败（首次详报）: path={self.path} err={err}"
                "（台账退化为内存态，任务执行不受影响）"
            )
        elif self.fails % _PERSIST_LOG_EVERY == 0:
            self._warn(
                f"ERR: [taskledger] 台账连续落盘失败 {self.fails} 次: path={self.path} err={err}"
            )
        self.fails += 1

    def _warn(self, message: str) -> None:
        if self._log is not None:
            self._log.warn(message)
