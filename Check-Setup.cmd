@echo off
setlocal
cd /d "%~dp0"
wsl.exe --exec python3 -B -m paperdesk.check
if errorlevel 1 echo See README.md or docs\paperdesk.md for setup instructions.
pause
