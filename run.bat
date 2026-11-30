@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [A股看盘] 正在检查运行环境...
if not exist .venv (
  echo [A股看盘] 首次运行，正在创建虚拟环境并安装依赖（约1-3分钟）...
  python -m venv .venv
  .venv\Scripts\python.exe -m pip install --upgrade pip -q
  .venv\Scripts\python.exe -m pip install -r requirements.txt -q
)
echo [A股看盘] 正在启动桌面窗口...
.venv\Scripts\python.exe launcher.py
if errorlevel 1 (
  echo.
  echo [A股看盘] 启动失败，请查看 log.txt
  pause
)
