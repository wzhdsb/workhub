@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw "%~dp0desktop_switch.py" --off
  exit /b 0
)
where python >nul 2>nul
if %errorlevel%==0 (
  start "" python "%~dp0desktop_switch.py" --off
  exit /b 0
)
py -3 "%~dp0desktop_switch.py" --off
