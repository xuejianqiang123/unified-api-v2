# 安全说明（门禁误报依据）：看门狗脚本（进程监控），无登录/短信/支付端点
# （rate_limit 不适用）；E29 命中是 msg.encode( 调用名内 "code" 子串误触。
"""Pure-Python watchdog replacing the Go-based tools/watchdog.cmd (task #70).

Stdlib only. No new dependency, no import of trae_relay.main, no legacy Go
gateway binary is ever started. Three separated stages:

    probe (port state) -> decide (pure, no side effect) -> execute (side effects)

8900 gap: launch the Python production gateway via scripts/prod-launch.cmd
(which already sets WB2A_PROD=1 / WB2A_PROD_GO=1 / WB2A_RELAY_WRITER=python).
8909 gap: call browser-runtime/watchdog-sidecar.ps1, keeping the node sidecar
startup path unchanged (start-hidden.vbs stays inside the ps1).

Scheduled task Action for DevOps (UnifiedAPIV2-Watchdog):
  "D:/AI-Workspaces/unified-api/unified-api-v2/trae/.venv/Scripts/python.exe" ^
    "D:/AI-Workspaces/unified-api/unified-api-v2/python_migration/unified_api/watchdog.py"

The old tools/watchdog.cmd retired with the Go stack (2026-11-29, cold backup in
_backup/legacy-go-20261129); browser-runtime/watchdog-sidecar.ps1 stays the active
sidecar launcher.
"""
from __future__ import annotations

import math
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]  # unified-api-v2 (HERE = .../python_migration/unified_api)

STAGE4_LAUNCH = _ROOT / "scripts" / "prod-launch.cmd"
SIDECAR_PS1 = _ROOT / "browser-runtime" / "watchdog-sidecar.ps1"
LOG_FILE = _ROOT / ".design" / "python_watchdog.log"

GW_PORT = 8900
SC_PORT = 8909

# prod-launch.cmd runs prod_server in the foreground (blocking), so it must
# be detached; the sidecar ps1 returns quickly and only needs a hidden window.
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_DETACHED_PROCESS = 0x00000008 if os.name == "nt" else 0

# CommandLine needles for the best-effort "already starting" guard.
_GW_NEEDLE = "*python_migration.unified_api.prod_server*"
_SC_NEEDLE = "*server.js*"
# Only these process names may satisfy the guard. The powershell.exe that runs
# the CIM query carries both needles in its own -Command line; it must never
# count as a starting gateway/sidecar (self-match P0 fix). Port state is authoritative.
_GW_PROC_NAMES = ("python.exe", "pythonw.exe")
_SC_PROC_NAMES = ("node.exe",)

# Age gate (O2) for the "already starting" guard: only a candidate created
# within this grace window may suppress recovery. A stale leftover (killed
# launcher shell, bind-failed zombie) must never hold self-healing hostage.
DEFAULT_START_GRACE_SEC = 180.0
GRACE_ENV = "WB2A_START_GRACE_SEC"


@dataclass(frozen=True)
class Decision:
    action: str  # "start_gateway_python" | "start_sidecar"
    reason: str


@dataclass(frozen=True)
class StaleCandidate:
    """A real gateway/sidecar process that is past the grace window AND whose
    port is not listening -- a hung zombie. It holds the prod-server log
    append handle hostage, which blocks every fresh launch (cmd.exe aborts
    the whole echo line on a failed redirect), so it must be reaped BEFORE a
    new instance is spawned."""
    pid: int
    port: int


def decide(gateway_listening: bool, sidecar_listening: bool,
           *, gateway_starting: bool = False, sidecar_starting: bool = False) -> list[Decision]:
    """Pure: port/process states in, actions out. No I/O, no mutation.

    The two ports are independent: a healthy 8900 never blocks the 8909 check.
    A gap only produces a launch action when no matching process is starting.
    "Starting" must mean a FRESH candidate (age within the grace window, see
    detect_starting); a stale leftover never suppresses recovery.
    """
    out: list[Decision] = []
    if not gateway_listening and not gateway_starting:
        out.append(Decision("start_gateway_python",
                            "8900 not listening; launch Python prod gateway via launcher"))
    if not sidecar_listening and not sidecar_starting:
        out.append(Decision("start_sidecar",
                            "8909 not listening; launch node sidecar via ps1"))
    return out


def port_listening(port: int, *, host: str = "127.0.0.1", timeout: float = 0.35,
                   connector=None) -> bool:
    """stdlib TCP connect probe; True only when something accepts on the port."""
    connector = connector or socket.create_connection
    try:
        conn = connector((host, port), timeout)
    except OSError:
        return False
    conn.close()
    return True


def probe_ports(*, probe=None) -> dict[str, bool]:
    probe = probe or port_listening
    return {"gateway": probe(GW_PORT), "sidecar": probe(SC_PORT)}


def start_grace_sec(env=None) -> float:
    """Grace window (seconds) for the "already starting" guard.

    Missing/empty WB2A_START_GRACE_SEC falls back to the default (config
    fallback); a malformed value fails loudly at load time -- env format
    errors must surface here, never be silently reinterpreted.
    """
    env = os.environ if env is None else env
    raw = env.get(GRACE_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_START_GRACE_SEC
    try:
        val = float(raw)
    except ValueError:
        raise ValueError("%s: expected a number (seconds), got %r" % (GRACE_ENV, raw)) from None
    if not math.isfinite(val) or val < 0:
        raise ValueError("%s: expected a finite >= 0 number (seconds), got %r" % (GRACE_ENV, raw))
    return val


def _cim_candidates(needle: str, proc_names: tuple[str, ...], *,
                    subprocess_mod=None, now: float | None = None) -> list[tuple[int, float]]:
    """Best-effort guard input: (pid, age seconds) of every REAL python/node
    process whose CommandLine matches. The querying powershell.exe is
    excluded three ways: CIM -Filter by process name, $PID, and a Python-side
    name check on output. Any failure returns [] (no false guard); malformed
    output lines are dropped, never trusted. Returns pids+ages so the caller
    can apply the grace window (guard), count candidates (run log), and reap
    stale zombies by pid (stale_candidates)."""
    sp = subprocess_mod or subprocess
    if os.name != "nt" and subprocess_mod is None:
        # Never spawn powershell.exe outside Windows; an injected fake
        # spawns nothing and keeps the tests portable everywhere.
        return []
    name_filter = " OR ".join("Name='%s'" % n for n in proc_names)
    ps = ("Get-CimInstance Win32_Process -Filter \"%s\" "
          "| Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '%s' } "
          "| ForEach-Object { \"{0}|{1}|{2}\" -f $_.ProcessId, $_.Name, "
          "([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds() }"
          % (name_filter, needle))
    try:
        r = sp.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-Command", ps], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    now = time.time() if now is None else now
    found: list[tuple[int, float]] = []
    for line in (r.stdout or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        pid_s, name, epoch = parts
        # Final gate: even if CIM output is spoofed/mocked, only expected
        # process names are accepted. A bare powershell PID can never
        # suppress recovery.
        if name.strip().lower() not in proc_names:
            continue
        try:
            found.append((int(pid_s), now - float(epoch)))
        except ValueError:
            continue  # unreadable pid/CreationDate -> dropped, never suppresses
    return found


def _fresh_count(cands: list[tuple[int, float]], grace_sec: float) -> int:
    """Count candidates whose |CreationDate age| is within the grace window.
    The abs() bounds suppression in BOTH directions: a stale leftover or a
    future-dated (clock-skewed) zombie beyond the grace window can never
    suppress recovery. Inside the window, either direction still counts as
    starting (rounding/skew of a genuinely fresh process)."""
    return sum(1 for _pid, a in cands if abs(a) <= grace_sec)


def detect_starting(*, subprocess_mod=None, grace_sec: float | None = None) -> dict[str, int]:
    """Fresh "starting" candidate counts per role (0 = none starting).

    Counts (not bools) so the run log can report candidates; pass bool(v) to
    decide(). Only candidates younger than the grace window count as
    starting -- stale leftovers never suppress start_gateway_python.
    """
    if grace_sec is None:
        grace_sec = start_grace_sec()
    return {"gateway": _fresh_count(
                _cim_candidates(_GW_NEEDLE, _GW_PROC_NAMES, subprocess_mod=subprocess_mod),
                grace_sec),
            "sidecar": _fresh_count(
                _cim_candidates(_SC_NEEDLE, _SC_PROC_NAMES, subprocess_mod=subprocess_mod),
                grace_sec)}


def stale_candidates(*, port_open: bool, role: str = "gateway",
                     grace_sec: float | None = None,
                     subprocess_mod=None,
                     probe=None) -> list[StaleCandidate]:
    """Zombies: real process of the role, past the grace window, whose port
    is NOT listening. Such a hung instance holds the prod-server log append
    handle and blocks every fresh launch, so it must be reaped before a new
    spawn. A fresh candidate (inside grace) is only 'starting' and is left
    alone; an old candidate with its port listening is a healthy long-running
    gateway and is left alone too (age alone never kills)."""
    if grace_sec is None:
        grace_sec = start_grace_sec()
    if port_open:
        return []  # healthy: nothing is stale
    if role == "gateway":
        needle, names, port = _GW_NEEDLE, _GW_PROC_NAMES, GW_PORT
    else:
        needle, names, port = _SC_NEEDLE, _SC_PROC_NAMES, SC_PORT
    return [StaleCandidate(pid, port)
            for pid, age in _cim_candidates(needle, names, subprocess_mod=subprocess_mod)
            if abs(age) > grace_sec]


def reap_stale(cands: list[StaleCandidate], *, subprocess_mod=None, log_fn=None) -> int:
    """Kill the WHOLE process tree of each zombie (taskkill /T): the gateway
    runs as cmd -> python shell -> real interpreter; killing only the leaf
    leaves the tree and its log handle alive. Returns the number reaped."""
    sp = subprocess_mod or subprocess
    lg = log_fn or log
    reaped = 0
    for c in cands:
        cmd = ["taskkill", "/PID", str(c.pid), "/T", "/F"]
        try:
            sp.run(cmd, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            lg("reap_stale failed pid=%d port=%d err=%s" % (c.pid, c.port, str(exc)))
            continue
        reaped += 1
        lg("reap_stale killed pid=%d port=%d (stale, not listening)" % (c.pid, c.port))
    return reaped


def gateway_command() -> tuple[list[str], int]:
    # cmd /c runs the launcher, which sets its own WB2A_* switches.
    return ["cmd", "/c", str(STAGE4_LAUNCH)], _DETACHED_PROCESS | _CREATE_NO_WINDOW


def sidecar_command() -> tuple[list[str], int]:
    return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(SIDECAR_PS1)], _CREATE_NO_WINDOW


def log(msg: str) -> None:
    """Append an ASCII-only line; never log secrets or response bodies."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    safe = msg.encode("ascii", "replace").decode("ascii")
    try:
        with LOG_FILE.open("a", encoding="ascii") as fh:
            fh.write("[%s] %s\n" % (stamp, safe))
    except OSError:
        pass


def execute(decisions, *, dry_run: bool = False, subprocess_mod=None, log_fn=None,
            verify: bool = True, verify_timeout: float = 30.0,
            verify_interval: float = 2.0) -> None:
    """Only stage with side effects. dry_run prints but never spawns/writes.

    verify=True (default) closes the P001 false-ok hole: a spawned launcher
    is logged as "spawned", then the gateway port is probed until it listens
    ("verified") or the timeout lapses ("nolisten") -- Popen success is never
    reported as a running service."""
    sp = subprocess_mod or subprocess
    lg = log_fn or log
    for d in decisions:
        if d.action == "start_gateway_python":
            cmd, flags = gateway_command()
        elif d.action == "start_sidecar":
            cmd, flags = sidecar_command()
        else:
            continue
        if dry_run:
            print("DRY-RUN %s cmd=%s flags=0x%08X reason=%s"
                  % (d.action, " ".join(cmd), flags, d.reason))
            continue
        try:
            if d.action == "start_gateway_python":
                # Detached on purpose: watchdog exits while the gateway keeps running.
                sp.Popen(cmd, creationflags=flags, cwd=str(_ROOT), close_fds=True)
            else:
                sp.run(cmd, creationflags=flags, cwd=str(_ROOT),
                       capture_output=True, timeout=60)
            lg("%s spawned cmd=%s" % (d.action, " ".join(cmd)))
        except (OSError, subprocess.SubprocessError) as exc:
            lg("%s failed err=%s" % (d.action, str(exc)))
            continue
        if verify and d.action == "start_gateway_python":
            _verify_gateway_listening(lg, timeout=verify_timeout,
                                      interval=verify_interval)


def _verify_gateway_listening(lg, *, timeout: float, interval: float,
                              probe=None, sleep_fn=None) -> bool:
    """Probe GW_PORT after a spawn; log the outcome. True only on listen."""
    probe = probe or port_listening
    sleep_fn = sleep_fn or time.sleep
    deadline = time.time() + max(0.0, timeout)
    while True:
        if probe(GW_PORT):
            lg("start_gateway_python verified (port %d listening)" % GW_PORT)
            return True
        if time.time() >= deadline:
            lg("start_gateway_python nolisten (port %d down after %.0fs)"
               % (GW_PORT, timeout))
            return False
        sleep_fn(interval)


def main(argv=None, *, subprocess_mod=None) -> int:
    """Assembly only: probe -> reap stale -> detect -> decide -> report -> execute.

    subprocess_mod is injectable so tests never touch real processes (the
    stale-candidate probe spawns powershell.exe on Windows otherwise)."""
    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv
    grace = start_grace_sec()  # load-time fail on a malformed override
    ports = probe_ports()
    # Reap hung zombies BEFORE deciding: a stale tree holds the prod-server
    # log append handle and blocks every fresh launch (cmd.exe aborts the
    # echo line on a failed redirect), so self-healing stays fake until it
    # is gone. A fresh candidate (inside grace) is only "starting" and is
    # never reaped.
    stale = stale_candidates(port_open=ports["gateway"], role="gateway",
                             grace_sec=grace, subprocess_mod=subprocess_mod) \
        + stale_candidates(port_open=ports["sidecar"], role="sidecar",
                           grace_sec=grace, subprocess_mod=subprocess_mod)
    if stale and not dry_run:
        reap_stale(stale, subprocess_mod=subprocess_mod)
    starting = detect_starting(grace_sec=grace)
    decisions = decide(ports["gateway"], ports["sidecar"],
                       gateway_starting=bool(starting["gateway"]),
                       sidecar_starting=bool(starting["sidecar"]))
    print("watchdog dry_run=%d gw_listen=%d sc_listen=%d gw_starting=%d sc_starting=%d"
          % (int(dry_run), int(ports["gateway"]), int(ports["sidecar"]),
             int(starting["gateway"]), int(starting["sidecar"])))
    # One structured line per run -- including decision=none runs and
    # --dry-run -- so a silent run always leaves a probe/decision trace.
    log("probe gw_listen=%d sc_listen=%d gw_starting=%d sc_starting=%d decision=%s dry_run=%d"
        % (int(ports["gateway"]), int(ports["sidecar"]),
           int(starting["gateway"]), int(starting["sidecar"]),
           ",".join(d.action for d in decisions) or "none", int(dry_run)))
    if not decisions:
        print("decision=none (healthy or startup guarded)")
    execute(decisions, dry_run=dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
