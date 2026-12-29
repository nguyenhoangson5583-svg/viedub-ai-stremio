@echo off
chcp 65001 >nul
title VieDub AI v6.0 — Multi-Core PC Server + Cloudflare HTTPS Tunnel
cd /d "%~dp0"

set "PORT=7000"
set "USE_RANGE_ACCEL=1"
set "MAX_HLS_SESSIONS=3"
set "PYTHON=%CD%\.venv\Scripts\python.exe"
set "CF_EXE=%CD%\bin\cloudflared.exe"

if not exist "%PYTHON%" (
    echo [!] Khong tim thay .venv\Scripts\python.exe. Hay chay run.bat truoc de cai moi truong.
    pause
    exit /b 1
)

if not exist "bin" mkdir bin
if not exist "%CF_EXE%" (
    echo [*] Dang tai Cloudflare Tunnel chinh chu (mien phi, khong can tai khoan)...
    powershell -NoProfile -Command "Invoke-WebRequest -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile '%CF_EXE%'"
    if errorlevel 1 (
        echo [!] Khong tai duoc cloudflared.exe. Vui long kiem tra mang Internet.
        pause
        exit /b 1
    )
)

echo [*] Dang khoi dong VieDub AI v6.0 (da nhan CPU, nhanh gap 80x Render Free)...
start "VieDub AI Server" cmd /c "set PORT=7000&& set USE_RANGE_ACCEL=1&& set MAX_HLS_SESSIONS=3&& ""%PYTHON%"" -m uvicorn app.stremio_addon:app --host 127.0.0.1 --port 7000"

timeout /t 3 /nobreak >nul
echo.
echo ===========================================================================
echo  Hay sao chep dong URL https://xxxx.trycloudflare.com ben duoi!
echo  - Mo tren trinh duyet TV LG / dien thoai: https://xxxx.trycloudflare.com/tv
echo  - Cai vao Stremio: https://xxxx.trycloudflare.com/configure
echo ===========================================================================
echo.
"%CF_EXE%" tunnel --url http://127.0.0.1:7000
pause
