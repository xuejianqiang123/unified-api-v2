param(
    [Parameter(Mandatory = $true)]
    [int]$TargetPid,

    # 兜底：TOOLWINDOW 仍残留按钮时，改用了 SW_HIDE（会改变页面 visibilityState）。
    [switch]$ForceHide,

    # 巡检模式：返回「本次实际改动样式的窗口数」而非窗口总数，
    # 便于调用方只在抓到漏网窗口时打印日志。
    [switch]$ReportChanged
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

// explorer 在窗口创建时就决定了任务栏按钮，事后改 WS_EX_TOOLWINDOW 只改属性、
// 不会移除已缓存的按钮。必须用 ITaskbarList::DeleteTab 显式删除。
[ComImport, Guid("56FDF344-FD6D-11d0-958A-006097C9A090")]
public class TaskbarListClass { }

[ComImport, Guid("56FDF342-FD6D-11D0-958A-006097C9A090"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface ITaskbarList
{
    void HrInit();
    void AddTab(IntPtr hwnd);
    void DeleteTab(IntPtr hwnd);
    void ActivateTab(IntPtr hwnd);
    void SetActiveAlt(IntPtr hwnd);
}

public static class TaskbarWindowHider
{
    public static ITaskbarList GetTaskbar() {
        try { var tb = (ITaskbarList)(new TaskbarListClass()); tb.HrInit(); return tb; }
        catch { return null; }
    }
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern int GetWindowLong(IntPtr hWnd, int nIndex);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
'@

$WS_EX_TOOLWINDOW = 0x00000080
$WS_EX_APPWINDOW  = 0x00040000
$GWL_EXSTYLE      = -20
$SW_HIDE          = 0

$script:hiddenCount = 0
$script:changedCount = 0
$script:taskbar = [TaskbarWindowHider]::GetTaskbar()
$callback = [TaskbarWindowHider+EnumWindowsProc] {
    param($hwnd, $lparam)

    [uint32]$ownerPid = 0
    [void][TaskbarWindowHider]::GetWindowThreadProcessId($hwnd, [ref]$ownerPid)
    if ($ownerPid -ne [uint32]$TargetPid) { return $true }

    # 主方案：工具窗口样式不产生任务栏按钮，且窗口仍"可见"，
    # 页面 visibilityState 保持 visible，页面内 fetch 行为不变。
    $style = [TaskbarWindowHider]::GetWindowLong($hwnd, $GWL_EXSTYLE)
    $newStyle = ($style -bor $WS_EX_TOOLWINDOW) -band (-bnot $WS_EX_APPWINDOW)
    if ($newStyle -ne $style) {
        [void][TaskbarWindowHider]::SetWindowLong($hwnd, $GWL_EXSTYLE, $newStyle)
        $script:changedCount++
    }

    # 关键：改样式不足以移除 explorer 已缓存的按钮，必须显式 DeleteTab。
    if ($null -ne $script:taskbar) {
        try { $script:taskbar.DeleteTab($hwnd) } catch { }
    }

    # 兜底仅在上层显式要求时启用（会改变 visibilityState，可能影响字节 JS）。
    if ($ForceHide) {
        [void][TaskbarWindowHider]::ShowWindow($hwnd, $SW_HIDE)
    }

    $script:hiddenCount++
    return $true
}

[void][TaskbarWindowHider]::EnumWindows($callback, [IntPtr]::Zero)
if ($ReportChanged) { Write-Output $script:changedCount } else { Write-Output $script:hiddenCount }
