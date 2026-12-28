@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo Restarting PaperDesk. Active tasks will not be interrupted.
wsl.exe --exec python3 -B -m paperdesk --restart
if "%errorlevel%"=="3" goto start
if errorlevel 1 goto fail
:start
call "%~dp0PaperDesk.cmd"
exit /b %errorlevel%
:fail
echo Restart not confirmed. Check for running tasks and try again later.
pause
exit /b 1
