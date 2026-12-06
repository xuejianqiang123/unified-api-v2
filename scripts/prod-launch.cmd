@echo off
REM prod-launch.cmd - 8900 production gateway launcher (single entry).
REM Called by the watchdog and by the S4ProdGateway3 task. It sets the WB2A_*
REM switches and runs the gateway in the foreground; the watchdog detaches it.
REM Relocatable: repo root is the parent of this script's directory.
REM NOTE: keep this file pure ASCII (cmd.exe parses .cmd as ANSI/GBK).
cd /d "%~dp0.."
REM Launch banner must never abort the script: if the log is held by a hung
REM previous instance, the >> redirect fails and cmd.exe would kill the whole
REM line (python never started -> watchdog "ok" but nothing listening). Fall
REM back to NUL so the gateway always launches.
echo [stage4-launch] %date% %time% >> ".design\stage4_prod_server.out.log" || echo [stage4-launch] banner-log-locked > nul
set WB2A_PROD=1
set WB2A_PROD_GO=1
set WB2A_RELAY_WRITER=python
REM Gateway output goes to a temp file appended AFTER the run, never by a
REM >> redirect on this line: a contended log must not block the launch.
"trae\.venv\Scripts\python.exe" -m python_migration.unified_api.prod_server > ".design\stage4_prod_server.last.out" 2> ".design\stage4_prod_server.last.err"
type ".design\stage4_prod_server.last.out" >> ".design\stage4_prod_server.out.log" 2> nul
type ".design\stage4_prod_server.last.err" >> ".design\stage4_prod_server.err.log" 2> nul
