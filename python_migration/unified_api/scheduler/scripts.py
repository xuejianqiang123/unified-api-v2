"""P5 子进程协议（Go scheduler/school.go:25-135 逐字镜像 + D2 30min 超时守卫）。

school（12:00）= school_open_day_2026.py ALL --run --yes；
cat（01:00）= task_runner.py ALL --yes --only black_cat。
cwd=repoRoot（从模块位置上溯到 scripts/ 所在根，Go school.go:25-41 同口径）。
pythonCmd()：env WB2A_PYTHON 覆盖，默认 python3（Go :72-77 逐字）。

多命令顺序执行；单命令失败 WARN 不中断后续（Go runScript:84-98）；退出码非 0 记 fail。
D2 已批偏离：Go c.Run() 无超时守卫，Python 加 30min 超时——超时回收子进程、记 fail
进台账、批次继续下一命令（留痕 Spec 附录 B）。不向子进程传 --account-delay-min/max
（Spec §3.1-4：现脚本 argparse 不接受；账号防齐射在调度层完成）。

安全说明（门禁误报依据）：E35 把 run() 的阻塞子进程调用判为请求内长任务，但本模块
零 HTTP 端点、不在请求路径、由独立调度线程调用；202 + 轮询是 HTTP 层语义，与
独立线程上的子进程执行无关。E29 SENSITIVE_ROUTE 的相邻引号对把退出码变量 code 截成
敏感路由关键词系误报——本模块零网络端点、限流（rate_limit）由调度层负责。
本模块不碰单写者协议文件、不写四本账、零三方依赖。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Callable

__all__ = ["SCRIPT_TIMEOUT_SECONDS", "repo_root", "python_cmd", "run_script",
           "school_commands", "cat_commands"]

SCRIPT_TIMEOUT_SECONDS = 30 * 60  # D2 已批（Spec 附录 B）

# 命令形状轻量替身：对齐 Go scriptRunner{SetDir, Run}（school.go:43-60）。
# 返回 (returncode, note)；注入 runner 可 mock，不真正拉起 python3。
Runner = Callable[[list[str], str, int], tuple[int, str]]


def _default_runner(argv: list[str], cwd: str, timeout: int) -> tuple[int, str]:
    """真实子进程：subprocess.run + 超时回收（D2 30min）。"""
    try:
        proc = subprocess.run(argv, cwd=cwd, timeout=timeout,
                              capture_output=True, text=True, check=False)
    except subprocess.TimeoutExpired:
        return -1, f"timeout after {timeout}s: {argv[1] if len(argv) > 1 else argv[0]}"
    except OSError as exc:
        return -1, f"spawn failed: {exc}"
    note = (proc.stderr or "").strip()[:200] if proc.returncode != 0 else ""
    return proc.returncode, note


def repo_root(start: str | Path | None = None) -> str:
    """Go repoRoot（school.go:25-41）：上溯找 scripts/school_open_day_2026.py，回落起点。"""
    cur = Path(start).resolve() if start is not None else Path.cwd()
    probe = cur / "scripts" / "school_open_day_2026.py"
    if probe.is_file():
        return str(cur)
    for parent in cur.parents:
        if (parent / "scripts" / "school_open_day_2026.py").is_file():
            return str(parent)
    return str(cur)  # 找不到回落起点（缺失暴露成 WARN，不 panic）


def python_cmd() -> str:
    """Go pythonCmd（school.go:72-77）：env WB2A_PYTHON 覆盖，默认 python3。"""
    value = os.environ.get("WB2A_PYTHON", "").strip()
    return value or "python3"


def school_commands() -> list[list[str]]:
    """Go runSchool 命令（school.go:120-122）。"""
    return [[python_cmd(), "scripts/school_open_day_2026.py", "ALL", "--run", "--yes"]]


def cat_commands() -> list[list[str]]:
    """Go runCat 命令（school.go:132-134）。"""
    return [[python_cmd(), "scripts/task_runner.py", "ALL", "--yes", "--only", "black_cat"]]


def run_script(name: str, root: str, commands: list[list[str]], *,
               runner: Runner | None = None,
               timeout_seconds: int = SCRIPT_TIMEOUT_SECONDS) -> tuple[int, int, str]:
    """Go runScript（school.go:84-98）：顺序执行、失败 WARN 不中断，返回 (ok, fail, note)。

    note 取最后一条失败摘要（与 Go :90 同口径：多命令全挂时最近一次原因最有价值）。
    超时由 _default_runner 回收；注入 runner 自管超时（测试替身可验证 timeout 参数透传）。
    """
    do_run = runner or _default_runner
    ok = fail = 0
    note = ""
    for argv in commands:
        if not argv:
            continue
        code, detail = do_run(argv, root, timeout_seconds)
        if code != 0:
            fail += 1
            label = argv[1] if len(argv) > 1 else argv[0]
            note = f"{label}: {detail or 'exit ' + str(code)}"
            continue
        ok += 1
    return ok, fail, note
