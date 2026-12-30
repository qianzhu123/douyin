# scripts/douyin-watchdog.ps1 - backend + CDP chrome + driver health watchdog
# (2026-12-21, extended 2026-12-23). New: the real root cause of the recurring
# driver-death was the headless CDP chrome (port 9222) being DOWN while the
# backend was healthy - restart.ps1 never relaunches it, so backend restarts
# could not fix the "Connection closed while reading from the driver" errors.
# Now: probe 9222 first, relaunch chrome via start-douyin.ps1's Ensure-CdpChrome
# equivalent, then do backend/driver checks as before.
$ErrorActionPreference = "SilentlyContinue"
$logFile = "D:\code\myweb\douyin\scripts\watchdog.log"
$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

function Log($msg) { "[$stamp] $msg" | Add-Content -Path $logFile -Encoding UTF8 }

# ---- 0. CDP chrome health (2026-12-23) ----
# The logged-in headless chrome on 9222 is a dependency of liked probing and
# the downloader. It dies independently of the backend; restart.ps1 does NOT
# bring it back. Relaunch it directly when /json/version stops answering.
$CdpUrl = "http://127.0.0.1:9222"
$CdpAlive = $false
try {
    $r = Invoke-WebRequest -UseBasicParsing -Uri "$CdpUrl/json/version" -TimeoutSec 3
    $CdpAlive = ($r.StatusCode -eq 200)
} catch {}
if (-not $CdpAlive) {
    Log "CDP chrome down on 9222 - relaunching (headless, login profile)"
    $proj = "D:\code\myweb\douyin"
    $profile = Join-Path $proj "external\douyin-user-search\douyin_profile"
    $chrome = "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"
    if (-not (Test-Path -LiteralPath $chrome)) {
        $chrome = "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
    }
    # clear stale Singleton locks so a crashed chrome can relaunch
    if (Test-Path -LiteralPath $profile) {
        Get-ChildItem -LiteralPath $profile -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like 'Singleton*' } |
            ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue }
    }
    if (Test-Path -LiteralPath $chrome) {
        Start-Process -FilePath $chrome -WindowStyle Hidden -ArgumentList @(
            "--headless=new", "--remote-debugging-port=9222",
            "--user-data-dir=$profile", "--no-first-run",
            "--no-default-browser-check", "--disable-gpu",
            "--disable-features=AutomationControlled",
            "--window-size=1280,800", "https://www.douyin.com"
        ) | Out-Null
        $deadline = (Get-Date).AddSeconds(20)
        while ((Get-Date) -lt $deadline) {
            try {
                $r2 = Invoke-WebRequest -UseBasicParsing -Uri "$CdpUrl/json/version" -TimeoutSec 2
                if ($r2.StatusCode -eq 200) { $CdpAlive = $true; break }
            } catch {}
            Start-Sleep -Milliseconds 500
        }
        if ($CdpAlive) { Log "CDP chrome relaunched OK on 9222" }
        else { Log "CDP chrome relaunch FAILED (chrome missing or port blocked)" }
    } else {
        Log "chrome.exe not found - cannot relaunch CDP chrome"
    }
}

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
        if (Test-Path $stateFile) {
            $raw = (Get-Content $stateFile -Raw) -replace "\uFEFF", ""
            try { $count = [int]($raw.Trim()) } catch { $count = 0 }
        }
        Log "debug: raw=[$raw] parsed=$count"
        $count++
        [IO.File]::WriteAllText($stateFile, "$count", (New-Object System.Text.UTF8Encoding($false)))
        Log "driver error detected (consecutive=$count)"
        if ($count -ge 2) {
            Log "driver death persisted - restarting backend"
            & "D:\code\myweb\douyin\scripts\restart.ps1" >> $logFile 2>&1
            [IO.File]::WriteAllText($stateFile, "0", (New-Object System.Text.UTF8Encoding($false)))
            Log "backend restart issued for driver recovery"
        }
    } else {
        $stateFile = "D:\code\myweb\douyin\scripts\watchdog_driver_state.txt"
        if (Test-Path $stateFile) { [IO.File]::WriteAllText($stateFile, "0", (New-Object System.Text.UTF8Encoding($false))) }
    }
} catch {
    # probe endpoint itself failing - likely transient, next run re-checks
}

# ---- 2b. liked fetch-state driver check (2026-12-30) ----
# The account probe above now uses the cookie fallback and can no longer
# see driver deaths. The real signal: /api/liked/fetch-state error field
# (set by the fetch worker when the playwright driver dies mid-fetch).
# Two consecutive driver errors -> restart the backend (fresh driver env).
try {
    $r2 = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8000/api/liked/fetch-state" -TimeoutSec 10
    $fs = $r2.Content | ConvertFrom-Json
    $fsErr = [string]$fs.error
    if ($fsErr -match "driver") {
        $stateFile2 = "D:\code\myweb\douyin\scripts\watchdog_fetchstate_state.txt"
        $count2 = 0
        if (Test-Path $stateFile2) {
            $raw2 = (Get-Content $stateFile2 -Raw) -replace "\uFEFF", ""
            try { $count2 = [int]($raw2.Trim()) } catch { $count2 = 0 }
        }
        $count2++
        [IO.File]::WriteAllText($stateFile2, "$count2", (New-Object System.Text.UTF8Encoding($false)))
        Log "fetch-state driver error (consecutive=$count2)"
        if ($count2 -ge 2) {
            Log "fetch-state driver death persisted - restarting backend"
            & "D:\code\myweb\douyin\scripts\restart.ps1" >> $logFile 2>&1
            [IO.File]::WriteAllText($stateFile2, "0", (New-Object System.Text.UTF8Encoding($false)))
            Log "backend restart issued for fetch-state driver recovery"

# ---- 2c. live-monitor room resolve driver check (2026-12-30) ----
# The monitor's room resolve also spawns playwright drivers; when the
# backend driver env degrades, rooms accumulate resolve_fails. Any room
# with resolve_fails >= 3 counts as a strike; two consecutive strikes ->
# restart the backend.
try {
    $r3 = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8000/api/live-monitor/status" -TimeoutSec 10
    $lm = $r3.Content | ConvertFrom-Json
    $maxFails = 0
    foreach ($room in $lm.rooms) {
        if ($room.resolve_fails -gt $maxFails) { $maxFails = $room.resolve_fails }
    }
    if ($maxFails -ge 3) {
        $stateFile3 = "D:\code\myweb\douyin\scripts\watchdog_monitor_state.txt"
        $count3 = 0
        if (Test-Path $stateFile3) {
            $raw3 = (Get-Content $stateFile3 -Raw) -replace "\uFEFF", ""
            try { $count3 = [int]($raw3.Trim()) } catch { $count3 = 0 }
        }
        $count3++
        [IO.File]::WriteAllText($stateFile3, "$count3", (New-Object System.Text.UTF8Encoding($false)))
        Log "monitor resolve_fails=$maxFails (consecutive=$count3)"
        if ($count3 -ge 2) {
            Log "monitor driver death persisted - restarting backend"
            & "D:\code\myweb\douyin\scripts\restart.ps1" >> $logFile 2>&1
            [IO.File]::WriteAllText($stateFile3, "0", (New-Object System.Text.UTF8Encoding($false)))
            Log "backend restart issued for monitor driver recovery"
        }
    } else {
        $stateFile3 = "D:\code\myweb\douyin\scripts\watchdog_monitor_state.txt"
        if (Test-Path $stateFile3) { [IO.File]::WriteAllText($stateFile3, "0", (New-Object System.Text.UTF8Encoding($false))) }
    }
} catch {
    # monitor status unreachable - next run re-checks
}        }
    } else {
        $stateFile2 = "D:\code\myweb\douyin\scripts\watchdog_fetchstate_state.txt"
        if (Test-Path $stateFile2) { [IO.File]::WriteAllText($stateFile2, "0", (New-Object System.Text.UTF8Encoding($false))) }
    }
} catch {
    # fetch-state unreachable - next run re-checks
}
