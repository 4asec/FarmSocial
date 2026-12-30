param(
    [int]$Port = 9222,
    [switch]$Hide = $false,
    [switch]$Show = $false,
    [int]$X = 100,
    [int]$Y = 100,
    [int]$Width = 1280,
    [int]$Height = 800
)

$ErrorActionPreference = "Stop"

if (-not ("FarmAgentWin32" -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class FarmAgentWin32 {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    public static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    public static extern int GetWindowTextLength(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool ShowWindowAsync(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    public const int SW_HIDE = 0;
    public const int SW_SHOW = 5;
    public const int SW_RESTORE = 9;
    public const uint SWP_NOZORDER = 0x0004;

    public static List<IntPtr> FindChromeWindowsByPids(HashSet<uint> targetPids) {
        var result = new List<IntPtr>();
        EnumWindows((hWnd, lParam) => {
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (!targetPids.Contains(pid)) {
                return true;
            }
            var sb = new StringBuilder(256);
            GetClassName(hWnd, sb, sb.Capacity);
            if (sb.ToString() == "Chrome_WidgetWin_1" && GetWindowTextLength(hWnd) > 0) {
                result.Add(hWnd);
            }
            return true;
        }, IntPtr.Zero);
        return result;
    }
}
"@
}

# Temukan PID proses Chrome yang membuka port CDP ini
$targetPids = New-Object 'System.Collections.Generic.HashSet[uint32]'
try {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        if ($c.OwningProcess -gt 0) {
            [void]$targetPids.Add([uint32]$c.OwningProcess)
        }
    }
} catch {}

# Fallback: cari dari command line --remote-debugging-port=$Port
if ($targetPids.Count -eq 0) {
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq "chrome.exe" -and $_.CommandLine -match "--remote-debugging-port=$Port\b" -and $_.CommandLine -notmatch "--type="
    }
    foreach ($p in $procs) {
        [void]$targetPids.Add([uint32]$p.ProcessId)
    }
}

if ($targetPids.Count -eq 0) {
    Write-Warning "Tidak ada proses Chrome CDP ditemukan pada port $Port."
    exit 1
}

$hwnds = [FarmAgentWin32]::FindChromeWindowsByPids($targetPids)
if ($hwnds.Count -eq 0) {
    Write-Warning "Tidak ada jendela Chrome_WidgetWin_1 ditemukan untuk port $Port (PID: $($targetPids -join ', '))."
    exit 1
}

if ($Hide -and -not $Show) {
    foreach ($h in $hwnds) {
        [void][FarmAgentWin32]::ShowWindowAsync($h, [FarmAgentWin32]::SW_HIDE)
    }
    Write-Host "[OK] Disembunyikan (SW_HIDE: window + taskbar + Alt+Tab) $($hwnds.Count) jendela Chrome CDP port $Port." -ForegroundColor Green
} else {
    foreach ($h in $hwnds) {
        [void][FarmAgentWin32]::ShowWindowAsync($h, [FarmAgentWin32]::SW_RESTORE)
        [void][FarmAgentWin32]::ShowWindowAsync($h, [FarmAgentWin32]::SW_SHOW)
        [void][FarmAgentWin32]::SetWindowPos($h, [IntPtr]::Zero, $X, $Y, $Width, $Height, [FarmAgentWin32]::SWP_NOZORDER)
        [void][FarmAgentWin32]::SetForegroundWindow($h)
    }
    Write-Host "[OK] Dimunculkan di ($X,$Y) $($Width)x$($Height) — $($hwnds.Count) jendela Chrome CDP port $Port." -ForegroundColor Cyan
}
