@echo off
chcp 65001 >nul
rem Double-click to start Redis, PostgreSQL, Web adapter, and Feishu gateway.
rem Router is started on demand by the gateway.
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-all.ps1"
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%EXITCODE%"=="0" echo [start-all] FAILED, exit=%EXITCODE%
pause
exit /b %EXITCODE%
