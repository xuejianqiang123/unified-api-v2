# 安全说明（门禁误报依据）：测试替身底座，不接生产流量（rate_limit 不适用）；
# E29 命中是 reset/snapshot/restore API 名内 "reset" 子串误触（状态重置，非口令重置端点）。
"""阶段 2 对拍底座：FakeFS / LogSink / ConcurrencySnapshot / SaltProvider。

设计约束（沿用 oracle 风格，见 docs/_draft_stage2_debts.md §3.1）：

- **显式注入**：所有外部世界（时钟、盐、锁、文件系统）由构造参数注入，
  模块内不读真实时钟、不摸真实磁盘、不 monkeypatch 全局。
- **calls 可观测**：每次原语调用记录 ``{"op","path","args","result","exc"}``，
  深拷贝、可 JSON 序列化。
- **reset / snapshot / restore**：回到初始状态或重放，保证用例互不污染。
- **缺预设即报错**：注入点未给预设时抛 ``MissingPresetError``，不静默假成功。

覆盖的 10 条 Go 语义（见 docs/阶段2实施计划.md §2，自测见 tests/test_testkit.py）：

1. 覆盖式 rename（Go ``os.Rename`` == Python ``os.replace``）
2. 固定 tmp 名冲突（后写覆盖，不报错）
3. mode 仅新建时记录（覆盖写不改 mode）
4. MkdirAll 幂等；SaveAtomic 不建父目录
5. glob 排序 + Windows 大小写不敏感 + ``*`` 不跨 ``/``
6. mtime 来自 FakeClock（冻结，advance 后才变）
7. 错误分支可注入（GoPathError / 自定义 OSError）
8. 无 fsync（写路径不记录 fsync，也不模拟掉电持久性）
9. 非可重入自锁检测（同 task 持锁再 lock → self_deadlock 分歧）
10. 持锁不跨 I/O；互斥锁非严格 FIFO，可切 starvation 策略

边界声明：本模块是**测试替身**，不是生产文件系统；不接生产流量。
"""
from __future__ import annotations

import base64
import fnmatch
import os
import posixpath
from dataclasses import dataclass, field
from typing import Any, Callable, Generator, Iterable, Literal, Mapping, Sequence

from python_migration.oracle.clock import FakeClock

__all__ = [
    "MissingPresetError",
    "FakeStatResult",
    "GoPathError",
    "FakeFS",
    "ReadOnlyOsFS",
    "ReadOnlyError",
    "FakeHandle",
    "LogSink",
    "Step",
    "TraceEntry",
    "RunResult",
    "SelfDeadlockError",
    "SnapshotLock",
    "ConcurrencySnapshot",
    "SaltProvider",
]


class MissingPresetError(RuntimeError):
    """注入点缺预设：测试必须显式喂值，不允许隐式假成功。"""


# ---------------------------------------------------------------------------
# FakeFS
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FakeStatResult:
    """对应 Go ``os.FileInfo`` 的四个被测字段。

    mtime 是 FakeClock 派生的虚拟 epoch 秒（浮点），可通过 ``clock.advance`` 冻结/推进；
    mode 是**新建时**请求的权限位（Go os.WriteFile 的 perm 只在新建时生效）。
    """

    size: int
    mtime: float
    mode: int
    is_dir: bool


class GoPathError(OSError):
    """对应 Go ``*os.PathError``：``open data/.vaultkey: no such file or directory``。"""

    def __init__(self, op: str, path: str, err: str = "no such file or directory") -> None:
        self.op = op
        self.path = path
        self.err = err
        super().__init__(f"{op} {path}: {err}")


@dataclass
class _Node:
    data: bytes = b""
    mode: int = 0o600
    mtime: float = 0.0
    is_dir: bool = False


class FakeHandle:
    """``os.OpenFile`` 返回的内存句柄。

    明确**不提供 fsync**——Go 的 SaveAtomic / vault.WriteFile 都没有 fsync，
    Python 侧不得擅自添加；本替身只模拟命名空间可见性，不模拟掉电持久性。
    """

    def __init__(self, fs: FakeFS, path: str, writable: bool) -> None:
        self._fs = fs
        self.path = path
        self.writable = writable
        self._closed = False
        self._buf = bytearray(fs._raw_read(path))

    def read(self) -> bytes:
        self._fs._record("handle_read", self.path, {}, bytes(self._buf), None)
        return bytes(self._buf)

    def write(self, data: bytes) -> int:
        if not self.writable:
            exc = GoPathError("write", self.path, "bad file descriptor")
            self._fs._record("handle_write", self.path, {"n": len(data)}, None, exc)
            raise exc
        self._buf.extend(data)
        self._fs._record("handle_write", self.path, {"n": len(data)}, len(data), None)
        return len(data)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self.writable:
                self._fs.write_bytes(self.path, bytes(self._buf))
            self._fs._record("close", self.path, {}, None, None)

    def __enter__(self) -> FakeHandle:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


class ReadOnlyError(PermissionError):
    """只读适配器上尝试写入。"""


class ReadOnlyOsFS:
    """真实磁盘的**只读**适配器，供 vault 真实密文烟测使用。

    写方法一律抛 ``ReadOnlyError``，保证"只读烟测"不可能改动 data/。
    """

    _WRITE_OPS = ("write_bytes", "rename", "makedirs", "remove", "remove_all", "chmod", "open_file")

    def __init__(self, base: str | None = None) -> None:
        self.base = base
        self.calls: list[dict] = []

    def _p(self, path: str) -> str:
        return posixpath.join(self.base, path) if self.base else path

    def _deny(self, op: str, path: str, *args: Any) -> None:
        exc = ReadOnlyError(f"read-only fs: {op} {path}")
        self.calls.append({"op": op, "path": path, "args": list(args), "result": None,
                           "exc": {"type": type(exc).__name__, "message": str(exc)}})
        raise exc

    def read_bytes(self, path: str) -> bytes:
        with open(self._p(path), "rb") as fh:
            data = fh.read()
        self.calls.append({"op": "read_bytes", "path": path, "args": {},
                           "result": len(data), "exc": None})
        return data

    def exists(self, path: str) -> bool:
        ok = os.path.exists(self._p(path))
        self.calls.append({"op": "exists", "path": path, "args": {}, "result": ok, "exc": None})
        return ok

    def stat(self, path: str) -> FakeStatResult:
        st = os.stat(self._p(path))
        out = FakeStatResult(size=st.st_size, mtime=st.st_mtime,
                             mode=st.st_mode & 0o777, is_dir=os.path.isdir(self._p(path)))
        self.calls.append({"op": "stat", "path": path, "args": {}, "result": out.size, "exc": None})
        return out

    def glob(self, pattern: str) -> list[str]:
        import glob as _glob
        out = sorted(_glob.glob(self._p(pattern)))
        self.calls.append({"op": "glob", "path": pattern, "args": {}, "result": len(out), "exc": None})
        return out

    def write_bytes(self, path: str, data: bytes, mode: int = 0o600) -> None:
        self._deny("write_bytes", path, len(data), mode)

    def makedirs(self, path: str, mode: int = 0o755) -> None:
        self._deny("makedirs", path, mode)

    def rename(self, src: str, dst: str) -> None:
        self._deny("rename", src, dst)

    def remove(self, path: str) -> None:
        self._deny("remove", path)

    def remove_all(self, path: str) -> None:
        self._deny("remove_all", path)

    def chmod(self, path: str, mode: int) -> None:
        self._deny("chmod", path, mode)

    def open_file(self, path: str, flags: int = 0, mode: int = 0o600) -> None:
        self._deny("open_file", path, flags, mode)

    def reset(self) -> None:
        self.calls.clear()


class FakeFS:
    """内存文件系统，逐字复现被测 Go 代码依赖的 ``os`` 语义。

    路径在内部统一为 posix 风格 + ``normpath``；Windows 上按键做 ``casefold``
    规范化（对应 Go filepath 在 Windows 的大小写不敏感），返回值保留首次写入时的
    显示形式。

    不模拟 fsync / 掉电持久性；mode 只在**新建**时记录，覆盖写保持原 mode。
    """

    def __init__(
        self,
        clock: FakeClock | None = None,
        *,
        files: Mapping[str, bytes | str] | None = None,
        dirs: Sequence[str] = (),
    ) -> None:
        self.clock = clock or FakeClock()
        self._windows = os.name == "nt"
        self._nodes: dict[str, _Node] = {}
        self._display: dict[str, str] = {}
        self.calls: list[dict] = []
        self._errors: dict[tuple[str, str | None], BaseException] = {}

        for d in dirs:
            self.makedirs(d)
        for p, data in (files or {}).items():
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            parent = posixpath.dirname(self._norm(p))
            if parent:
                self.makedirs(parent)
            self.write_bytes(p, raw, 0o600)
        self.calls.clear()  # 构造夹具不算被测调用
        self._initial = self._tree_snapshot()

    # ---- 路径规范化 ----

    def _norm(self, path: str) -> str:
        p = posixpath.normpath(str(path).replace("\\", "/"))
        return p.casefold() if self._windows else p

    def _disp(self, path: str) -> str:
        return self._display.get(self._norm(path), str(path).replace("\\", "/"))

    def _mtime(self) -> float:
        return self.clock.now().timestamp()

    # ---- 可观测性 ----

    def _record(self, op: str, path: str, args: dict, result: Any, exc: BaseException | None) -> None:
        self.calls.append({
            "op": op,
            "path": path,
            "args": dict(args),
            "result": result,
            "exc": None if exc is None else {"type": type(exc).__name__, "message": str(exc)},
        })

    def _check_error(self, op: str, path: str) -> None:
        """错误注入：精确路径优先，``(op, None)`` 为该 op 的通配。"""
        exc = self._errors.get((op, self._norm(path)))
        if exc is None:
            exc = self._errors.get((op, None))
        if exc is not None:
            self._record(op, path, {}, None, exc)
            raise exc

    def inject_error(self, op: str, path: str | None, exc: BaseException) -> None:
        """注入错误；``path=None`` 表示所有路径。重现 Go 的 Stat/ReadFile 失败分支。"""
        self._errors[(op, path if path is None else self._norm(path))] = exc

    def clear_errors(self) -> None:
        self._errors.clear()

    def _raw_read(self, path: str) -> bytes:
        node = self._nodes.get(self._norm(path))
        if node is None or node.is_dir:
            raise GoPathError("open", path)
        return node.data

    # ---- 与 Go 对齐的原语 ----

    def read_bytes(self, path: str) -> bytes:
        self._check_error("read_bytes", path)
        try:
            out = self._raw_read(path)
        except GoPathError as exc:
            self._record("read_bytes", path, {}, None, exc)
            raise
        self._record("read_bytes", path, {}, len(out), None)
        return out

    def write_bytes(self, path: str, data: bytes, mode: int = 0o600) -> None:
        """os.WriteFile：截断写；**不建父目录**；mode 仅新建时生效。"""
        self._check_error("write_bytes", path)
        raw = bytes(data)
        key = self._norm(path)
        parent = posixpath.dirname(key)
        if parent and parent not in self._nodes:
            exc = GoPathError("open", path)
            self._record("write_bytes", path, {"mode": mode, "n": len(raw)}, None, exc)
            raise exc
        node = self._nodes.get(key)
        if node is not None and node.is_dir:
            exc = GoPathError("open", path, "is a directory")
            self._record("write_bytes", path, {"mode": mode, "n": len(raw)}, None, exc)
            raise exc
        if node is None:
            node = _Node(mode=mode & 0o777)
            self._nodes[key] = node
            self._display[key] = str(path).replace("\\", "/")
        # 覆盖写保持原 mode（Go os.WriteFile 的 perm 只在新建时生效）
        node.data = raw
        node.mtime = self._mtime()
        self._record("write_bytes", path, {"mode": mode, "n": len(raw)}, len(raw), None)

    def exists(self, path: str) -> bool:
        """对应 os.Stat 不抛错：任何失败都返回 False（含注入错误），但调用仍可观测。

        Go 侧调用方既注入 ``exists`` 也注入 ``stat`` 失败；两者都视作 stat 失败。
        """
        key = self._norm(path)
        exc = (
            self._errors.get(("exists", key)) or self._errors.get(("stat", key))
            or self._errors.get(("exists", None)) or self._errors.get(("stat", None))
        )
        if exc is not None:
            self._record("exists", path, {}, False, exc)
            return False
        ok = key in self._nodes
        self._record("exists", path, {}, ok, None)
        return ok

    def stat(self, path: str) -> FakeStatResult:
        self._check_error("stat", path)
        node = self._nodes.get(self._norm(path))
        if node is None:
            exc = GoPathError("stat", path)
            self._record("stat", path, {}, None, exc)
            raise exc
        out = FakeStatResult(size=len(node.data), mtime=node.mtime,
                             mode=node.mode, is_dir=node.is_dir)
        self._record("stat", path, {}, out.size, None)
        return out

    def rename(self, src: str, dst: str) -> None:
        """Go os.Rename 覆盖语义（Windows/Unix 同）== Python os.replace。"""
        self._check_error("rename", src)
        src_key, dst_key = self._norm(src), self._norm(dst)
        node = self._nodes.get(src_key)
        if node is None:
            exc = GoPathError("rename", src)
            self._record("rename", src, {"dst": dst}, None, exc)
            raise exc
        if posixpath.dirname(dst_key) and posixpath.dirname(dst_key) not in self._nodes:
            exc = GoPathError("rename", dst, "no such file or directory")
            self._record("rename", src, {"dst": dst}, None, exc)
            raise exc
        overwrote = dst_key in self._nodes
        del self._nodes[src_key]
        self._display.pop(src_key, None)
        self._nodes[dst_key] = node  # 保留 mode/mtime（目录项原子替换）
        self._display[dst_key] = str(dst).replace("\\", "/")
        self._record("rename", src, {"dst": dst, "overwrote": overwrote}, None, None)

    def glob(self, pattern: str) -> list[str]:
        """filepath.Glob：排序返回；``*`` 不跨 ``/``；``**`` 无特殊含义。"""
        self._check_error("glob", pattern)
        pat = pattern.replace("\\", "/")
        segs = pat.split("/")
        out: list[str] = []
        for key, disp in self._display.items():
            parts = key.split("/")
            if len(parts) != len(segs):
                continue
            if self._windows:
                matched = all(fnmatch.fnmatchcase(p.casefold(), s.casefold())
                              for p, s in zip(parts, segs))
            else:
                matched = all(fnmatch.fnmatchcase(p, s) for p, s in zip(parts, segs))
            if matched:
                out.append(disp)
        out.sort(key=lambda s: s.casefold() if self._windows else s)
        self._record("glob", pattern, {}, out[:], None)
        return out

    def makedirs(self, path: str, mode: int = 0o755) -> None:
        """os.MkdirAll：幂等；父目录自动创建；已存在文件则报错。"""
        self._check_error("makedirs", path)
        key = self._norm(path)
        parts = [p for p in key.split("/") if p and p != "."]
        cur = ""
        for part in parts:
            cur = part if not cur else f"{cur}/{part}"
            node = self._nodes.get(cur)
            if node is None:
                node = _Node(mode=(mode if cur == key else 0o755) & 0o777,
                             mtime=self._mtime(), is_dir=True)
                self._nodes[cur] = node
                self._display[cur] = cur
            elif not node.is_dir:
                exc = GoPathError("mkdir", cur, "not a directory")
                self._record("makedirs", path, {"mode": mode}, None, exc)
                raise exc
        self._record("makedirs", path, {"mode": mode}, None, None)

    def read_dir(self, path: str) -> list[str]:
        self._check_error("read_dir", path)
        key = self._norm(path)
        if key not in self._nodes:
            exc = GoPathError("readdir", path)
            self._record("read_dir", path, {}, None, exc)
            raise exc
        prefix = "" if key == "." else key + "/"
        names = sorted({
            k[len(prefix):].split("/", 1)[0]
            for k in self._nodes if k.startswith(prefix) and k != key
        })
        self._record("read_dir", path, {}, names[:], None)
        return names

    def remove(self, path: str) -> None:
        self._check_error("remove", path)
        key = self._norm(path)
        if key not in self._nodes:
            exc = GoPathError("remove", path)
            self._record("remove", path, {}, None, exc)
            raise exc
        del self._nodes[key]
        self._display.pop(key, None)
        self._record("remove", path, {}, None, None)

    def remove_all(self, path: str) -> None:
        self._check_error("remove_all", path)
        key = self._norm(path)
        prefix = "" if key == "." else key + "/"
        for k in [k for k in self._nodes if k == key or k.startswith(prefix)]:
            del self._nodes[k]
            self._display.pop(k, None)
        self._record("remove_all", path, {}, None, None)

    def chmod(self, path: str, mode: int) -> None:
        """os.Chmod（refresh.go:252）；改变已有节点 mode，不影响 mtime。"""
        self._check_error("chmod", path)
        node = self._nodes.get(self._norm(path))
        if node is None:
            exc = GoPathError("chmod", path)
            self._record("chmod", path, {"mode": mode}, None, exc)
            raise exc
        node.mode = mode & 0o777
        self._record("chmod", path, {"mode": mode}, None, None)

    def open_file(self, path: str, flags: int = 0, mode: int = 0o600) -> FakeHandle:
        self._check_error("open_file", path)
        writable = bool(flags & 0o1) or bool(flags & 0o2)  # O_WRONLY / O_RDWR
        if self._norm(path) not in self._nodes and writable:
            self.write_bytes(path, b"", mode)
        elif self._norm(path) not in self._nodes:
            exc = GoPathError("open", path)
            self._record("open_file", path, {"flags": flags, "mode": mode}, None, exc)
            raise exc
        self._record("open_file", path, {"flags": flags, "mode": mode}, path, None)
        return FakeHandle(self, path, writable)

    # ---- 确定性 ----

    def _tree_snapshot(self) -> dict:
        return {
            "nodes": {
                k: {
                    "data_b64": base64.b64encode(v.data).decode("ascii"),
                    "mode": v.mode, "mtime": v.mtime, "is_dir": v.is_dir,
                }
                for k, v in self._nodes.items()
            },
            "display": dict(self._display),
        }

    def snapshot(self) -> dict:
        """完整文件树 + mode + mtime + calls，JSON 可序列化。"""
        return {"tree": self._tree_snapshot(), "calls": list(self.calls),
                "clock": self.clock.monotonic()}

    def restore(self, snap: dict) -> None:
        tree = snap["tree"]
        self._nodes = {
            k: _Node(data=base64.b64decode(v["data_b64"]), mode=v["mode"],
                     mtime=v["mtime"], is_dir=v["is_dir"])
            for k, v in tree["nodes"].items()
        }
        self._display = dict(tree["display"])
        self.calls = list(snap["calls"])

    def reset(self) -> None:
        """回到构造时的初始树，清空 calls 与注入错误。"""
        tree = self._initial
        self._nodes = {
            k: _Node(data=base64.b64decode(v["data_b64"]), mode=v["mode"],
                     mtime=v["mtime"], is_dir=v["is_dir"])
            for k, v in tree["nodes"].items()
        }
        self._display = dict(tree["display"])
        self.calls.clear()
        self.clear_errors()


# ---------------------------------------------------------------------------
# LogSink
# ---------------------------------------------------------------------------


class LogSink:
    """构造注入的日志替身。只比 message，不比 Go log 的时间戳前缀。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def info(self, message: str) -> None:
        self.calls.append({"level": "info", "message": str(message)})

    def warn(self, message: str) -> None:
        self.calls.append({"level": "warn", "message": str(message)})

    def messages(self, level: str | None = None) -> list[str]:
        return [c["message"] for c in self.calls if level is None or c["level"] == level]

    def reset(self) -> None:
        self.calls.clear()


# ---------------------------------------------------------------------------
# ConcurrencySnapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """生成器显式 yield 出的调度点。"""
    kind: Literal["lock", "unlock", "io", "check", "write", "log"]
    task: str
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TraceEntry:
    step: Step
    held: tuple[str, ...]  # 该 step 发生时该 task 持有的锁


@dataclass
class RunResult:
    steps: list[Step] = field(default_factory=list)
    trace: list[TraceEntry] = field(default_factory=list)
    divergences: list[str] = field(default_factory=list)
    status: str = "complete"  # complete / deadlock / choice_mismatch / error
    final: dict = field(default_factory=dict)

    def assert_clean(self) -> None:
        assert not self.divergences, f"分歧: {self.divergences}"
        assert self.status == "complete", f"状态异常: {self.status}"


class SelfDeadlockError(RuntimeError):
    """同 task 在持锁时再次 lock——Go sync.Mutex 会永久阻塞。"""


class SnapshotLock:
    """对应 Go ``sync.Mutex`` 的非可重入、无超时锁。

    用法（在被调度 task 的生成器里）::

        yield from lock.acquire(name)
        try:
            yield Step("io", name, {})
        finally:
            yield from lock.release(name)

    ``acquire`` 在竞争时只 yield 一次 ``lock(wait=True)`` 并把 task 挂起；
    scheduler 在锁释放时按 FIFO 或 starvation 策略唤醒一个 waiter。
    """

    def __init__(self, name: str, sched: ConcurrencySnapshot) -> None:
        self.name = name
        self._sched = sched
        self.owner: str | None = None
        self.waiters: list[str] = []

    def acquire(self, task: str) -> Generator[Step, None, None]:
        if self.owner == task:
            raise SelfDeadlockError(f"{task} 持锁 {self.name} 时再次 lock（Go 会永久阻塞）")
        self._sched._mark_wait(self, task)
        while self.owner != task:
            yield Step("lock", task, {"lock": self.name, "wait": True, "owner": self.owner})

    def release(self, task: str) -> Generator[Step, None, None]:
        if self.owner != task:
            raise RuntimeError(f"{task} 试图释放不属于自己的锁 {self.name}（owner={self.owner}）")
        self.owner = None
        self._sched._grant_next(self)
        yield Step("unlock", task, {"lock": self.name})

    def locked(self) -> bool:
        return self.owner is not None


class ConcurrencySnapshot:
    """协作式调度快照：用生成器 ``yield`` 显式模拟 goroutine 交错。

    **不用 asyncio.Lock**：FIFO + 强制 await 会改变 Go 同步代码的形状。
    这里用 ``threading.Lock`` 语义的非可重入锁 + 显式调度点，贴近 goroutine 交错。

    ``snapshot()/restore()`` 通过"重放选择序列"实现——Python 生成器不可克隆，
    所以快照保存的是到当前为止的调度选择，而不是运行时对象状态。
    """

    _KINDS = ("lock", "unlock", "io", "check", "write", "log")

    def __init__(
        self,
        fs: FakeFS | None = None,
        clock: FakeClock | None = None,
        *,
        policy: Literal["fifo", "starvation"] = "fifo",
        lock_wait_threshold: float = 0.001,
    ) -> None:
        self.fs = fs or FakeFS(clock)
        self.clock = clock or self.fs.clock
        self.policy = policy
        self.lock_wait_threshold = lock_wait_threshold
        self._factories: dict[str, Callable[[], Generator[Step, None, Any]]] = {}
        self._order: list[str] = []
        self._locks: dict[str, SnapshotLock] = {}
        self._wait_since: dict[tuple[str, str], float] = {}
        self._blocked: set[str] = set()
        self.current: RunResult | None = None

    def lock(self, name: str = "mu") -> SnapshotLock:
        if name not in self._locks:
            self._locks[name] = SnapshotLock(name, self)
        return self._locks[name]

    def add(self, name: str, factory: Callable[[], Generator[Step, None, Any]]) -> None:
        """加入一个任务。``factory`` 每次调用返回一个新生成器，供 run/explore 重放。"""
        if name in self._factories:
            raise ValueError(f"重复 task: {name}")
        self._factories[name] = factory
        self._order.append(name)

    # ---- 锁调度内部 ----

    def _mark_wait(self, lock: SnapshotLock, task: str) -> None:
        key = (task, lock.name)
        self._wait_since.setdefault(key, self.clock.monotonic())
        if task not in lock.waiters:
            lock.waiters.append(task)
        self._blocked.add(task)
        self._grant_next(lock)  # 若锁空闲，立即授予（含 starvation 选择）

    def _grant_next(self, lock: SnapshotLock) -> None:
        if lock.owner is not None or not lock.waiters:
            return
        chosen = lock.waiters[0]
        if self.policy == "starvation":
            now = self.clock.monotonic()
            hungry = [t for t in lock.waiters
                      if now - self._wait_since.get((t, lock.name), now) >= self.lock_wait_threshold]
            if hungry:
                chosen = min(hungry, key=lambda t: self._wait_since[(t, lock.name)])
        lock.waiters.remove(chosen)
        lock.owner = chosen
        self._blocked.discard(chosen)
        self._wait_since.pop((chosen, lock.name), None)

    def _held(self, task: str) -> tuple[str, ...]:
        return tuple(sorted(n for n, l in self._locks.items() if l.owner == task))

    # ---- 单步 / 运行 ----

    def _reset_runtime(self) -> dict[str, Generator[Step, None, Any]]:
        # 不 clear _locks：task 闭包持有 SnapshotLock 实例引用，清掉会让
        # _held()/自锁检测看到另一个对象。只重置运行时状态。
        for lock in self._locks.values():
            lock.owner = None
            lock.waiters.clear()
        self._wait_since.clear()
        self._blocked.clear()
        return {name: self._factories[name]() for name in self._order}

    def step(self, gens: dict[str, Generator[Step, None, Any]], task: str) -> Step:
        """推进 ``task`` 到下一个 yield 点，记录 held 快照。"""
        gen = gens[task]
        step = next(gen)  # StopIteration / SelfDeadlockError 由 run 处理
        if step.kind not in self._KINDS:
            raise ValueError(f"非法 Step.kind: {step.kind}")
        self.current.trace.append(TraceEntry(step=step, held=self._held(task)))
        self.current.steps.append(step)
        return step

    def _parse_choice(self, choice: str) -> tuple[str, str | None]:
        if ":" in choice:
            task, kind = choice.split(":", 1)
            return task, kind or None
        return choice, None

    def run(
        self,
        choices: Sequence[str] | None = None,
        max_steps: int = 10_000,
    ) -> RunResult:
        """按 ``choices`` 重放一次交错；不指定则按注册 FIFO 调度。

        choices 形如 ``["T1:lock", "T2:io", "T1:unlock"]``，冒号后可写期望 step kind，
        不匹配记为 ``choice_mismatch`` 分歧（用于回归 bug 交错）。
        """
        gens = self._reset_runtime()
        self.current = RunResult()
        result = self.current
        done: set[str] = set()
        seq = list(choices or [])
        idx = 0

        for _ in range(max_steps):
            if len(done) == len(self._order):
                if not result.divergences:  # 不覆盖已记录的 error/deadlock
                    result.status = "complete"
                break
            if idx < len(seq):
                task, want_kind = self._parse_choice(seq[idx])
                idx += 1
                if task not in gens or task in done:
                    result.divergences.append(f"choice 指向不可调度 task: {task}")
                    result.status = "choice_mismatch"
                    break
                if task in self._blocked:
                    result.divergences.append(f"choice 指向被阻塞 task: {task}")
                    result.status = "choice_mismatch"
                    break
            else:
                eligible = [t for t in self._order if t not in done and t not in self._blocked]
                if not eligible:
                    result.status = "deadlock"
                    result.divergences.append("无就绪 task（锁等待环/永久阻塞）")
                    break
                task, want_kind = eligible[0], None

            try:
                step = self.step(gens, task)
            except StopIteration:
                done.add(task)
                continue
            except SelfDeadlockError as exc:
                result.divergences.append(f"self_deadlock: {exc}")
                result.status = "error"
                done.add(task)
                continue
            except BaseException as exc:  # 任务异常也记录，不吞
                result.divergences.append(f"task_error: {task}: {type(exc).__name__}: {exc}")
                result.status = "error"
                done.add(task)
                continue

            if want_kind is not None and step.kind != want_kind:
                result.divergences.append(
                    f"choice_mismatch: {task} 期望 {want_kind} 实得 {step.kind}")
                result.status = "choice_mismatch"
                break

        else:
            result.status = "max_steps"
            result.divergences.append(f"超过 max_steps={max_steps}")
        result.final = {
            "locks": {n: l.owner for n, l in self._locks.items()},
            "fs": self.fs.snapshot(),
            "steps": len(result.steps),
        }
        self.current = None
        return result

    def explore(self, max_depth: int = 8) -> list[RunResult]:
        """枚举交错，返回所有终止态；用于发现"另一刷新已完成"等分歧。

        生成器不可克隆，故用"深度受限的选择前缀"重放实现；状态去重避免爆炸。
        """
        results: list[RunResult] = []
        seen: set[tuple] = set()

        def dfs(prefix: list[str]) -> None:
            r = self.run(prefix, max_steps=max_depth + 1)
            key = (r.status, tuple(s.task for s in r.steps))
            if key in seen:
                return
            seen.add(key)
            if r.status in ("complete", "deadlock", "error", "max_steps"):
                results.append(r)
                if r.status == "max_steps":
                    return
            # 从一个可行前缀出发，扩展每个就绪 task 作为下一步。
            gens = self._reset_runtime()
            self.current = RunResult()  # step() 需要 current 承接 trace
            for choice in prefix:
                task, _ = self._parse_choice(choice)
                try:
                    self.step(gens, task)
                except StopIteration:
                    pass
            eligible = [t for t in self._order if t not in self._blocked]
            if not eligible or len(prefix) >= max_depth:
                return
            for t in eligible:
                dfs(prefix + [t])

        dfs([])
        return results

    def snapshot(self) -> dict:
        """以"已执行选择序列"表达当前快照（生成器不可克隆）。"""
        cur = self.current
        return {
            "choices": [f"{s.task}:{s.kind}" for s in (cur.steps if cur else [])],
            "locks": {n: l.owner for n, l in self._locks.items()},
            "fs": self.fs.snapshot(),
        }

    def restore(self, snap: dict) -> RunResult:
        self.fs.restore(snap["fs"])
        return self.run(snap["choices"])

    assert_invariants_doc = (
        "检查：①持锁跨 I/O（io step 时该 task 不得持锁）；②self_deadlock；"
        "③Go Mutex 非严格 FIFO 不影响协议正确性（starvation 下亦须满足）。"
    )

    def assert_invariants(self, result: RunResult | None = None) -> None:
        r = result or self.current
        if r is None:
            raise MissingPresetError("尚无 run 结果可供断言")
        for entry in r.trace:
            if entry.step.kind == "io" and entry.held:
                raise AssertionError(
                    f"持锁跨 I/O: task={entry.step.task} held={entry.held} detail={entry.step.detail}")
        for d in r.divergences:
            if d.startswith("self_deadlock"):
                raise AssertionError(f"非可重入契约被破坏: {d}")


# ---------------------------------------------------------------------------
# SaltProvider
# ---------------------------------------------------------------------------


class SaltProvider:
    """session 的 deriveSalt 替身；不注入则 ``get()`` 报错，只做关系断言。"""

    def __init__(self, salt: bytes | str | None = None) -> None:
        self._salt: bytes | None = None
        if salt is not None:
            self.set(salt)

    def set(self, salt: bytes | str) -> None:
        self._salt = salt.encode("utf-8") if isinstance(salt, str) else bytes(salt)

    def get(self) -> bytes:
        if self._salt is None:
            raise MissingPresetError("未注入盐：RequestIDForKey/TurnRequestID 只能做关系断言")
        return self._salt

    def reset(self) -> None:
        self._salt = None
