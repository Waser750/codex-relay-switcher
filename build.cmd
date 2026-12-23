@echo off
setlocal
python.exe -I -B -X utf8 "%~dp0tools\build.py"
set "result=%errorlevel%"
pause
exit /b %result%
