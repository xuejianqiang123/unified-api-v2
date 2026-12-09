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

import contextlib
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]  # unified-api-v2 (HERE = .../python_migration/unified_api)

STAGE4_LAUNCH = _ROOT / "scripts" / "prod-launch.cmd"
SIDECAR_PS1 = _ROOT / "browser-runtime" / "watchdog-sidecar.ps1"
LOG_FILE = _ROOT / ".design" / "python_watchdog.log"
# HTTP 假死连续失败计数（只在注入/生产探针路径落盘；坏文件 fail-soft 归零）。
HTTP_STRIKE_FILE = _ROOT / ".design" / "watchdog_http_strike.json"

GW_PORT = 8900
SC_PORT = 8909
HTTP_HEALTH_PATH = "/healthz/live"
HTTP_HEALTH_TIMEOUT = 3.0
HTTP_STRIKE_THRESHOLD = 2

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
           *, gateway_starting: bool = False, sidecar_starting: bool = False,
           gateway_http_ok: bool | None = None) -> list[Decision]:
    """Pure: port/process states in, actions out. No I/O, no mutation.

    The two ports are independent: a healthy 8900 never blocks the 8909 check.
    A gap only produces a launch action when no matching process is starting.
    "Starting" must mean a FRESH candidate (age within the grace window, see
    detect_starting); a stale leftover never suppresses recovery.

    gateway_http_ok is the HTTP /healthz verdict layered on top of the TCP
    verdict: port LISTENING + HTTP unhealthy means the event loop is wedged
    (watchdog's pure TCP probe cannot see it). `False` produces a restart
    action; `True`/`None` preserve the legacy port-only decision exactly.
    The restart is suppressed inside the start grace window so a freshly
    spawned gateway is never killed before it finishes booting.
    """
    out: list[Decision] = []
    if not gateway_listening and not gateway_starting:
        out.append(Decision("start_gateway_python",
                            "8900 not listening; launch Python prod gateway via launcher"))
    elif (gateway_listening and gateway_http_ok is False and not gateway_starting):
        out.append(Decision("restart_gateway_http_unhealthy",
                            "8900 TCP listening but /healthz HTTP unhealthy; "
                            "reap old tree then restart Python prod gateway"))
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


def port_owner_pids(port: int, *, subprocess_mod=None) -> set[int]:
    """PIDs actually LISTENING on `port` (Windows: Get-NetTCPConnection OwningProcess).

    S1 fix: a CommandLine needle match is NOT a safe reap scope -- a sibling
    healthy instance on another port matches the same needle and would be
    killed by taskkill /T /F. Only the real socket owner may be reaped. Any
    query failure returns an EMPTY set; the caller must fail closed (reap
    nothing) rather than fall back to the broad needle list.
    """
    sp = subprocess_mod or subprocess
    if os.name != "nt" and subprocess_mod is None:
        return set()
    ps = ("Get-NetTCPConnection -LocalPort %d -State Listen "
          "| Select-Object -ExpandProperty OwningProcess" % int(port))
    try:
        r = sp.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-Command", ps], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return set()
    owners: set[int] = set()
    for line in (r.stdout or "").splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid > 0:
            owners.add(pid)
    return owners


def _http_status(url: str, timeout: float) -> int:
    """stdlib GET -> status code. HTTPError carries a real status and is not
    a probe failure; transport errors propagate to http_healthy as False."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def http_healthy(port: int, path: str = HTTP_HEALTH_PATH,
                 timeout: float = HTTP_HEALTH_TIMEOUT, *, fetch=None) -> bool:
    """True only when the liveness endpoint returns exactly 200.

    Default path is HTTP_HEALTH_PATH (/healthz/live): a pure event-loop probe,
    NOT the G2 /healthz readiness (which returns 503 on an empty/exhausted
    account pool -- a correct business state that must never trigger a restart).

    `fetch(url, timeout)` is injectable so tests use zero network; any
    exception (timeout, connection refused, DNS, malformed response) is
    reported as unhealthy. Never logs the URL body or credentials.
    """
    fetch = fetch or _http_status
    url = "http://127.0.0.1:%d%s" % (int(port), path)
    try:
        return int(fetch(url, timeout)) == 200
    except Exception:  # noqa: BLE001 探针失败一律判不健康，不向调用方泄漏异常
        return False


def probe_ports(*, probe=None, http_fetch=None) -> dict[str, bool]:
    """TCP state for both ports; `gateway_http_ok` appears only when an HTTP
    fetch is supplied (injectable in tests, always supplied in production).
    Legacy two-key callers keep their exact shape."""
    probe = probe or port_listening
    out: dict[str, bool] = {"gateway": bool(probe(GW_PORT)),
                            "sidecar": bool(probe(SC_PORT))}
    if http_fetch is not None:
        out["gateway_http_ok"] = http_healthy(GW_PORT, fetch=http_fetch)
    return out


def http_strike(prev: int, *, healthy: bool, threshold: int = HTTP_STRIKE_THRESHOLD) \
        -> tuple[int, bool]:
    """Consecutive-failure gate: a single timeout must never restart a healthy
    gateway. Healthy resets to zero; (count, should_restart) is pure."""
    if healthy:
        return (0, False)
    count = max(0, int(prev)) + 1
    return (count, count >= threshold)


def _load_http_strike(path: Path) -> int:
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        val = int(obj.get("http_fail_count", 0)) if isinstance(obj, dict) else 0
    except (OSError, ValueError, TypeError, AttributeError):
        return 0
    return val if val >= 0 else 0


def _save_http_strike(path: Path, count: int) -> None:
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"http_fail_count": int(count)}, sort_keys=True),
                        encoding="utf-8")
    except OSError:
        pass  # 探针状态写失败不得阻断自愈决策


@contextlib.contextmanager
def _file_lock(path: Path):
    """Cross-process exclusive lock on a sibling .lock file (S4).

    A single file lock serializes strike read-modify-write across the scheduled
    watchdog and any manual invocation. msvcrt on Windows, fcntl elsewhere;
    both released in finally so a crash mid-RMW never wedges future runs.
    """
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def advance_http_strike(path: Path, *, healthy: bool,
                        threshold: int = HTTP_STRIKE_THRESHOLD,
                        load_fn=None, save_fn=None, lock_fn=None) -> tuple[int, bool]:
    """S4: atomic read-modify-write of the strike counter.

    The whole load -> http_strike -> save sequence runs under one exclusive
    lock, so two concurrent watchdog invocations cannot both read count=1 and
    write count=2 (double restart). All three I/O points are injectable for
    zero-real-file tests that force an interleaving window.
    """
    load = load_fn or _load_http_strike
    save = save_fn or (lambda p, n: _save_http_strike(p, n))
    lock = lock_fn or _file_lock
    with lock(path):
        prev = load(path)
        count, restart = http_strike(prev, healthy=healthy, threshold=threshold)
        if count != prev:
            save(path, count)
    return count, restart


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


def wait_port_released(port: int, *, timeout: float = 10.0, interval: float = 0.25,
                       probe=None, sleep_fn=None) -> bool:
    """S6: block until the reaped old process actually releases the port.

    taskkill /T /F is asynchronous: Popen'ing the replacement before the old
    socket closes makes it bind-fail, and verify() can then see the old process
    still listening -> false "verified". True only when the port is observed
    free; False on timeout means the caller must SKIP the spawn.
    """
    probe = probe or port_listening
    sleep_fn = sleep_fn or time.sleep
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if not probe(port):
            return True
        if time.monotonic() >= deadline:
            return False
        sleep_fn(min(interval, max(0.0, deadline - time.monotonic())))


def execute(decisions, *, dry_run: bool = False, subprocess_mod=None, log_fn=None,
            verify: bool = True, verify_timeout: float = 30.0,
            verify_interval: float = 2.0, stale_candidates=None,
            http_probe=None, port_probe=None, port_wait_timeout: float = 10.0,
            sleep_fn=None) -> None:
    """Only stage with side effects. dry_run prints but never spawns/writes.

    verify=True (default) closes the P001 false-ok hole: a spawned launcher
    is logged as "spawned", then the gateway port is probed until it listens
    ("verified") or the timeout lapses ("nolisten") -- Popen success is never
    reported as a running service. An injected http_probe additionally rejects
    a TCP-listening-but-wedged gateway.

    `restart_gateway_http_unhealthy` must reap the old process tree FIRST:
    the wedged instance still owns the log append handle and port 8900, so a
    bare Popen would bind-fail and self-healing would stay fake."""
    sp = subprocess_mod or subprocess
    lg = log_fn or log
    for d in decisions:
        if d.action in ("start_gateway_python", "restart_gateway_http_unhealthy"):
            cmd, flags = gateway_command()
        elif d.action == "start_sidecar":
            cmd, flags = sidecar_command()
        else:
            continue
        if dry_run:
            print("DRY-RUN %s cmd=%s flags=0x%08X reason=%s"
                  % (d.action, " ".join(cmd), flags, d.reason))
            continue
        if d.action == "restart_gateway_http_unhealthy":
            reap_stale(list(stale_candidates or []), subprocess_mod=sp, log_fn=lg)
            # S6: wait for the killed tree to release GW_PORT before spawning.
            # A spawn into a still-bound port bind-fails and verify() can then
            # see the old process -> fake "verified"; skip on timeout instead.
            if not wait_port_released(GW_PORT, timeout=port_wait_timeout,
                                      probe=port_probe, sleep_fn=sleep_fn):
                lg("restart_gateway_http_unhealthy skipped spawn: port %d not released "
                   "after %.1fs" % (GW_PORT, port_wait_timeout))
                continue
        try:
            if d.action in ("start_gateway_python", "restart_gateway_http_unhealthy"):
                # Detached on purpose: watchdog exits while the gateway keeps running.
                sp.Popen(cmd, creationflags=flags, cwd=str(_ROOT), close_fds=True)
            else:
                sp.run(cmd, creationflags=flags, cwd=str(_ROOT),
                       capture_output=True, timeout=60)
            lg("%s spawned cmd=%s" % (d.action, " ".join(cmd)))
        except (OSError, subprocess.SubprocessError) as exc:
            lg("%s failed err=%s" % (d.action, str(exc)))
            continue
        if verify and d.action in ("start_gateway_python",
                                   "restart_gateway_http_unhealthy"):
            _verify_gateway_listening(lg, timeout=verify_timeout,
                                      interval=verify_interval,
                                      http_probe=http_probe)


def _verify_gateway_listening(lg, *, timeout: float, interval: float,
                              probe=None, sleep_fn=None, http_probe=None) -> bool:
    """Probe GW_PORT after a spawn; log the outcome. True only on TCP listen
    AND (when injected) HTTP health -- a wedged event loop must not be
    reported as a verified restart just because the socket accepts."""
    probe = probe or port_listening
    sleep_fn = sleep_fn or time.sleep
    deadline = time.time() + max(0.0, timeout)
    while True:
        if probe(GW_PORT) and (http_probe is None or http_probe(GW_PORT)):
            lg("start_gateway_python verified (port %d listening, http %s)"
               % (GW_PORT, "ok" if http_probe is not None else "n/a"))
            return True
        if time.time() >= deadline:
            lg("start_gateway_python nolisten/unhealthy "
               "(port %d tcp+http down after %.0fs)" % (GW_PORT, timeout))
            return False
        sleep_fn(interval)


def main(argv=None, *, subprocess_mod=None, probe=None, http_fetch=None,
         state_path=None, port_owner=None, starting=None, port_probe=None) -> int:
    """Assembly only: probe (TCP + HTTP) -> reap stale -> detect -> decide
    -> report -> execute.

    subprocess_mod / probe / http_fetch / state_path / port_owner / starting are
    injectable so tests never touch real processes, sockets or the production
    strike file. `port_owner(port) -> set[int]` scopes HTTP-restart reap to real
    socket owners (S1); None/empty fails closed. `starting` overrides
    detect_starting (S5/T4): inside the grace window the strike is NOT counted
    (a booting gateway may answer 503 legitimately), so grace expiry never
    triggers an instant restart without a fresh observation window."""
    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv
    grace = start_grace_sec()  # load-time fail on a malformed override
    fetch = http_fetch if http_fetch is not None else _http_status
    ports = probe_ports(probe=probe, http_fetch=fetch)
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
    detected = detect_starting(grace_sec=grace, subprocess_mod=subprocess_mod) \
        if starting is None else starting
    # S5: gateway_starting=True (grace window) must NOT accumulate strikes.
    # A freshly spawned gateway legitimately answers 503 while booting; if we
    # counted those, the moment grace expired an instant restart would fire
    # with no fresh observation window. Treat the grace period as healthy for
    # strike purposes (decide() already suppresses the action itself).
    gw_starting = bool(detected["gateway"])

    # Two consecutive HTTP failures are required before a restart: a single
    # timeout during a busy SSE burst must never kill a live gateway.
    # S4: whole RMW is atomic (file lock) across watchdog/manual invocations.
    http_ok = ports.get("gateway_http_ok")
    strike_path = Path(state_path) if state_path is not None else HTTP_STRIKE_FILE
    if http_ok is None:
        http_restart, http_code = False, -1
    else:
        count, http_restart = advance_http_strike(
            strike_path, healthy=bool(http_ok) or gw_starting)
        http_code = 0 if not http_ok else 1

    decisions = decide(ports["gateway"], ports["sidecar"],
                       gateway_starting=gw_starting,
                       sidecar_starting=bool(detected["sidecar"]),
                       gateway_http_ok=(False if http_restart else None))
    print("watchdog dry_run=%d gw_listen=%d sc_listen=%d gw_starting=%d sc_starting=%d "
          "gw_http_ok=%d"
          % (int(dry_run), int(ports["gateway"]), int(ports["sidecar"]),
             int(gw_starting), int(bool(detected["sidecar"])), http_code))
    # One structured line per run -- including decision=none runs and
    # --dry-run -- so a silent run always leaves a probe/decision trace.
    log("probe gw_listen=%d sc_listen=%d gw_starting=%d sc_starting=%d decision=%s "
        "dry_run=%d gw_http_ok=%d"
        % (int(ports["gateway"]), int(ports["sidecar"]),
           int(gw_starting), int(bool(detected["sidecar"])),
           ",".join(d.action for d in decisions) or "none", int(dry_run), http_code))
    if not decisions:
        print("decision=none (healthy or startup guarded)")

    # A wedged gateway still owns port 8900 and the log handle: collect ITS
    # OWN process tree so execute() reaps it before spawning the replacement.
    # S1: scope by real socket owner, NOT by CommandLine needle -- a sibling
    # healthy instance on another port matches the same needle and must live.
    # Fail closed: no owner -> no reap (never fall back to a broad needle kill).
    restart_cands: list[StaleCandidate] = []
    if any(d.action == "restart_gateway_http_unhealthy" for d in decisions):
        owner_fn = port_owner if port_owner is not None else port_owner_pids
        owners = set(owner_fn(GW_PORT) or ())
        restart_cands = [StaleCandidate(pid, GW_PORT) for pid in sorted(owners)]
    execute(decisions, dry_run=dry_run, subprocess_mod=subprocess_mod,
            stale_candidates=restart_cands,
            http_probe=(lambda p: http_healthy(p, fetch=fetch))
            if http_ok is not None else None,
            port_probe=port_probe,
            sleep_fn=time.sleep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
