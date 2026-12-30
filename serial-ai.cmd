@echo off
setlocal
set "PYTHONUTF8=1"
"%~dp0python\Scripts\python.exe" -E -X utf8 -B "%~dp0serial_ai.py" %*
exit /b %ERRORLEVEL%
