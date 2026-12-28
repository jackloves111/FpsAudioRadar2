@echo off
setlocal
chcp 65001 >nul

set "APP_DIR=%~dp0FpsAudioRadar-main"
cd /d "%APP_DIR%"
title FPS Audio Radar 2

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "VENV=.venv"
set "VENV_PY=%VENV%\Scripts\python.exe"
set "QT_PLATFORMS=%APP_DIR%\.venv\Lib\site-packages\PyQt5\Qt5\plugins\platforms"

if not exist "%VENV_PY%" (
    echo [Setup] Creating Python virtual environment...
    python -m venv "%VENV%"
    if errorlevel 1 goto :fail
)

if not exist "%QT_PLATFORMS%\qwindows.dll" (
    echo [Setup] Installing dependencies...
    "%VENV_PY%" -m pip install -r requirements.txt
    if errorlevel 1 goto :fail
)

set "QT_QPA_PLATFORM_PLUGIN_PATH=%QT_PLATFORMS%"
echo Starting FPS Audio Radar 2...
"%VENV_PY%" -u -X utf8 fps_audio_radar.py
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo [ERROR] FPS Audio Radar 2 failed to start.
echo See the messages above for details.
pause
exit /b 1
