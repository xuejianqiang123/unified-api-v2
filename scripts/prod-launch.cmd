@echo off
REM prod-launch.cmd - 8900 production gateway launcher (single entry).
REM Called by the watchdog and by the S4ProdGateway3 task. It sets the WB2A_*
REM switches and runs the gateway in the foreground; the watchdog detaches it.
REM Relocatable: repo root is the parent of this script's directory.
REM NOTE: keep this file pure ASCII (cmd.exe parses .cmd as ANSI/GBK).
cd /d "%~dp0.."
echo [stage4-launch] %date% %time% >> ".design\stage4_prod_server.out.log"
set WB2A_PROD=1
set WB2A_PROD_GO=1
set WB2A_RELAY_WRITER=python
"trae\.venv\Scripts\python.exe" -m python_migration.unified_api.prod_server >> ".design\stage4_prod_server.out.log" 2>> ".design\stage4_prod_server.err.log"
