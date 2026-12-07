# AttendPro Auto-Backup Script
# Backs up SQLite database to C:\AttendPro\data\backups\
# Keeps last 30 daily backups + weekly backups for 3 months
# Schedule: Run via Windows Task Scheduler every day at 2:00 AM

$DB_PATH    = "C:\AttendPro\data\attendance.sqlite3"
$BACKUP_DIR = "C:\AttendPro\data\backups"
$LOG_FILE   = "C:\AttendPro\data\logs\backup.log"

function Log($msg) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    "$ts  $msg" | Tee-Object -FilePath $LOG_FILE -Append
}

if (!(Test-Path $BACKUP_DIR)) { New-Item -ItemType Directory -Path $BACKUP_DIR -Force | Out-Null }

if (!(Test-Path $DB_PATH)) {
    Log "SKIP: Database not found at $DB_PATH"
    exit 0
}

$stamp      = Get-Date -Format "yyyy-MM-dd_HH-mm"
$dayOfWeek  = (Get-Date).DayOfWeek

# Daily backup
$daily = Join-Path $BACKUP_DIR "daily_$stamp.sqlite3"
Copy-Item $DB_PATH $daily -Force
$size = [math]::Round((Get-Item $daily).Length / 1MB, 2)
Log "Backup created: $daily  ($size MB)"

# Weekly backup (every Sunday)
if ($dayOfWeek -eq 'Sunday') {
    $weekly = Join-Path $BACKUP_DIR "weekly_$stamp.sqlite3"
    Copy-Item $DB_PATH $weekly -Force
    Log "Weekly backup: $weekly"
}

# Prune: keep last 30 daily backups
$dailies = Get-ChildItem $BACKUP_DIR -Filter "daily_*.sqlite3" | Sort-Object LastWriteTime -Descending
if ($dailies.Count -gt 30) {
    $dailies | Select-Object -Skip 30 | ForEach-Object {
        Remove-Item $_.FullName -Force
        Log "Pruned old daily: $($_.Name)"
    }
}

# Prune: keep last 12 weekly backups
$weeklies = Get-ChildItem $BACKUP_DIR -Filter "weekly_*.sqlite3" | Sort-Object LastWriteTime -Descending
if ($weeklies.Count -gt 12) {
    $weeklies | Select-Object -Skip 12 | ForEach-Object {
        Remove-Item $_.FullName -Force
        Log "Pruned old weekly: $($_.Name)"
    }
}

Log "Backup complete."
