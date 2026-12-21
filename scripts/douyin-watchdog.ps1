# scripts/douyin-watchdog.ps1 - backend + driver health watchdog (2026-12-21).
# Extends the 2026-12-12 backend watchdog: also detects the recurring
# playwright driver-death state ("Connection closed while reading from the
# driver" on /api/liked/account) which self-heals only via backend restart.
# Scheduled every 5 minutes via schtasks.
$ErrorActionPreference = "SilentlyContinue"
$logFile = "D:\code\myweb\douyin\scripts\watchdog.log"
$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

function Log($msg) { "[$stamp] $msg" | Add-Content -Path $logFile -Encoding UTF8 }

# ---- 1. backend health ----
$Health = $null
try {
    $Health = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8000/api/health" -TimeoutSec 5
} catch {}
if (-not ($Health -and $Health.StatusCode -eq 200)) {
    Log "backend down, running start-douyin.ps1"
    & "D:\code\myweb\douyin\scripts\restart.ps1" >> $logFile 2>&1
    Start-Sleep -Seconds 3
    Log "backend restart issued"
    exit 0
}

# ---- 2. driver-death detection (2026-12-21) ----
# The playwright node driver inside the backend dies intermittently; the
# liked probe then reports the driver error on every call until restart.
try {
    $r = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8000/api/liked/account?probe=0" -TimeoutSec 30
    $json = $r.Content | ConvertFrom-Json
    if ($json.error -and ($json.error -match "driver" -or $json.error -match "驱动异常")) {
        # persist consecutive-failure count in a state file
        $stateFile = "D:\code\myweb\douyin\scripts\watchdog_driver_state.txt"
        $count = 0
        if (Test-Path $stateFile) { $count = [int](Get-Content $stateFile -Raw) }
        $count++
        Set-Content -Path $stateFile -Value $count -Encoding UTF8
        Log "driver error detected (consecutive=$count)"
        if ($count -ge 2) {
            Log "driver death persisted - restarting backend"
            & "D:\code\myweb\douyin\scripts\restart.ps1" >> $logFile 2>&1
            Set-Content -Path $stateFile -Value 0 -Encoding UTF8
            Log "backend restart issued for driver recovery"
        }
    } else {
        $stateFile = "D:\code\myweb\douyin\scripts\watchdog_driver_state.txt"
        if (Test-Path $stateFile) { Set-Content -Path $stateFile -Value 0 -Encoding UTF8 }
    }
} catch {
    # probe endpoint itself failing - likely transient, next run re-checks
}
