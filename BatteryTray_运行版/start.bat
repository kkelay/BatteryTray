@echo off
cd /d "%~dp0"
if exist "BatteryTray.exe" (
  start "" "BatteryTray.exe"
  exit /b
)
echo BatteryTray.exe not found. Please rebuild it with PyInstaller first.
pause
