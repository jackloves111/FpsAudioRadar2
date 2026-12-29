@echo off
setlocal EnableExtensions
chcp 65001 >nul
title FPS Audio Radar - Build EXE
cd /d "%~dp0"

echo ============================================
echo   FPS Audio Radar - Build EXE
echo ============================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Run the Python version / 启动.bat once first.
    pause
    exit /b 1
)

rem PyQt5/PyInstaller has trouble with non-ASCII paths (e.g. Chinese folder names).
rem Map the repository root to a free ASCII drive letter for the build.
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
for %%I in ("%~dp0.") do set "LEAF=%%~nxI"
set "SUBST_DRIVE="
for %%D in (X Y Z W V U T S R Q P O N M L K J I H G) do (
    if not defined SUBST_DRIVE if not exist %%D:\ set "SUBST_DRIVE=%%D:"
)
if defined SUBST_DRIVE (
    subst %SUBST_DRIVE% "%ROOT%"
    if errorlevel 1 set "SUBST_DRIVE="
)
if defined SUBST_DRIVE (
    set "BUILD_DIR=%SUBST_DRIVE%\%LEAF%\"
) else (
    set "BUILD_DIR=%~dp0"
)
pushd "%BUILD_DIR%"

.venv\Scripts\python.exe -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [1/3] Installing PyInstaller into .venv...
    .venv\Scripts\python.exe -m pip install pyinstaller
    if errorlevel 1 goto :fail
)

if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist "FPS_Audio_Radar.spec" del /q "FPS_Audio_Radar.spec"

echo [2/3] Building single-file EXE ^(may take 1-2 minutes^)...
echo.
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --windowed --name FPS_Audio_Radar --hidden-import=pyaudiowpatch --collect-submodules=pyaudiowpatch --add-data "data;data" --hidden-import=hrtf_localizer fps_audio_radar.py
set "BUILD_RESULT=%ERRORLEVEL%"
popd
if defined SUBST_DRIVE subst %SUBST_DRIVE% /D >nul 2>&1

if not "%BUILD_RESULT%"=="0" goto :fail
if not exist "%~dp0dist\FPS_Audio_Radar.exe" goto :fail

echo [3/3] Copying EXE to repository root...
copy /y "%~dp0dist\FPS_Audio_Radar.exe" "%~dp0..\FPS_Audio_Radar.exe" >nul
if errorlevel 1 goto :fail

echo.
echo ============================================
echo   Build complete!
echo   EXE: %~dp0..\FPS_Audio_Radar.exe
echo ============================================
echo.
pause
exit /b 0

:fail
if defined SUBST_DRIVE subst %SUBST_DRIVE% /D >nul 2>&1
echo.
echo [ERROR] FPS Audio Radar build failed.
echo See messages above for details.
pause
exit /b 1
