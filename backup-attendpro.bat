@echo off
:: AttendPro Daily Backup Script
:: 1) Copies attendance.sqlite3 to data\backups\ with date+time stamp
:: 2) Creates full Excel backup in exports\backups\

set BACKUP_DIR=C:\AttendPro\data\backups
set DB_SRC=C:\AttendPro\data\attendance.sqlite3

:: Create backup folder if missing
if not exist "%BACKUP_DIR%" mkdir "%BACKUP_DIR%"

:: Build filename with date+time
for /f "tokens=1-3 delims=/" %%a in ('date /t') do set d=%%c-%%b-%%a
for /f "tokens=1-2 delims=: " %%a in ('time /t') do set t=%%a%%b
set STAMP=%d%_%t%

set DEST=%BACKUP_DIR%\attendance_%STAMP%.sqlite3

:: Copy DB
copy /y "%DB_SRC%" "%DEST%" >nul 2>&1
if %errorlevel%==0 (
  echo [%date% %time%] Backup OK: %DEST% >> C:\AttendPro\data\logs\backup.log
) else (
  echo [%date% %time%] Backup FAILED >> C:\AttendPro\data\logs\backup.log
)

:: Keep only last 30 SQLite backups
set count=0
for /f "delims=" %%f in ('dir /b /o-d "%BACKUP_DIR%\attendance_*.sqlite3" 2^>nul') do (
  set /a count+=1
  if !count! gtr 30 del "%BACKUP_DIR%\%%f" >nul 2>&1
)

:: Excel full backup
echo [%date% %time%] Starting Excel backup... >> C:\AttendPro\data\logs\backup.log
python -I C:\AttendPro\full_backup.py >> C:\AttendPro\data\logs\backup.log 2>&1
if %errorlevel%==0 (
  echo [%date% %time%] Excel backup OK >> C:\AttendPro\data\logs\backup.log
) else (
  echo [%date% %time%] Excel backup FAILED >> C:\AttendPro\data\logs\backup.log
)
