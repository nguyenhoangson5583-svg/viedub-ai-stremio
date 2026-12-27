@echo off
chcp 65001 >nul
title VieDub AI - Stremio Thuyet Minh Tieng Viet
cd /d "%~dp0"

echo ============================================================
echo   Khoi dong VieDub AI (Stremio webOS Thuyet Minh Tieng Viet)
echo ============================================================

if not exist ".venv" (
    echo [1/3] Dang tao moi truong Python...
    python -m venv .venv
)

call .venv\Scripts\activate.bat
echo [2/3] Dang kiem tra thu vien...
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt

echo [3/3] Dang mo trang cau hinh http://127.0.0.1:7000/configure ...
start "" http://127.0.0.1:7000/configure
python main.py
pause
