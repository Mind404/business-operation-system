@echo off
chcp 65001 >nul
title 业务高效运转系统 v17.9.47.0
cd /d "%~dp0app"
if not exist "%~dp0python\python.exe" (
    echo [错误] 未找到 python\python.exe，请完整解压 zip 后再运行。
    pause
    exit /b 1
)
echo ============================================================
echo   业务高效运转系统 v17.9.47.0
echo   正在启动：http://127.0.0.1:5000
echo   默认账号：admin / admin123（首次登录后请改密）
echo   关闭本窗口即停止系统
echo ============================================================
"%~dp0python\python.exe" app.py
echo.
echo 系统已停止。
pause
