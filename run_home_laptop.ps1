# Assabiqoon Home Laptop Auto-Worker (Zero-Collision Reverse Mode)
# Runs from OLDEST -> NEWEST so it never collides with Work PC (NEWEST -> OLDEST) or GitHub Actions.
param(
    [int]$EmbedLimit = 80,
    [int]$TranscribeLimit = 40,
    [int]$PolishLimit = 20
)

$ErrorActionPreference = "Continue"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoDir

$LockFile = Join-Path $RepoDir "backend\cache\home_laptop.lock"
$LogFile  = Join-Path $RepoDir "backend\cache\home_laptop.log"
New-Item -ItemType Directory -Force -Path (Split-Path $LockFile) | Out-Null

# Prevent overlapping runs
if (Test-Path $LockFile) {
    $oldPid = Get-Content $LockFile -ErrorAction SilentlyContinue
    if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Already running (PID $oldPid). Skipping." | Out-File -Append -FilePath $LogFile -Encoding utf8
        exit 0
    }
}
$PID | Out-File -FilePath $LockFile -Encoding ascii

# Simple log rotation (> 5 MB)
if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 5MB)) {
    Move-Item -Force $LogFile "$LogFile.old"
}

try {
    "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === HOME LAPTOP RUN STARTED ===" | Out-File -Append -FilePath $LogFile -Encoding utf8

    # Step 1: Free Unlimited Local ONNX BAAI/bge-m3 Vector Embeddings (Reverse Order)
    "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [1/3] Vector Embeddings (bge-m3 --reverse --limit-videos $EmbedLimit)" | Out-File -Append -FilePath $LogFile -Encoding utf8
    python -u generate_embeddings_backfill.py --engine bge-m3 --reverse --limit-videos $EmbedLimit --window-seconds 90 2>&1 | Out-File -Append -FilePath $LogFile -Encoding utf8

    # Step 2: Residential-IP CC Transcription (No Cookies Required, Reverse Order)
    "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [2/3] CC Transcription (--no-cookies --reverse --limit $TranscribeLimit)" | Out-File -Append -FilePath $LogFile -Encoding utf8
    python -u generate_ai_cc_dashboard.py --no-cookies --reverse --limit $TranscribeLimit 2>&1 | Out-File -Append -FilePath $LogFile -Encoding utf8

    # Step 3: Unabridged Book-Draft Polishing (Reverse Order, 3 Parallel Workers)
    "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [3/3] Unabridged Book Polish (--reverse --limit $PolishLimit --workers 3)" | Out-File -Append -FilePath $LogFile -Encoding utf8
    python -u auto_polish_drafts.py --reverse --limit $PolishLimit --workers 3 2>&1 | Out-File -Append -FilePath $LogFile -Encoding utf8

    "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === HOME LAPTOP RUN FINISHED ===" | Out-File -Append -FilePath $LogFile -Encoding utf8
}
finally {
    Remove-Item -Force $LockFile -ErrorAction SilentlyContinue
}
