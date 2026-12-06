#!/usr/bin/env python3
"""排程一次性触发 CLI（D6）：scripts/sched_run.py <kind> [--dry-run]

替代顶班脚本手动面（Go cmd/signin / cmd/activity 定位）：
  - --dry-run：只装配 + 打印计划（kind/enabled/hours/next_fire），零副作用——
    不 dispatch、不写任何流水（data/checkin.json / data/usage_checkin.jsonl 不动）。
  - 真跑：sch.run_manual(kind) → 打印台账 Run 摘要（taskledger.Run.as_dict 键序）。

仓根从 __file__ 逐级向上探测（禁写死层级数；判据 python_migration/unified_api/
__init__.py 或 scripts/school_open_day_2026.py 任一命中），与 scripts.repo_root()
同口径。真跑装配走 prod_server.production_overrides + build_scheduler_from_disk
（与 prod_server 同一收口，cutover 证据即 8900 排程路径证据）。
红线：不盲写签到（豆包 fail-stop 链保真）、不逆向签名、不重导 Cookie、不碰 relay.json。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _repo_root() -> Path:
    """逐级向上探测仓根（禁写死层级数）：包锚点或 scripts 锚点任一命中即认。"""
    cur = Path(__file__).resolve().parent
    for candidate in (cur, *cur.parents):
        if (candidate / "python_migration" / "unified_api" / "__init__.py").is_file():
            return candidate
        if (candidate / "scripts" / "school_open_day_2026.py").is_file():
            return candidate
    return cur


def _next_fire(sch, kind: str):
    """计划触发点：checkin 走 sch.next_checkin_at（Go NextCheckinAt 同口径 L1）；
    其余 kind 走 fire_at（调度循环同一算法，含 L2 槽位）；禁用返回 None。"""
    spec = sch.spec
    if not spec.enabled.get(kind, False):
        return None
    if kind == "checkin":
        return sch.next_checkin_at()
    from python_migration.unified_api.scheduler import jitter
    return jitter.fire_at(sch.now(), tuple(spec.hours.get(kind, ())), kind,
                          jitter_minutes=spec.jitter_minutes,
                          jitter_salt=spec.jitter_salt,
                          random_delay_minutes=spec.random_delay_minutes,
                          random_delay_seed=spec.random_delay_seed)


def main(argv: list[str] | None = None) -> int:
    root = _repo_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from python_migration.unified_api.scheduler import core, jitter, wiring

    ap = argparse.ArgumentParser(
        description="排程一次性触发 CLI（D6）：打印计划（--dry-run）或真跑一轮")
    ap.add_argument("kind", choices=list(jitter.KINDS), help="任务类型")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印排程计划：不 dispatch、不写任何流水")
    args = ap.parse_args(argv)
    kind = args.kind

    if args.dry_run:
        # 构造零副作用（wiring 契约）：不启线程、不打上游、不写流水。
        sch = wiring.build_scheduler_from_disk(repo_root=str(root))
        spec = sch.spec
        enabled = bool(spec.enabled.get(kind, False))
        nxt = _next_fire(sch, kind)
        print("mode=dry-run (no dispatch, no ledger write)")
        print("kind=%s" % kind)
        print("enabled=%s" % ("true" if enabled else "false"))
        print("hours=%s" % json.dumps(list(spec.hours.get(kind, ()))))
        print("next_fire=%s" % (nxt.isoformat() if nxt is not None else "none"))
        return 0

    # 真跑：与 prod_server 同一生产装配面（D6 单一收口，定义点在 prod_server）。
    from python_migration.unified_api import prod_server, prod_transport
    transport = prod_transport.RealHttpTransport()
    sch = wiring.build_scheduler_from_disk(
        repo_root=str(root), **prod_server.production_overrides(str(root), transport))
    try:
        sch.run_manual(kind)
    except core.BusyError:
        print("ERROR %s busy (already running)" % kind, file=sys.stderr)
        return 2
    run = sch.ledger.Runs().get(kind) if sch.ledger is not None else None
    if run is None:
        print("kind=%s" % kind)
        print("ERROR no ledger run recorded", file=sys.stderr)
        return 2
    print("kind=%s trigger=%s" % (kind, run.trigger))
    print(json.dumps(run.as_dict(), ensure_ascii=False))
    return 1 if run.all_failed else 0


if __name__ == "__main__":
    sys.exit(main())
