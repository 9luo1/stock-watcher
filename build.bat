@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [A股看盘] 正在安装 PyInstaller...
.venv\Scripts\python.exe -m pip install pyinstaller -q
echo [A股看盘] 开始打包（首次约3-8分钟）...
.venv\Scripts\python.exe -m PyInstaller build.spec --noconfirm
if exist dist\StockWatcher.exe (
  echo.
  echo [A股看盘] 打包完成：dist\StockWatcher.exe
  echo 双击即用，无需安装 Python。
) else (
  echo [A股看盘] 打包失败，请查看上方错误信息。
)
pause
