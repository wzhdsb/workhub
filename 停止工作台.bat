@echo off
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 (
  python "%~dp0server.py" --stop
) else (
  py -3 "%~dp0server.py" --stop
)
