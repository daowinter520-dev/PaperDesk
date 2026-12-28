@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo This only disables sign-in startup for this copy of PaperDesk.
echo The current service and tasks will keep running.
choice /M "Disable auto-start at sign-in"
if not "%errorlevel%"=="1" exit /b 0
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $file=Join-Path ([Environment]::GetFolderPath('Startup')) 'SIA PaperDesk.lnk'; if(!(Test-Path -LiteralPath $file)){Write-Host 'Auto-start is already disabled.';exit 0}; $item=Get-Item -LiteralPath $file -Force; if($item.Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Unexpected shortcut; not changed.'}; $lnk=(New-Object -ComObject WScript.Shell).CreateShortcut($file); $dir=(Get-Location).Path; if($lnk.TargetPath -ne (Join-Path $dir 'paperdesk\background.cmd') -or $lnk.WorkingDirectory -ne $dir -or $lnk.Arguments){throw 'Not the shortcut of this folder; not changed.'}; $backup=Join-Path $env:LOCALAPPDATA 'PaperDesk\Startup-backups'; [IO.Directory]::CreateDirectory($backup) | Out-Null; $dest=Join-Path $backup ([guid]::NewGuid().ToString()+'.lnk.disabled'); [IO.File]::Move($file,$dest); Write-Host 'Auto-start disabled. Shortcut preserved at' $dest"
set "rc=%errorlevel%"
pause
exit /b %rc%
