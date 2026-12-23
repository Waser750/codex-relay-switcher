@echo off
setlocal
python.exe -I -B -X utf8 "%~dp0src\launch.py" --setup
set "result=%errorlevel%"
pause
exit /b %result%
