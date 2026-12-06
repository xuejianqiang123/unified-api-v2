"""prod-launch.cmd 日志写入容错判据（2026-12-05 8900 假自愈事故整改）。

事故机理：挂死进程持有 out.log 的 append 句柄 → 新实例的
`echo [stage4-launch] ... >> out.log` 重定向失败 → cmd.exe 对整行
中止 → set 与 python 行从未执行 → 服务永远起不来（watchdog 只看
Popen 返回，报 ok 但什么都没起来）。

判据（静态源码检查，不起真实服务）：
① echo 启动横幅必须有 fallback，重定向失败不得中止后续行；
② python 启动行必须在顶层（不在 if/goto 之后的条件分支里），
   保证无论日志成败都会执行。
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
LAUNCH = _ROOT / "scripts" / "prod-launch.cmd"


def _src() -> str:
    return LAUNCH.read_text(encoding="ascii")


def _logical_lines(src: str):
    """cmd 逻辑行：^ 换行续接拼接为一条。"""
    out, buf = [], ""
    for raw in src.splitlines():
        line = raw.rstrip()
        if line.endswith("^"):
            buf += line[:-1]
            continue
        out.append(buf + line)
        buf = ""
    if buf:
        out.append(buf)
    return out


def _banner_lines(src: str):
    return [l for l in _logical_lines(src) if l.startswith("echo [stage4-launch]")]


def test_banner_write_has_fallback_on_redirect_failure():
    """横幅写日志失败必须走 fallback（|| 之类），不得让脚本中止。"""
    banners = _banner_lines(_src())
    assert banners, "must keep the [stage4-launch] startup banner"
    for line in banners:
        assert "||" in line or "2>nul" in line, (
            "banner append must be fault-tolerant (use '||' fallback), got: %r" % line)


def test_python_line_runs_unconditionally_at_top_level():
    """python 启动行必须是顶层无条件行：不在任何 if 分支内，不受
    日志重定向成败影响。"""
    src = _src()
    lines = _logical_lines(src)
    py_idx = [i for i, l in enumerate(lines) if "python.exe" in l and "-m python_migration" in l]
    assert len(py_idx) == 1, "exactly one gateway launch line expected"
    idx = py_idx[0]
    # python 行本身不得对争用日志做 >> 追加重定向（那正是被锁毒死的入口）；
    # 允许 > 输出到临时文件（启动与日志解耦），日志追加在跑完后由 type 行做。
    assert ">>" not in lines[idx], (
        "python launch line must not append to the contended log: %r" % lines[idx])
    # 上文不得有未闭合的 if/goto 门（粗判：python 行前无裸 'if '/'goto ' 独立行）
    before = lines[:idx]
    assert not any(re.match(r"^\s*if\b", l) for l in before), (
        "python launch must not sit inside a conditional branch")
    assert not any(re.match(r"^\s*goto\b", l) for l in before), (
        "python launch must not sit behind a goto gate")


def test_python_line_is_top_level_after_cd():
    """python 行必须与 cd 同级（顶层），保证工作目录先就位再启动。"""
    lines = _logical_lines(_src())
    cd_idx = [i for i, l in enumerate(lines) if l.startswith("cd ")]
    py_idx = [i for i, l in enumerate(lines) if "python.exe" in l and "-m python_migration" in l]
    assert cd_idx and py_idx and cd_idx[0] < py_idx[0], (
        "cd to repo root must precede the gateway launch line")
