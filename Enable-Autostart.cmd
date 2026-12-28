@echo off
setlocal
cd /d "%~dp0"
echo This adds PaperDesk to the current user's Windows sign-in startup.
echo It does not enable paid reading or public posting by itself.
choice /M "Enable auto-start at sign-in"
if errorlevel 2 exit /b 0
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $file=Join-Path ([Environment]::GetFolderPath('Startup')) 'SIA PaperDesk.lnk'; if(Test-Path -LiteralPath $file){throw 'Shortcut already exists; not overwritten.'}; $lnk=(New-Object -ComObject WScript.Shell).CreateShortcut($file); $lnk.TargetPath=Join-Path (Get-Location).Path 'paperdesk\background.cmd'; $lnk.WorkingDirectory=(Get-Location).Path; $lnk.WindowStyle=7; $lnk.Save(); Write-Host $file"
pause
