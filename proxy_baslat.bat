@echo off
chcp 65001 >nul
title Giz Ev Proxy Baslat
cd /d "%~dp0"
schtasks /Run /TN "GizHomeProxy" >nul 2>&1
if %errorlevel%==0 (
    echo GizHomeProxy arka planda baslatildi.
) else (
    start "" pythonw.exe "%~dp0home_proxy.py"
    echo Native ev proxy arka planda baslatildi.
)
timeout /t 2 /nobreak >nul
powershell -NoProfile -Command "$c = Get-NetTCPConnection -LocalPort 18888 -State Listen -ErrorAction SilentlyContinue; if ($c) { Write-Host 'OK: Proxy 127.0.0.1:18888 uzerinde aktif.' -ForegroundColor Green } else { Write-Host 'UYARI: Proxy portu dinlemiyor, proxy_native\proxy.log dosyasina bakin.' -ForegroundColor Yellow }"
pause
