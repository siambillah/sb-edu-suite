@echo off
title SB Result App — Standalone Windows Builder
echo ============================================================
echo   Building Standalone Offline Windows App (SB_Result_App.exe)
echo ============================================================

python -c "import PyInstaller" 2>nul
if errorlevel 1 (
    echo Installing PyInstaller...
    pip install pyinstaller
)

echo Cleaning previous build...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo Running PyInstaller...
pyinstaller --noconfirm --clean sb_result_app.spec
if errorlevel 1 (
    echo BUILD FAILED!
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   BUILD SUCCESSFUL!
echo   Output folder: dist\SB_Result_App\SB_Result_App.exe
echo   To create a 1-click installer, compile:
echo   installer\SB_Result_App.iss with Inno Setup.
echo ============================================================
pause
