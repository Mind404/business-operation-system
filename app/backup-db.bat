@echo off
chcp 65001 >nul
title Backup Database (main + plugin DBs)
set "CUR=%~dp0"
set "PYTHONIOENCODING=utf-8"
echo [备份] 主库 + 全部插件独立库（app\data\*.db）...
if not exist "%CUR%..\python\python.exe" (
    echo [ERROR] python runtime not found.
    pause
    exit /b 1
)
if not exist "%CUR%business.db" (
    echo [ERROR] app\business.db not found. Start the system once first.
    pause
    exit /b 1
)
cd /d "%CUR%"
"%CUR%..\python\python.exe" -c "import sys; sys.path.insert(0,'.'); import app; ok,msg,_=app.perform_backup('手动'); print(('OK: ' if ok else 'FAIL: ')+msg)"
echo.
pause
