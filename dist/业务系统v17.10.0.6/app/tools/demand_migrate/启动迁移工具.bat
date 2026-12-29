@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 需求历史迁移工具

set "LOG=%~dp0启动日志.txt"

if exist "%~dp0python\python.exe" (
  "%~dp0python\python.exe" -u "%~dp0migrate_app.py" > "%LOG%" 2>&1
  set "CODE=%errorlevel%"
  goto finished
)

where python >nul 2>nul
if %errorlevel%==0 (
  python -u "%~dp0migrate_app.py" > "%LOG%" 2>&1
  set "CODE=%errorlevel%"
  goto finished
)

echo 没有找到 Python 运行环境。
echo 本工具应自带 python\python.exe；如果被删掉了，请重新解压完整压缩包。
pause
exit /b 1

:finished
echo.
echo 工具已退出，退出码 %CODE%。
echo 启动日志：%LOG%
echo 如果启动失败，请把 启动日志.txt 发我。
pause
