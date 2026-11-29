@echo off
REM BrowserOnly sidecar launcher for Task Scheduler.
REM Keep this file pure ASCII: cmd.exe parses .cmd as ANSI (GBK here).
cd /d "%~dp0..\browser-runtime"
node server.js >> sidecar.out.log 2>> sidecar.err.log
