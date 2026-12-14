@echo off
title AttendPro Server
echo.
echo  ============================================
echo   AttendPro - Starting Services
echo  ============================================
echo.

cd /d C:\AttendPro

echo [1/3] Starting PM2 services...
pm2 start C:\AttendPro\ecosystem.config.js

echo.
echo [2/3] Saving PM2 state...
pm2 save

echo.
echo [3/3] Services started!
echo.
echo  Backend  : http://192.168.10.19:8000
echo  ADMS     : port 8080 (device push receiver)
echo  Login    : http://192.168.10.19:8000
echo.
pm2 status
echo.
echo Press any key to close this window...
pause > nul
