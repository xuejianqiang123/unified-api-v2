# Guard for BrowserOnly sidecar (8909), called every minute by
# python_migration\unified_api\watchdog.py. Keep this file pure ASCII
# (powershell.exe parses no-BOM scripts in the system ANSI codepage).
$ErrorActionPreference = 'Stop'

$here = Split-Path -Parent $MyInvocation.MyCommand.Path

# Port already listening: healthy, nothing to do.
$conn = Get-NetTCPConnection -LocalPort 8909 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($conn) { exit 0 }

# A node server.js may be mid-startup (page pool is lazy, but the HTTP listener
# comes up in well under a second). Starting a second one would fight for 8909.
$node = Get-CimInstance Win32_Process -Filter "name='node.exe'" |
    Where-Object { $_.CommandLine -like '*server.js*' } |
    Select-Object -First 1
if ($node) { exit 0 }

# Hidden launch: WScript.Shell.Run with window style 0. No console window,
# no taskbar button; the Edge windows are handled by hide-taskbar.ps1.
$vbs = Join-Path $here 'start-hidden.vbs'
& wscript.exe $vbs

$line = '[{0}] watchdog: 8909 not listening, starting sidecar' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
Add-Content -Path (Join-Path $here 'sidecar.err.log') -Value $line
