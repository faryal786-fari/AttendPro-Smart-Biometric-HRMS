# Run this ONCE as Administrator to register:
#   1. Daily backup task (2:00 AM)
#   2. PM2 auto-start on Windows login/reboot
#
# Right-click PowerShell -> "Run as Administrator" then:
#   powershell -ExecutionPolicy Bypass -File C:\AttendPro\setup-backup-task.ps1

# --- 1. Daily Backup Task ---
$action  = New-ScheduledTaskAction -Execute "powershell.exe" `
           -Argument "-NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File C:\AttendPro\backup.ps1"
$trigger = New-ScheduledTaskTrigger -Daily -At "02:00AM"
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
            -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "AttendPro Daily Backup" -Action $action -Trigger $trigger `
    -Settings $settings -RunLevel Highest -Force
Write-Host "Backup task registered — runs daily at 2:00 AM"
Write-Host "  Backups: C:\AttendPro\data\backups\"

# --- 2. PM2 Auto-Start on Windows Login ---
$pm2Action   = New-ScheduledTaskAction -Execute "cmd.exe" `
               -Argument '/c "pm2 resurrect & pm2 start C:\AttendPro\ecosystem.config.js & pm2 save"'
$pm2Trigger  = New-ScheduledTaskTrigger -AtLogOn
$pm2Settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName "AttendPro PM2 AutoStart" -Action $pm2Action -Trigger $pm2Trigger `
    -Settings $pm2Settings -RunLevel Highest -Force
Write-Host "PM2 auto-start registered — runs on every Windows login"
Write-Host ""
Write-Host "Setup complete. AttendPro will start automatically after every reboot."
