"""调度器包门面（Spec §2.1）：仅装配导出，业务链按 P2-P6 分期落位。

P1 交付面：resolve/ScheduleSpec + Scheduler（排程内核、防重入三层、NextCheckinAt）
+ jitter（FNV-1a / sha256 确定性派生）。import 方向单向：本包依赖库层，
库层禁止反向 import scheduler.*（Spec §2.3 红线 7）。
"""
from .core import BusyError, ScheduleSpec, Scheduler, resolve

__all__ = ["BusyError", "ScheduleSpec", "Scheduler", "resolve"]
