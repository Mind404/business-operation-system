@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "python\python.exe" (
  echo 缺少 python 运行环境，请确认压缩包完整解压。
  pause
  exit /b 1
)
start "" "python\pythonw.exe" "server.py"
exit /b 0
