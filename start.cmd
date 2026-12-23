@echo off
setlocal
python.exe -I -B -X utf8 "%~dp0src\launch.py" --start
set "result=%errorlevel%"
if not "%result%"=="0" pause
exit /b %result%
