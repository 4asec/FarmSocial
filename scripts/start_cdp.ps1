param(
    [string]$ProfileName = "chrome_cdp_01",
    [int]$Port = 9222
)

$ErrorActionPreference = "Stop"

# Cari Google Chrome sistem (tanpa Playwright)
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

# Cek apakah port CDP sudah dipakai agar tidak membuka duplikat proses
$portInUse = $false
try {
    $listening = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($listening) {
        $portInUse = $true
    }
} catch {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        $portInUse = $async.AsyncWaitHandle.WaitOne(300, $false) -and $client.Connected
    } catch {
        $portInUse = $false
    } finally {
        $client.Close()
    }
}

$cdpUrl = "http://127.0.0.1:$Port"
$profileDir = "D:\ASA-AI\farm-agent\profiles\$ProfileName"

if ($portInUse) {
    Write-Host "[INFO] Port $Port sudah aktif (kemungkinan Chrome CDP sudah berjalan). Tidak membuka proses duplikat." -ForegroundColor Yellow
} else {
    if (-not (Test-Path $profileDir)) {
        New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
    }

    $chromeArgs = @(
        "--remote-debugging-port=$Port",
        "--user-data-dir=`"$profileDir`"",
        "--no-first-run",
        "--no-default-browser-check",
        "https://pr.social/login",
        "https://www.instagram.com/"
    )

    Write-Host "[INFO] Meluncurkan Google Chrome murni (tanpa Playwright)..." -ForegroundColor Cyan
    Write-Host "       Binary  : $chromeExe"
    Write-Host "       Profil  : $profileDir"
    Write-Host "       CDP URL : $cdpUrl"
    Start-Process -FilePath $chromeExe -ArgumentList $chromeArgs
    Start-Sleep -Seconds 1
}

Write-Host ""
Write-Host "Langkah berikutnya di terminal PowerShell Anda:" -ForegroundColor Green
Write-Host "  `$env:CHROME_CDP_URL=`"$cdpUrl`""
Write-Host "  python -m core.cli login acc_01"
Write-Host "  python -m core.cli start --dry-run --ignore-active-hours"
