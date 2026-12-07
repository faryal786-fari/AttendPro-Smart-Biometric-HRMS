@echo off
REM AttendPro - Start all services
REM Called by Windows Task Scheduler on login/boot

cd /d C:\AttendPro
pm2 resurrect
pm2 start C:\AttendPro\ecosystem.config.js
pm2 save
