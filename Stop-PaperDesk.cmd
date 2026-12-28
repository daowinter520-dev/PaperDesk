@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo Stop PaperDesk? Scheduled reading and delivery will pause. Data is kept.
choice /M "Stop the service when idle (busy requests are refused)"
if not "%errorlevel%"=="1" exit /b 0
wsl.exe --exec python3 -B -m paperdesk --stop
if errorlevel 1 goto fail
echo PaperDesk is stopped. Double-click PaperDesk.cmd to resume.
pause
exit /b 0
:fail
echo Stop not confirmed. Check for running tasks and try again later.
pause
exit /b 1
