@echo off
setlocal
python.exe -I -B -X utf8 "%~dp0src\launch.py" --check
set "result=%errorlevel%"
pause
exit /b %result%
