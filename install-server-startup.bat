@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" -Mode Server -InstallStartup
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
