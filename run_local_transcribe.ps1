# Local Auto-Transcribe Runner (Residential IP - No YouTube Cookies Required)
# Scheduled via Windows Task Scheduler (Task Name: AssabiqoonAutoTranscribe)

$ErrorActionPreference = "Continue"
$RepoDir = "C:\Users\hp\Documents\GitHub\youtube-search"
$PythonExe = "C:\Users\hp\AppData\Local\Python\pythoncore-3.14-64\python.exe"
$CacheDir = Join-Path $RepoDir "backend\cache"
$LogFile = Join-Path $CacheDir "local_transcribe.log"
$LockFile = Join-Path $CacheDir "local_transcribe.lock"
$LimitPerRun = 40

New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null

# Rotate log if > 2MB
if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 2MB)) {
    Move-Item -Force $LogFile "$LogFile.old"
}

function Write-Log($msg) {
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    "[$ts] $msg" | Out-File -FilePath $LogFile -Append -Encoding utf8
}

# Prevent overlapping runs via PID lockfile
if (Test-Path $LockFile) {
    $oldPid = (Get-Content $LockFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        Write-Log "Another instance is already running (PID=$oldPid). Skipping this trigger."
        exit 0
    }
}

$PID | Out-File -FilePath $LockFile -Encoding ascii

try {
    Set-Location $RepoDir
    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"

    Write-Log "=== Starting local auto-transcribe (limit=$LimitPerRun, no-cookies) ==="
    & $PythonExe -u "generate_ai_cc_dashboard.py" --limit $LimitPerRun --no-cookies *>> $LogFile
    $exitCode = $LASTEXITCODE
    Write-Log "=== Finished with exit code $exitCode ==="
}
catch {
    Write-Log "ERROR: $($_.Exception.Message)"
}
finally {
    if (Test-Path $LockFile) {
        Remove-Item -Force $LockFile -ErrorAction SilentlyContinue
    }
}
