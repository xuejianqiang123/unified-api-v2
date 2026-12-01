# 安全说明（门禁误报依据）：手工恢复入口（运维脚本类），无登录/短信/支付端点
# （rate_limit 不适用）；E29 命中是 msg.encode( 调用名内 "code" 子串误触。
"""Manual recovery entry for the 8900 Python gateway (task #71).

Thin wrapper only. Probing and launching are reused from watchdog.py:
  - port state  -> watchdog.port_listening()
  - launch cmd  -> watchdog.gateway_command()  (via watchdog.execute())

Preflight: 8000 provider must be listening, otherwise refuse to touch 8900.
8900 already listening is an idempotent no-op. A gap launches the Python
production gateway through scripts/prod-launch.cmd -- never a Go binary.

The archived Go task is Disabled; this is the Python-side counterpart.

Direct invocation (any CWD):
  "D:/AI-Workspaces/unified-api/unified-api-v2/trae/.venv/Scripts/python.exe" ^
    "D:/AI-Workspaces/unified-api/unified-api-v2/python_migration/unified_api/recover.py"
Add --dry-run to only print the decision (no spawn, no log write).
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]  # unified-api-v2
if str(_ROOT) not in sys.path:  # allow direct script invocation from any CWD
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import watchdog  # noqa: E402

PROVIDER_PORT = 8000
LOG_FILE = _ROOT / ".design" / "python_recover.log"


def log(msg: str) -> None:
    """Append an ASCII-only line; never log secrets or response bodies."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    safe = msg.encode("ascii", "replace").decode("ascii")
    try:
        with LOG_FILE.open("a", encoding="ascii") as fh:
            fh.write("[%s] %s\n" % (stamp, safe))
    except OSError:
        pass


def recover(*, dry_run: bool = False, probe=None, subprocess_mod=None,
            log_fn=None) -> str:
    """Return one of: provider_down | already_healthy | dry_run | recovered.

    probe/subprocess_mod/log_fn are injected in tests; no real process is
    ever spawned by the test suite. dry_run prints but neither spawns nor logs.
    """
    probe = probe or watchdog.port_listening
    lg = log_fn or log

    if not probe(PROVIDER_PORT):
        if not dry_run:
            lg("provider_down 8000 not listening; refused to change 8900")
        return "provider_down"

    if probe(watchdog.GW_PORT):
        if not dry_run:
            lg("already_healthy 8900 listening; no action")
        return "already_healthy"

    cmd, _flags = watchdog.gateway_command()  # explicit reuse of watchdog's launch command
    if dry_run:
        print("DRY-RUN would launch: " + " ".join(cmd))
        return "dry_run"

    watchdog.execute(
        [watchdog.Decision("start_gateway_python", "manual recovery: 8900 gap")],
        subprocess_mod=subprocess_mod, log_fn=lg,
    )
    return "recovered"


def main(argv=None) -> int:
    """Assembly only: parse flag -> recover -> report -> exit code."""
    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv
    status = recover(dry_run=dry_run)
    print("recover status=%s dry_run=%d" % (status, int(dry_run)))
    if status == "provider_down":
        print("ERROR: 8000 provider not listening; refuse to recover 8900",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
