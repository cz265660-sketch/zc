@echo off
chcp 65001 >nul
title AMZ Watch 选品监控系统
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_watch.ps1" %*
pause
