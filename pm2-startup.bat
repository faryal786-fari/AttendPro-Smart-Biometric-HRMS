@echo off
pm2 resurrect
pm2 start C:\AttendPro\ecosystem.config.js
pm2 save
