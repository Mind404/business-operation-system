@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 完全独立：优先用本工具自带的 python，不需要平台目录，也不需要系统 Python。
if exist "%~dp0python\python.exe" (
  start "" "%~dp0python\python.exe" "%~dp0migrate_app.py"
  exit /b 0
)

where python >nul 2>nul
if %errorlevel%==0 (
  start "" python "%~dp0migrate_app.py"
  exit /b 0
)

echo 没有找到 Python 运行环境。
echo 本工具应自带 python\python.exe；如果被删掉了，请重新解压完整压缩包。
pause
exit /b 1
