@echo off
rem Installs or updates Lorekeeper for this Windows user (no admin rights needed).
rem Stops a running Lorekeeper first, installs to %LOCALAPPDATA%\Programs\Lorekeeper, updates shortcuts, starts it.
if not exist "%~dp0app\install.ps1" (
  echo Please extract the whole zip first ^(right-click it, Extract All^), then run this file from the extracted folder.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\install.ps1" %*
if errorlevel 1 (
  pause
  exit /b 1
)
timeout /t 5 >nul
