@echo off
rem Starts Lorekeeper in the background and opens the dashboard.
start "" "%~dp0python\pythonw.exe" "%~dp0app\lorekeeper.py" --app %*
