param(
    [string]$ProfileName = "chrome_cdp_01",
    [int]$Port = 9222,
    [switch]$Visible = $false,
    [switch]$Setup = $false,
    [switch]$Show = $false,
    [switch]$Hide = $false,
    [switch]$Offscreen = $false
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$showScript = Join-Path $scriptDir "show_cdp.ps1"
$isVisibleMode = $Visible -or $Setup -or $Show

# Cari Google Chrome sistem (tanpa Playwright, tanpa --headless)
$chromeCandidates = @(
    "C:\Program Files\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
)

$chromeExe = $chromeCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $chromeExe) {
    Write-Error "Google Chrome sistem tidak ditemukan di lokasi standar."
    exit 1
}

function Test-PortListening([int]$p) {
    try {
        $listening = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
        if ($listening) { return $true }
    } catch {}
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect("127.0.0.1", $p, $null, $null)
        return ($async.AsyncWaitHandle.WaitOne(300, $false) -and $client.Connected)
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

$cdpUrl = "http://127.0.0.1:$Port"
$profileDir = "D:\ASA-AI\farm-agent\profiles\$ProfileName"
$portInUse = Test-PortListening -p $Port

if ($portInUse) {
    Write-Host "[INFO] Port $Port sudah aktif. Tidak membuka proses Chrome duplikat." -ForegroundColor Yellow
    if ($Show -or $Visible -or $Setup) {
        & $showScript -Port $Port -Show
    } elseif ($Hide -or (-not $Offscreen)) {
        & $showScript -Port $Port -Hide
    }
    exit 0
}

if (-not (Test-Path $profileDir)) {
    New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
}

$chromeArgs = @(
    "--remote-debugging-port=$Port",
    "--user-data-dir=`"$profileDir`"",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows"
)

if ($isVisibleMode) {
    $chromeArgs += "--window-position=100,100"
    $chromeArgs += "--window-size=1280,800"
    $modeLabel = "VISIBLE / SETUP (100,100 1280x800)"
} elseif ($Offscreen) {
    # Fallback bila SW_HIDE mengganggu render/screenshot
    $chromeArgs += "--window-position=-2400,-2400"
    $chromeArgs += "--window-size=1280,800"
    $modeLabel = "OFF-SCREEN FALLBACK (-2400,-2400)"
} else {
    $chromeArgs += "--window-size=1280,800"
    $chromeArgs += "--window-position=100,100"
    $modeLabel = "BACKGROUND HIDDEN (SW_HIDE)"
}

$chromeArgs += @(
    "https://pr.social/tasks?net=instagram",
    "https://www.instagram.com/"
)

Write-Host "[INFO] Meluncurkan Google Chrome murni ($modeLabel)..." -ForegroundColor Cyan
Write-Host "       Binary  : $chromeExe"
Write-Host "       Profil  : $profileDir"
Write-Host "       CDP URL : $cdpUrl"
Start-Process -FilePath $chromeExe -ArgumentList $chromeArgs

# Tunggu port CDP siap (maks ~12 detik)
$ready = $false
for ($i = 0; $i -lt 24; $i++) {
    if (Test-PortListening -p $Port) {
        $ready = $true
        break
    }
    Start-Sleep -Milliseconds 500
}

if (-not $ready) {
    Write-Warning "Port CDP $Port belum merespons setelah 12 detik."
    exit 1
}

if (-not $isVisibleMode -and -not $Offscreen) {
    # Beri jeda singkat supaya jendela Chrome_WidgetWin_1 selesai dibuat sebelum di-SW_HIDE
    Start-Sleep -Seconds 2
    & $showScript -Port $Port -Hide
}

Write-Host ""
Write-Host "Siap digunakan:" -ForegroundColor Green
Write-Host "  CDP URL : $cdpUrl"
Write-Host "  Profil  : $profileDir"
if (-not $isVisibleMode -and -not $Offscreen) {
    Write-Host "  Munculkan lagi bila perlu CAPTCHA: .\scripts\show_cdp.ps1 -Port $Port -Show" -ForegroundColor DarkGray
}
