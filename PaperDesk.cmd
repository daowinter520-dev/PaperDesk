@echo off
setlocal
cd /d "%~dp0"
where wsl.exe >nul 2>&1
if errorlevel 1 goto fail
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $dir=(Get-Location).Path; $wsl=Join-Path $env:SystemRoot 'System32\wsl.exe'; $p=Start-Process -FilePath $wsl -WorkingDirectory $dir -ArgumentList '--exec python3 -B -m paperdesk' -WindowStyle Hidden -PassThru; for($i=0;$i -lt 30;$i++){Start-Sleep -Seconds 1; $url=(& $wsl --exec python3 -B -m paperdesk --link); if ($LASTEXITCODE -eq 0 -and $url -match '^http://127\.0\.0\.1:8768/#[0-9a-f]{64}$'){if($env:PAPERDESK_BACKGROUND -ne '1'){Start-Process -FilePath $url};exit 0}; if($p.HasExited -and $i -gt 4){break}};exit 1"
if not errorlevel 1 exit /b 0
:fail
echo Failed to start. Check WSL Ubuntu, Python 3.10+, and port 8768.
echo See: docs\paperdesk.md
if not "%PAPERDESK_BACKGROUND%"=="1" pause
exit /b 1
