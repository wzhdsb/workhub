@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === WorkHub 一键安装与启动向导 ===

where python >nul 2>nul
if %errorlevel%==0 (
  set PY_CMD=python
) else (
  set PY_CMD=py -3
)

echo [1/4] 同步 Git 子模块 (TaskMirror)...
where git >nul 2>nul
if %errorlevel%==0 (
  if not exist "%~dp0modules\taskmirror\backend\app\main.py" (
    git submodule update --init --recursive
  )
)

echo [2/4] 安装 WorkHub 运行依赖...
%PY_CMD% -m pip install -r "%~dp0requirements.txt"
if exist "%~dp0modules\taskmirror\backend\requirements.txt" (
  echo [3/4] 安装内置 TaskMirror 子模块依赖...
  %PY_CMD% -m pip install -r "%~dp0modules\taskmirror\backend\requirements.txt"
)

echo [4/4] 启动 WorkHub 桌面系统...
call "%~dp0工作台.bat"
echo 安装并启动完成！
