@echo off
setlocal
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if exist "%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe" set "PS=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
"%PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -Sta -File "%~dp0Start-Agent.ps1" %*
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" if /i not "%~1"=="-Check" pause
exit /b %RESULT%
