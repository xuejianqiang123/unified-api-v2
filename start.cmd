@echo off
REM start.cmd - root convenience entry for the 8900 gateway.
REM Delegates to scripts\prod-launch.cmd (the single real launcher).
REM Safe to run repeatedly: if the gateway is already up, it reports and exits.
REM Keep this file pure ASCII (cmd.exe parses .cmd as ANSI/GBK).
curl -s -m 2 http://127.0.0.1:8900/healthz >nul 2>&1
if %errorlevel%==0 (
  echo [start] gateway is already running on 127.0.0.1:8900
  curl -s -m 2 http://127.0.0.1:8900/healthz
  echo(
  echo [start] nothing to do. Panel: http://127.0.0.1:8900/
  exit /b 0
)
echo [start] launching 8900 gateway via scripts\prod-launch.cmd ...
call "%~dp0scripts\prod-launch.cmd"
