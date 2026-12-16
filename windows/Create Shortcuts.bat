@echo off
rem Adds "Lorekeeper" shortcuts to your Desktop and Start menu (no admin rights needed).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\create-shortcuts.ps1"
pause
