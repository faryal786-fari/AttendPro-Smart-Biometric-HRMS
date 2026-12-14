@echo off
:: AttendPro Auto-Start Setup
:: Run this ONCE as Administrator to set up auto-start on Windows boot
:: and daily backup via Task Scheduler

echo.
echo  ============================================
echo   AttendPro - Setup Auto-Start
echo   Run as Administrator!
echo  ============================================
echo.

:: ---- 1. Boot startup task ----
echo [1/2] Creating boot startup task...
schtasks /delete /tn "AttendPro_Boot" /f >nul 2>&1
schtasks /create ^
  /tn "AttendPro_Boot" ^
  /tr "\"C:\AttendPro\start-attendpro.bat\"" ^
  /sc ONSTART ^
  /ru "SYSTEM" ^
  /rl HIGHEST ^
  /f

if %errorlevel%==0 (
  echo   Boot task created OK
) else (
  echo   Boot task FAILED - are you running as Administrator?
)

:: ---- 2. Daily backup task (every day at 11 PM) ----
echo.
echo [2/2] Creating daily backup task (11:00 PM)...
schtasks /delete /tn "AttendPro_Backup" /f >nul 2>&1
schtasks /create ^
  /tn "AttendPro_Backup" ^
  /tr "\"C:\AttendPro\backup-attendpro.bat\"" ^
  /sc DAILY ^
  /st 23:00 ^
  /ru "SYSTEM" ^
  /rl HIGHEST ^
  /f

if %errorlevel%==0 (
  echo   Backup task created OK
) else (
  echo   Backup task FAILED
)

echo.
echo  ============================================
echo   Setup complete!
echo   AttendPro will now start automatically
echo   when Windows boots.
echo   Daily backup runs at 11:00 PM.
echo  ============================================
echo.
pause
