# deploy.ps1 — unified-api-v2 一键部署（含 vendor 进来的 Trae provider）
#
# 用法：
#   .\deploy.ps1                    # 准备环境并启动（不改计划任务）
#   .\deploy.ps1 -RegisterTasks     # 额外注册/更新两个计划任务（开机自启）
#   .\deploy.ps1 -SkipTrae          # 只编译网关
#   .\deploy.ps1 -MigrateData       # 从旧的 ..\trae2api\data 复制账号与缓存
#
# 设计约束：
#   * 幂等：重复执行不会重复装依赖、不会覆盖已有 data；
#   * 不静默改系统：默认不碰计划任务，必须显式 -RegisterTasks；
#   * 失败即停：$ErrorActionPreference='Stop'，不做"看起来成功"的兜底。

param(
    [switch]$SkipTrae,
    [switch]$RegisterTasks,
    [switch]$MigrateData
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location $root

function Step($n, $msg) { Write-Host "[$n] $msg" -ForegroundColor Cyan }
function Info($msg) { Write-Host "    $msg" -ForegroundColor DarkGray }

# Get-Health 返回 "200" / "503" / "不可达"。
#
# 为什么单列 503：网关的 /healthz 语义是「现在能不能受理请求」，号池为空时
# 返回 503——首次部署还没接账号就是这种状态。旧脚本只认 200，把这种情况
# 报成「不可达」，看起来像启动失败，实际进程活得好好的。
function Get-Health([int]$Port) {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 5
        return [string][int]$r.StatusCode
    } catch {
        $resp = $_.Exception.Response
        if ($resp) { return [string][int]$resp.StatusCode }
        return '不可达'
    }
}

# ---------- 1. 编译网关 ----------
Step '1/4' '编译 unified-api-v2'
if (-not (Get-Command go -ErrorAction SilentlyContinue)) {
    throw '未找到 go，请先安装 Go 1.26+（版本以 go.mod 的 go 指令为准）'
}
# 只编译到 .next.exe。真正的替换必须等进程停掉之后，
# 否则 Windows 会因文件被占用拒绝覆盖（早期版本在这里就失败）。
& go build -trimpath -o unified-api-v2.next.exe ./cmd/server
if ($LASTEXITCODE -ne 0) { throw 'go build 失败' }
Info '已生成 unified-api-v2.next.exe（待停服后替换）'

# ---------- 2. 准备 Trae provider ----------
if (-not $SkipTrae) {
    Step '2/4' '准备 Trae provider（Python venv + 依赖）'
    $traeDir = Join-Path $root 'trae'
    if (-not (Test-Path $traeDir)) { throw "未找到 $traeDir，vendor 目录缺失" }

    $venv = Join-Path $traeDir '.venv'
    if (-not (Test-Path $venv)) {
        $py = (Get-Command python -ErrorAction SilentlyContinue)
        if (-not $py) { throw '未找到 python，请先安装 Python 3.11+' }
        & $py.Source -m venv $venv
        Info "已创建 venv: $venv"
    }
    $vpy = Join-Path $venv 'Scripts\python.exe'
    & $vpy -m pip install -q -U pip
    & $vpy -m pip install -q -r (Join-Path $traeDir 'requirements.txt')
    & $vpy -m pip install -q -r (Join-Path $traeDir 'requirements-native.txt')
    Info 'Trae 依赖已就绪'

    # data 目录：账号、缓存、日志都在这里。
    $newData = Join-Path $traeDir 'data'
    $oldData = Join-Path (Split-Path $root -Parent) 'trae2api\data'
    if (-not (Test-Path $newData)) {
        if ($MigrateData -and (Test-Path $oldData)) {
            Copy-Item $oldData $newData -Recurse -Force
            Info "已从 $oldData 迁移账号与缓存"
        } else {
            New-Item -ItemType Directory -Path $newData -Force | Out-Null
            Info '新建空 data 目录（首次需在面板里登录 Trae 账号）'
        }
    } else {
        Info 'data 目录已存在，保留不动'
    }
} else {
    Step '2/4' '跳过 Trae（-SkipTrae）'
}

# ---------- 2b. 准备 BrowserOnly sidecar（有头隐藏 Edge） ----------
# 仅当运行配置显式 transport=browser 时才需要；默认 http 模式跳过，
# 避免给不需要 BrowserOnly 的部署引入常驻 Edge 进程。
$browserEnabled = $false
$dbCfgPath = Join-Path $root 'doubao2api\config.json'
if (Test-Path $dbCfgPath) {
    try {
        $dbCfg = Get-Content $dbCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($dbCfg.upstream.transport -eq 'browser') { $browserEnabled = $true }
    } catch { Info "doubao config 解析失败，按 http 处理: $_" }
}
if ($browserEnabled) {
    Step '2b' '准备 BrowserOnly 运行时'
    $brDir = Join-Path $root 'browser-runtime'
    if (-not (Test-Path (Join-Path $brDir 'node_modules\playwright-core'))) {
        throw 'browser-runtime 依赖缺失：请在 browser-runtime 目录执行 npm install'
    }
    $edge = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
    if (-not (Test-Path $edge)) { $edge = 'C:\Program Files\Microsoft\Edge\Application\msedge.exe' }
    if (-not (Test-Path $edge)) { throw '未找到系统 Edge，BrowserOnly 无法启动' }
    Info 'playwright-core 与系统 Edge 均已就绪'
} else {
    Info 'BrowserOnly 未启用（transport=http），跳过运行时准备'
}

# ---------- 3. 注册计划任务（可选） ----------
if ($RegisterTasks) {
    Step '3/4' '注册/更新计划任务'
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

    # 沿用现有做法：任务执行「命令行 /c run-*.cmd」，而不是直接跑 exe。
    # 包装脚本负责 cd、环境变量（UPSTREAM_MODE）与日志重定向，绕开它会丢这些。
    $sh = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $gwAction = New-ScheduledTaskAction -Execute $sh `
        -Argument ('/c "' + (Join-Path $root 'run-unified-v2.cmd') + '"') -WorkingDirectory $root
    Register-ScheduledTask -TaskName 'UnifiedAPIV2' -Action $gwAction -Trigger $trigger -Settings $settings -Force | Out-Null
    Info 'UnifiedAPIV2 已注册（经 run-unified-v2.cmd 包装）'

    if (-not $SkipTrae) {
        $traeAction = New-ScheduledTaskAction -Execute $sh `
            -Argument ('/c "' + (Join-Path $root 'trae\run.cmd') + '"') -WorkingDirectory (Join-Path $root 'trae')
        Register-ScheduledTask -TaskName 'Trae2API' -Action $traeAction -Trigger $trigger -Settings $settings -Force | Out-Null
        Info 'Trae2API 已注册（经 trae\run.cmd 包装）'
    }
    if ($browserEnabled) {
        $brAction = New-ScheduledTaskAction -Execute $sh `
            -Argument ('/c "' + (Join-Path $root 'run-browser-runtime.cmd') + '"') -WorkingDirectory $root
        Register-ScheduledTask -TaskName 'BrowserRuntime' -Action $brAction -Trigger $trigger -Settings $settings -Force | Out-Null
        Info 'BrowserRuntime 已注册（经 run-browser-runtime.cmd 包装）'
    }
} else {
    Step '3/4' '跳过计划任务（如需开机自启请加 -RegisterTasks）'
}

# ---------- 4. 启动 ----------
Step '4/4' '启动服务'
function Restart-Task($name, $port) {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    # 按端口精确定位并结束旧进程。早期按进程名匹配（'python'）会误杀本机其它
    # Python 服务，这里改为只处理监听目标端口的那个进程。
    $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) {
        Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
        Info ("已结束端口 $port 上的旧进程 PID $($conn.OwningProcess)")
    }
    # 进程停掉之后才能安全替换 exe。
    if ($port -eq 8900 -and (Test-Path .\unified-api-v2.next.exe)) {
        if (Test-Path .\unified-api-v2.exe) {
            Copy-Item .\unified-api-v2.exe .\unified-api-v2.prev.exe -Force
            Remove-Item .\unified-api-v2.exe -Force
        }
        Move-Item .\unified-api-v2.next.exe .\unified-api-v2.exe -Force
        Info '已替换 unified-api-v2.exe'
    }
    Start-Sleep -Seconds 1
    Start-ScheduledTask -TaskName $name
}

if (Get-ScheduledTask -TaskName 'UnifiedAPIV2' -ErrorAction SilentlyContinue) {
    Restart-Task 'UnifiedAPIV2' 8900
    Start-Sleep -Seconds 5
    $h = Get-Health 8900
    $note = ''
    if ($h -eq '200') { $note = '可服务' }
    elseif ($h -eq '503') { $note = '进程已起，号池暂无可用账号；接账号后转 200' }
    else { $note = '不可达，看 gateway.err.log' }
    Info ("网关 healthz: $h（$note）")
} else {
    Info '未找到 UnifiedAPIV2 计划任务，请手动启动 unified-api-v2.exe'
}

if (-not $SkipTrae -and (Get-ScheduledTask -TaskName 'Trae2API' -ErrorAction SilentlyContinue)) {
    Restart-Task 'Trae2API' 8000
    Start-Sleep -Seconds 8
    $hT = Get-Health 8000
    if ($hT -eq '200') { Info 'Trae healthz: 200' }
    else { Info ("Trae healthz: $hT（看 trae\data\server.err.log）") }
}

if ($browserEnabled) {
    if (Get-ScheduledTask -TaskName 'BrowserRuntime' -ErrorAction SilentlyContinue) {
        Restart-Task 'BrowserRuntime' 8909
        Start-Sleep -Seconds 5
        $hB = Get-Health 8909
        if ($hB -eq '200') { Info 'BrowserRuntime healthz: 200' }
        else { Info ("BrowserRuntime healthz: $hB（看 browser-runtime\sidecar.err.log）") }
    } else {
        Info 'BrowserOnly 已启用但未注册 BrowserRuntime 计划任务；请手动运行 run-browser-runtime.cmd'
    }
}

Write-Host ''
Write-Host '完成。面板: http://127.0.0.1:8900/' -ForegroundColor Green
