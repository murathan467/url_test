@echo off
chcp 65001 >nul
title Giz Ev Proxy Durdur
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*home_proxy.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host ('Durduruldu PID: ' + $_.ProcessId) }"
echo Native ev proxy durduruldu.
pause
