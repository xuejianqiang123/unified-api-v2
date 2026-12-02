#!/usr/bin/env python3
"""relay.json 荒谬时间戳校正器（G1 冻结时钟现场清理，显式脚本、人工择时执行）。

背景（GoPython 对账台账 G1 + 勘误 2026-11-29）：
  生产装配误挂 testkit FakeClock（冻结在 2026-01-01T00:00:00Z），冷却判据
  ``now < cool_until`` 被钉死、且一旦启用 key，冻结钟会把 2026-01 纪元窗口值
  写进 relay.json。面板曾展示三条荒谬数值（28652723/28661754/28661828——
  实为 cool_until 与 FakeClock 起点之差的展示伪值）。本脚本清理**文件内**的
  明显荒谬时间戳；G1 代码修复（生产走 SystemClock）另行提交。

保守判定（只修能证明荒谬的两类 + 一类数值，其余一律不动）：
  1. 时间字段的值是非布尔数值（int/float）——schema 是字符串，数值必错；
  2. 时间字段的值是纯数字字符串（原始秒数/展示伪值形态）；
  3. 时间字段的值落在 FakeClock 纪元窗口 [2026-01-01T00:00:00Z, +24h) ——
     冻结钟直写形态（Go 时代合法值不会恰好落在接管前 11 个月的这 1 天内）。
  以下**不修**：Go 零值 "0001-01-01T00:00:00Z"（规范"未知/从未"）、任何可解析的
  窗口外时间（含 Go 时代旧值）、无法解析的非数字字符串（只记 warning 不改）。

修值一律置 Go 零值 "0001-01-01T00:00:00Z"：cool_until=无冷却（被清的冷却事件
  从未真实发生过；且三键另有 disabled 位，不因清冷却被启用），last_*=未知/从未。
  绝不伪造"看起来合理"的时间——不知道真值就诚实留空。

只校正的时间字段（relay key 时间三元组 + quota 取数时刻；last_err 是错误消息
  字符串、cool_kind 是类型串，均**不是**时间，绝不触碰）：
  cool_until / last_success / last_used / fetched_at

安全轨：
  - 默认 dry-run 只报告不写盘；--apply 才落盘（单写者协议：relay.json 的写者是
    运行中的 Python 网关，执行前探活网关端口，存活即拒跑；改前 mtime 复查防撕裂）；
  - 改前备份（0600，含密钥同源内容，勿外传）；tmp+rename 原子替换（0600）；
  - 落盘后 python -m json.tool 校验语法；
  - 留痕：变更报告 JSON（只含字段路径与新旧值，不含 key/密码/令牌）随备份落盘。

用法：
  python scripts/fix_relay_timestamps.py                # dry-run（只读报告）
  python scripts/fix_relay_timestamps.py --apply        # 备份 + 校正 + 校验 + 留痕
  python scripts/fix_relay_timestamps.py --file 副本路径 # 对副本演练/清理
退出码：0=完成（含"无需修正"）；1=输入/校验错误；2=网关存活拒跑（fail-closed）。
"""
from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGET = REPO_ROOT / "data" / "relay.json"

ZERO_TIME = "0001-01-01T00:00:00Z"  # Go time.Time 零值 = 未知/从未
TIME_FIELDS = frozenset({"cool_until", "last_success", "last_used", "fetched_at"})
# FakeClock 冻结纪元窗口：2026-01-01T00:00:00Z 起 24h（吸收 advance() 漂移）
FAKE_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
FAKE_WINDOW = timedelta(hours=24)
# 允许解析的 RFC3339 形态（Go/ISO 兼容：Z 或 ±hh:mm，小数秒可选）


def _parse_ts(value: str) -> datetime | None:
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def classify(value: object) -> tuple[str, str]:
    """返回 (判定, 依据)。判定 ∈ {"keep", "fix", "warn"}。"""
    if isinstance(value, bool):
        return "warn", "布尔值出现在时间字段（非可证明荒谬，不动）"
    if isinstance(value, (int, float)):
        return "fix", f"数值型伪时间戳（schema 是字符串）: {value!r}"
    if isinstance(value, str):
        s = value.strip()
        if s.lstrip("-").isdigit():
            return "fix", f"纯数字字符串伪时间戳（原始秒数/展示伪值形态）: {s!r}"
        if s == ZERO_TIME:
            return "keep", "Go 规范零值"
        dt = _parse_ts(s)
        if dt is None:
            return "warn", f"无法解析的非数字字符串（不改）: {s!r}"
        if FAKE_EPOCH <= dt < FAKE_EPOCH + FAKE_WINDOW:
            return "fix", f"FakeClock 纪元窗口值（冻结钟直写形态）: {s!r}"
        return "keep", f"窗口外可解析时间（含 Go 时代合法旧值）: {s!r}"
    return "warn", f"意外类型 {type(value).__name__}（不改）"


def scan(node: object, path: str, findings: list[dict], ops: list[tuple], warnings: list[dict]) -> None:
    """findings=JSON 可序列化记录（留痕用）；ops=(父容器, 键, 路径) 直引用（写盘用，不做路径解析）。"""
    if isinstance(node, dict):
        for key, val in node.items():
            here = f"{path}.{key}"
            if key in TIME_FIELDS and not isinstance(val, (dict, list)):
                verdict, reason = classify(val)
                if verdict == "fix":
                    findings.append({"path": here, "old": val, "new": ZERO_TIME, "rule": reason})
                    ops.append((node, key, here))
                elif verdict == "warn":
                    warnings.append({"path": here, "value": val, "rule": reason})
                continue  # 时间字段值不再下钻
            scan(val, here, findings, ops, warnings)
    elif isinstance(node, list):
        for i, val in enumerate(node):
            scan(val, f"{path}[{i}]", findings, ops, warnings)


def gateway_alive() -> tuple[bool, str]:
    """探活网关监听端口（配置 listen + 影子 18000）。任一存活 → 拒跑。"""
    ports = {18000}
    cfg_path = REPO_ROOT / "config.json"
    try:
        obj = json.loads(cfg_path.read_text(encoding="utf-8"))
        listen = str(obj.get("listen", "")).strip()
        host, _, port_s = listen.rpartition(":")
        if port_s.isdigit():
            ports.add(int(port_s))
            host = host or "127.0.0.1"
    except (OSError, ValueError):
        host = "127.0.0.1"
    for port in sorted(ports):
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True, f"{host}:{port}"
        except OSError:
            continue
    return False, ""


def apply_fix(target: Path, obj: dict, mtime_at_read: int,
              findings: list[dict], ops: list[tuple]) -> Path:
    """对**同一解析对象**落改（ops 直引用指向它），mtime 守卫覆盖 读取→写入 全程。"""
    if target.stat().st_mtime_ns != mtime_at_read:
        raise RuntimeError("目标文件自读取后被并发修改（网关写者？），已放弃写入")
    # 备份（0600：与原文件同源含密钥，勿外传）
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = target.with_name(target.name + f".bak-{stamp}")
    shutil.copyfile(target, backup)
    backup.chmod(0o600)
    json.loads(backup.read_text(encoding="utf-8"))  # 备份完整性校验
    # 逐条落改：直引用父容器（扫描时捕获），不重排其它字段
    for container, key, _ in ops:
        container[key] = ZERO_TIME
    if target.stat().st_mtime_ns != mtime_at_read:
        raise RuntimeError("目标文件在处理期间被并发修改（网关写者？），已放弃写入；备份已留")
    tmp = target.with_name(target.name + ".tmp-fix")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    # json.tool 语法校验（任务指定口径）
    proc = subprocess.run([sys.executable, "-m", "json.tool", str(tmp)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"json.tool 校验失败，已放弃写入: {proc.stderr[:400]}")
    tmp.replace(target)
    # 留痕（只含路径与新旧值，不含 key/密码/令牌）
    report = target.with_name(target.name + f".fix-report-{stamp}.json")
    report.write_text(
        json.dumps({"target": str(target), "backup": str(backup), "applied_at": stamp,
                    "findings": findings}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    report.chmod(0o600)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="relay.json 荒谬时间戳校正（默认 dry-run）")
    ap.add_argument("--file", default=str(DEFAULT_TARGET), help="目标文件（默认 data/relay.json）")
    ap.add_argument("--apply", action="store_true", help="实际写盘（默认只读报告）")
    args = ap.parse_args()

    target = Path(args.file).resolve()
    if not target.is_file():
        print(f"ERROR 目标不存在: {target}", file=sys.stderr)
        return 1
    try:
        mtime_at_read = target.stat().st_mtime_ns
        obj = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"ERROR 目标解析失败: {type(exc).__name__}", file=sys.stderr)
        return 1

    findings: list[dict] = []
    ops: list[tuple] = []
    warnings: list[dict] = []
    scan(obj, "", findings, ops, warnings)

    print(f"target   : {target}")
    print(f"mode     : {'APPLY' if args.apply else 'DRY-RUN（未写盘）'}")
    print(f"findings : {len(findings)} 处待修正")
    for item in findings:
        print(f"  FIX  {item['path']}: {item['old']!r} -> {item['new']!r}  [{item['rule']}]")
    for item in warnings:
        print(f"  WARN {item['path']}: {item['rule']}")

    if not findings:
        print("无需修正（时间字段未见明显荒谬值）。")
        return 0

    if not args.apply:
        print("DRY-RUN 结束：加 --apply 执行（备份 + json.tool 校验 + 留痕）。")
        return 0

    # 单写者协议 fail-closed：写盘前探活网关（dry-run 只读不在此限）
    alive, where = gateway_alive()
    if alive:
        print(f"ABORT 网关端口存活（{where}）：relay.json 写者在跑，单写者协议下拒跑。"
              "请先停网关或等其退出后重试。", file=sys.stderr)
        return 2

    try:
        report = apply_fix(target, obj, mtime_at_read, findings, ops)
    except RuntimeError as exc:
        print(f"ABORT {exc}", file=sys.stderr)
        return 1
    print(f"applied  : {len(findings)} 处已校正")
    print(f"backup   : {target.name}.bak-*（同目录，0600）")
    print(f"report   : {report.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
