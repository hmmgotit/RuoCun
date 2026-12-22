@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
"%~dp0runtime\python.exe" -I -X utf8 "%~dp0portable.py" terminal
set "result=%ERRORLEVEL%"
if not "%result%"=="0" pause
exit /b %result%
