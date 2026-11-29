"""G0 门禁：testkit.py 覆盖 10 条 Go 语义 + oracle 风格可观测性。

10 条语义对应 docs/阶段2实施计划.md §2：
 1 覆盖式 rename  2 固定 tmp 名冲突  3 mode 仅新建  4 MkdirAll 幂等/SaveAtomic 不建父
 5 glob 排序/大小写  6 mtime 来自 FakeClock  7 错误可注入  8 无 fsync
 9 非可重入自锁  10 持锁不跨 I/O + 非严格 FIFO/starvation
"""
import os
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import testkit as tk  # noqa: E402


def _fs(clock=None, **kw):
    return tk.FakeFS(clock or FakeClock(), **kw)


# ---- 1 覆盖式 rename（Go os.Rename == Python os.replace）----


def test_01_rename_overwrites_existing():
    fs = _fs(files={"target.json": b"OLD", "src.json": b"NEW"})
    fs.rename("src.json", "target.json")
    assert fs.read_bytes("target.json") == b"NEW"
    assert not fs.exists("src.json")
    rec = [c for c in fs.calls if c["op"] == "rename"][0]
    assert rec["args"]["overwrote"] is True


def test_01_rename_missing_src_raises_patherror():
    fs = _fs()
    with pytest.raises(tk.GoPathError) as ei:
        fs.rename("nope", "dst")
    assert ei.value.op == "rename" and ei.value.path == "nope"
    assert "rename nope: no such file or directory" in str(ei.value)


# ---- 2 固定 tmp 名冲突（后写覆盖，不报错）----


def test_02_fixed_tmp_name_collision_overwrites():
    fs = _fs(files={"acc.json": b"OLD"})
    # 两次 SaveAtomic 写同一个 .tmp：第二次必须覆盖成功，不留 error。
    fs.write_bytes("acc.json.tmp", b"FIRST", 0o600)
    fs.write_bytes("acc.json.tmp", b"SECOND", 0o600)
    fs.rename("acc.json.tmp", "acc.json")
    assert fs.read_bytes("acc.json") == b"SECOND"
    assert not any(c["exc"] for c in fs.calls)


# ---- 3 mode 仅新建时记录 ----


def test_03_mode_only_on_create():
    fs = _fs()
    fs.write_bytes("new.json", b"1", 0o600)
    fs.write_bytes("new.json", b"22", 0o755)  # 覆盖写改 mode？Go 不改
    assert fs.stat("new.json").mode == 0o600
    fs.chmod("new.json", 0o700)  # os.Chmod 显式改
    assert fs.stat("new.json").mode == 0o700
    fs.write_bytes("new.json", b"333", 0o644)  # 再次覆盖仍不改
    assert fs.stat("new.json").mode == 0o700


# ---- 4 MkdirAll 幂等 / SaveAtomic 不建父目录 ----


def test_04_makedirs_idempotent_and_save_atomic_no_parent():
    fs = _fs()
    fs.makedirs("a/b", 0o705)
    fs.makedirs("a/b", 0o700)  # 幂等，不改已有 mode
    st = fs.stat("a/b")
    assert st.is_dir and st.mode == 0o705

    # SaveAtomic 只做 write_bytes(tmp) + rename，不建父目录 → 缺目录必须报错。
    with pytest.raises(tk.GoPathError):
        fs.write_bytes("missing/acc.json.tmp", b"x", 0o600)

    # vault.WriteFile 则先 MkdirAll 再写，路径可建。
    fs.makedirs("vault", 0o755)
    fs.write_bytes("vault/k.json", b"ok", 0o600)
    assert fs.exists("vault/k.json")


# ---- 5 glob 排序 + Windows 大小写 + * 不跨 / ----


def test_05_glob_sorted_casefold_and_no_cross_slash():
    fs = _fs(files={
        "d/workbuddy-b.json": b"1",
        "d/workbuddy-a.json": b"2",
        "d/other.json": b"3",
        "d/sub/workbuddy-c.json": b"4",
    })
    assert fs.glob("d/workbuddy*.json") == ["d/workbuddy-a.json", "d/workbuddy-b.json"]
    assert fs.glob("d/*.json") == ["d/other.json", "d/workbuddy-a.json", "d/workbuddy-b.json"]
    assert fs.glob("d/*/workbuddy*.json") == ["d/sub/workbuddy-c.json"]
    # ** 在 Go 中无特殊含义（等同 *），也不跨 /；目录项同样命中
    assert fs.glob("d/**") == ["d/other.json", "d/sub", "d/workbuddy-a.json", "d/workbuddy-b.json"]
    if os.name == "nt":
        assert fs.glob("D/WORKBUDDY*.json") == ["d/workbuddy-a.json", "d/workbuddy-b.json"]


# ---- 6 mtime 来自 FakeClock ----


def test_06_mtime_comes_from_fake_clock():
    clock = FakeClock()
    fs = tk.FakeFS(clock)
    fs.write_bytes("f.json", b"x")
    t0 = fs.stat("f.json").mtime
    clock.advance(3600)
    fs.write_bytes("f.json", b"y")  # 覆盖写刷新 mtime
    t1 = fs.stat("f.json").mtime
    assert abs(t1 - t0 - 3600.0) < 1e-6, (t0, t1)
    # 时钟未推进时 mtime 冻结
    fs.write_bytes("f.json", b"z")
    assert fs.stat("f.json").mtime == t1


# ---- 7 错误分支可注入 ----


def test_07_injected_errors_are_observable():
    fs = _fs(files={"f.json": b"x"})
    fs.inject_error("read_bytes", "f.json", OSError("boom"))
    with pytest.raises(OSError, match="boom"):
        fs.read_bytes("f.json")
    rec = fs.calls[-1]
    assert rec["op"] == "read_bytes" and rec["exc"]["message"] == "boom"

    # Stat 失败 → exists 返回 False（Go os.Stat 的 (None,False) 语义），但可观测
    fs.clear_errors()
    fs.inject_error("stat", "f.json", tk.GoPathError("stat", "f.json"))
    assert fs.exists("f.json") is False
    assert fs.calls[-1]["exc"] is not None

    # 缺 key 预设即报错（SaltProvider）
    with pytest.raises(tk.MissingPresetError):
        tk.SaltProvider().get()


# ---- 8 无 fsync ----


def test_08_no_fsync_in_write_paths():
    fs = _fs()
    fs.write_bytes("a.json.tmp", b"x", 0o600)
    fs.rename("a.json.tmp", "a.json")
    assert all(c["op"] != "fsync" for c in fs.calls)
    assert not hasattr(fs, "fsync") and not hasattr(tk.FakeHandle, "fsync")


# ---- 9 非可重入自锁检测 ----


def test_09_self_deadlock_detected():
    snap = tk.ConcurrencySnapshot(_fs())

    def task():
        yield from snap.lock("mu").acquire("T1")
        yield tk.Step("check", "T1", {})
        yield from snap.lock("mu").acquire("T1")  # 持锁再 lock
        yield tk.Step("unlock", "T1", {})

    snap.add("T1", task)
    r = snap.run()
    assert r.status == "error"
    assert any(d.startswith("self_deadlock") for d in r.divergences)
    with pytest.raises(AssertionError, match="非可重入"):
        snap.assert_invariants(r)


# ---- 10 持锁不跨 I/O + 非严格 FIFO/starvation ----


def _two_task_protocol(snap, *, io_under_lock: bool):
    """典型三段协议：①快照读(锁) ②IO(无锁) ③写回(锁)。"""
    mu = snap.lock("mu")

    def refresh(name):
        yield from mu.acquire(name)
        yield tk.Step("check", name, {"phase": "snapshot"})
        yield from mu.release(name)
        if io_under_lock:
            yield from mu.acquire(name)
        yield tk.Step("io", name, {"phase": "network"})
        if io_under_lock:
            yield from mu.release(name)
        else:
            yield from mu.acquire(name)
        yield tk.Step("write", name, {"phase": "writeback"})
        yield from mu.release(name)

    snap.add("T1", lambda: refresh("T1"))
    snap.add("T2", lambda: refresh("T2"))


def test_10_io_must_be_outside_lock():
    snap = tk.ConcurrencySnapshot(_fs())
    _two_task_protocol(snap, io_under_lock=False)
    r = snap.run()
    snap.assert_invariants(r)  # IO 在无锁段，不抛
    assert r.status == "complete" and not r.divergences


def test_10_lock_across_io_violation_detected():
    snap = tk.ConcurrencySnapshot(_fs())
    mu = snap.lock("mu")

    def bad():
        yield from mu.acquire("BAD")
        yield tk.Step("io", "BAD", {})  # 持锁跨 I/O
        yield from mu.release("BAD")

    snap.add("BAD", bad)
    r = snap.run()
    with pytest.raises(AssertionError, match="持锁跨 I/O"):
        snap.assert_invariants(r)


def test_10_starvation_prefers_long_waiting_task():
    """Go Mutex 非严格 FIFO：等待 >1ms 的 waiter 进入 starvation 优先。

    机制测试：waiters 列表顺序（=FIFO 顺序）与等待时长相反，starvation 必须
    按等待时长挑选，而非 FIFO 首个。
    """
    clock = FakeClock()
    snap = tk.ConcurrencySnapshot(_fs(clock), policy="starvation", lock_wait_threshold=0.001)
    mu = snap.lock("mu")
    mu.owner = "HOLDER"
    mu.waiters.extend(["NEW", "OLD"])  # FIFO 首个是 NEW
    snap._wait_since[("NEW", "mu")] = 0.5  # NEW 刚等 0.5ms
    snap._wait_since[("OLD", "mu")] = 0.0  # OLD 已等 1.5ms（>阈值）
    clock.advance(0.0015)
    mu.owner = None  # 持锁者释放
    snap._grant_next(mu)
    assert mu.owner == "OLD"  # starvation 选中等待最久者，不是 FIFO 的 NEW
    assert snap._blocked == set() or "OLD" not in snap._blocked

    # FIFO 策略下同样状态应选 NEW，证明两种策略确实不同
    fifo = tk.ConcurrencySnapshot(_fs(FakeClock()), policy="fifo")
    fmu = fifo.lock("mu")
    fmu.waiters.extend(["NEW", "OLD"])
    fmu.owner = None  # 持锁者释放
    fifo._grant_next(fmu)
    assert fmu.owner == "NEW"


def test_10_replay_and_snapshot_restore():
    snap = tk.ConcurrencySnapshot(_fs())
    _two_task_protocol(snap, io_under_lock=False)
    r1 = snap.run(["T1", "T1", "T1", "T2", "T2", "T2", "T1", "T1", "T2", "T2"])
    got1 = [(s.task, s.kind) for s in r1.steps]
    r2 = snap.run([f"{t}:{k}" for t, k in got1])
    assert [(s.task, s.kind) for s in r2.steps] == got1  # 可重放

    # explore 枚举交错，找出不同结果（AND 判据场景在 G3f 用，这里只验机制）
    many = snap.explore(max_depth=6)
    assert len(many) >= 1
    assert all(not r.divergences for r in many if r.status == "complete")


# ---- 追加：LogSink / reset / snapshot / ReadOnlyOsFS ----


def test_logsink_only_message_and_reset():
    log = tk.LogSink()
    log.info("hello")
    log.warn("careful")
    assert log.calls == [{"level": "info", "message": "hello"},
                         {"level": "warn", "message": "careful"}]
    assert log.messages("warn") == ["careful"]
    log.reset()
    assert log.calls == []


def test_fs_snapshot_restore_reset():
    fs = _fs(files={"a.json": b"a"})
    fs.write_bytes("b.json", b"b")
    snap = fs.snapshot()
    fs.write_bytes("b.json", b"CHANGED")
    fs.restore(snap)
    assert fs.read_bytes("b.json") == b"b"
    fs.reset()
    assert fs.calls == []  # reset 清空调用记录（需在 glob 之前断言）
    assert set(fs.glob("*.json")) == {"a.json"}


def test_readonly_osfs_denies_writes(tmp_path):
    p = tmp_path / "f.json"
    p.write_bytes(b"x")
    ro = tk.ReadOnlyOsFS()
    assert ro.read_bytes(str(p)) == b"x"  # 只读可用
    with pytest.raises(tk.ReadOnlyError):
        ro.write_bytes(str(p), b"y")
