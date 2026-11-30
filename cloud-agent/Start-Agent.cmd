@echo off
setlocal
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if exist "%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe" set "PS=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
if /i "%~1"=="-Check" goto check
if not "%~1"=="" exit /b 2
"%PS%" -NoLogo -NoProfile -Sta -File "%~dp0Start-Agent.ps1"
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" pause
exit /b %RESULT%

:check
"%PS%" -NoLogo -NoProfile -Sta -File "%~dp0Start-Agent.ps1" -Check
exit /b %ERRORLEVEL%
