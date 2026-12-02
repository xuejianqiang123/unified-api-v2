"""P5 子进程协议 + keepalive 单测：锁 Go school.go:25-135 / scheduler.go:951-986 语义。

关键判据：school/cat 命令形状逐字、repoRoot 上溯、WB2A_PYTHON 覆盖、D2 30min 超时
回收记 fail 且批次继续、单命令失败 WARN 不中断；keepalive 的 refresh 失败→NoteFail、
session dead 连3次禁用、成功清计数+BackfillRealm+SaveAtomic、落盘失败不中断。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from python_migration.unified_api import auth, pool
from python_migration.unified_api.scheduler import keepalive, scripts
from python_migration.unified_api.scheduler.upstream_tasks import TaskError
from python_migration.unified_api import upstream

CST = timezone(timedelta(hours=8))


# ---- scripts ----

def test_school_and_cat_command_shapes():
    assert scripts.school_commands() == [
        [scripts.python_cmd(), "scripts/school_open_day_2026.py", "ALL", "--run", "--yes"]]
    assert scripts.cat_commands() == [
        [scripts.python_cmd(), "scripts/task_runner.py", "ALL", "--yes", "--only", "black_cat"]]


def test_python_cmd_env_override(monkeypatch):
    monkeypatch.setenv("WB2A_PYTHON", "python")
    assert scripts.python_cmd() == "python"
    monkeypatch.setenv("WB2A_PYTHON", "   ")
    assert scripts.python_cmd() == "python3"  # 空串回落默认


def test_repo_root_upward_search():
    # 从子目录起上溯应找到项目根（scripts/ 所在）
    import pathlib
    sub = pathlib.Path(scripts.repo_root()) / "python_migration" / "unified_api"
    assert scripts.repo_root(str(sub)) == scripts.repo_root()


def test_run_script_all_ok():
    calls = []
    def runner(argv, cwd, timeout):
        calls.append((argv, cwd, timeout))
        return 0, ""
    ok, fail, note = scripts.run_script("school", "/root",
                                        scripts.school_commands(), runner=runner)
    assert (ok, fail, note) == (1, 0, "")
    assert calls[0][0] == scripts.school_commands()[0]
    assert calls[0][2] == 30 * 60  # D2 超时透传


def test_run_script_failure_warn_not_interrupt():
    seen = []
    def runner(argv, cwd, timeout):
        seen.append(argv[1] if len(argv) > 1 else argv[0])
        return (1, "boom") if "school" in argv[1] else (0, "")
    cmds = [["python3", "scripts/a.py"], ["python3", "scripts/school_open_day_2026.py"],
            ["python3", "scripts/c.py"]]
    ok, fail, note = scripts.run_script("test", "/root", cmds, runner=runner)
    assert (ok, fail) == (2, 1)
    assert len(seen) == 3  # 失败命令后续仍执行
    assert "school_open_day_2026.py" in note


def test_run_script_timeout_recorded_as_fail():
    def runner(argv, cwd, timeout):
        return -1, f"timeout after {timeout}s: {argv[1]}"
    ok, fail, note = scripts.run_script("cat", "/root", scripts.cat_commands(), runner=runner)
    assert (ok, fail) == (0, 1) and "timeout" in note


def test_run_script_note_is_last_failure():
    def runner(argv, cwd, timeout):
        return (1, "first") if argv[1].endswith("a.py") else (1, "second")
    cmds = [["python3", "scripts/a.py"], ["python3", "scripts/b.py"]]
    ok, fail, note = scripts.run_script("t", "/root", cmds, runner=runner)
    assert fail == 2 and "second" in note


# ---- keepalive ----

class FakePool:
    def __init__(self):
        self.refresh_fail = []
        self.refresh_ok = []
        self.cleared = []
        self.dead = []
        self.disabled = False
        self.saves = 0
        self.save_error = None

    def note_refresh_fail(self, uid, err):
        self.refresh_fail.append((uid, err))

    def note_refresh_ok(self, uid):
        self.refresh_ok.append(uid)

    def clear_session_dead(self, uid):
        self.cleared.append(uid)

    def note_session_dead(self, uid):
        self.dead.append(uid)
        if len(self.dead) >= 3:
            self.disabled = True
            return True
        return False

    def save(self):
        self.saves += 1
        if self.save_error is not None:
            raise self.save_error


def _acct(uid="u1", realm="cn"):
    return auth.Auth(uid=uid, realm=realm, domain="www.codebuddy.cn",
                     access_token="at", refresh_token="rt", expires_at=0)


def test_keepalive_success_chain():
    p = FakePool()
    saved = []
    a = _acct()
    a.save_atomic = lambda: saved.append(a.uid)
    runner = keepalive.KeepaliveRunner(p, lambda acct: None)
    tally = runner.run([(a, False, "u1")])
    assert tally == {"total": 1, "ok": 1, "fail": 0, "skipped": 0, "disabled_now": 0}
    assert p.refresh_ok == ["u1"] and p.cleared == ["u1"]
    assert saved == ["u1"]
    assert a.realm == "cn"  # BackfillRealm 幂等（已有 realm 不动）


def test_keepalive_backfills_empty_realm():
    p = FakePool()
    a = _acct(realm="")
    a.domain = "www.codebuddy.cn"
    a.save_atomic = lambda: None
    keepalive.KeepaliveRunner(p, lambda acct: None).run([(a, False, "u1")])
    assert a.realm == "cn"  # 空 realm 按 domain 补（auth.backfill_realm）


def test_keepalive_session_dead_disables_after_three():
    p = FakePool()
    a = _acct()
    err = TaskError(upstream.ErrKind.SESSION_DEAD, 401, "12153 session dead")
    runner = keepalive.KeepaliveRunner(p, lambda acct: (_ for _ in ()).throw(err))
    r1 = runner.run([(a, False, "u1")])
    r2 = runner.run([(a, False, "u1")])
    r3 = runner.run([(a, False, "u1")])
    assert r1["disabled_now"] == 0 and r2["disabled_now"] == 0
    assert r3["disabled_now"] == 1
    assert len(p.refresh_fail) == 3 and len(p.dead) == 3
    assert p.refresh_ok == [] and p.cleared == []  # 失败分支不写成功面
    # pool.save 落盘缺口：只在新禁用（第3次）显式落一次，前两次累计未禁用不刷盘
    assert p.saves == 1


def test_keepalive_non_dead_error_no_disable():
    p = FakePool()
    a = _acct()
    err = TaskError(upstream.ErrKind.SERVER, 500, "server error")
    runner = keepalive.KeepaliveRunner(p, lambda acct: (_ for _ in ()).throw(err))
    r = runner.run([(a, False, "u1")])
    assert r["fail"] == 1 and r["disabled_now"] == 0
    assert p.dead == [] and len(p.refresh_fail) == 1
    assert p.saves == 0  # 非 session dead 失败不触发禁用落盘


def test_keepalive_msg_marker_session_dead_without_kind():
    p = FakePool()
    a = _acct()
    err = RuntimeError("Offline user session not found")
    runner = keepalive.KeepaliveRunner(p, lambda acct: (_ for _ in ()).throw(err))
    runner.run([(a, False, "u1")])
    assert p.dead == ["u1"]  # 无 kind 但 msg 命中 12153 族 → 判 session dead


def test_keepalive_skips_disabled_and_no_refresh_token():
    p = FakePool()
    a1, a2 = _acct("u1"), _acct("u2")
    a2.refresh_token = ""
    runner = keepalive.KeepaliveRunner(p, lambda acct: None)
    tally = runner.run([(a1, True, "u1"), (a2, False, "u2")])
    assert tally["skipped"] == 2 and tally["total"] == 0


def test_keepalive_pool_save_oserror_does_not_interrupt():
    # 池态落盘非致命：新禁用时 save() 抛 OSError 只 WARN，不中断账号遍历
    p = FakePool()
    p.save_error = OSError("disk full")
    a1, a2 = _acct("u1"), _acct("u2")
    err = TaskError(upstream.ErrKind.SESSION_DEAD, 401, "12153 session dead")
    runner = keepalive.KeepaliveRunner(p, lambda acct: (_ for _ in ()).throw(err))
    r = runner.run([(a1, False, "u1"), (a2, False, "u2")])
    # 两号各累计 1 次（未达 3 次阈值），本用例不触发禁用落盘；验证失败分支整体不因 save 中断
    assert r["fail"] == 2 and r["disabled_now"] == 0
    # 触发禁用那一刻的 save 异常不中断：直接连跑三次到阈值
    r3 = runner.run([(a1, False, "u1")])
    assert r3["disabled_now"] == 1 and p.saves == 1  # save 被调用且 OSError 被吞


def test_keepalive_save_failure_does_not_interrupt():
    p = FakePool()
    a1, a2 = _acct("u1"), _acct("u2")
    def boom():
        raise OSError("disk full")
    a1.save_atomic = boom
    saved = []
    a2.save_atomic = lambda: saved.append("u2")
    runner = keepalive.KeepaliveRunner(p, lambda acct: None)
    tally = runner.run([(a1, False, "u1"), (a2, False, "u2")])
    assert tally["ok"] == 2 and saved == ["u2"]  # 落盘失败不中断后续账号
