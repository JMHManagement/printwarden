@echo off
rem Double-click to install PrintWarden (or run it again to update). Add -Uninstall to remove it.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
echo.
pause
