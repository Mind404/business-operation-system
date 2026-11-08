@echo off
chcp 65001 >nul
title Database Backup
setlocal
set "APP_DIR=%~dp0"
set "PYTHONIOENCODING=utf-8"
if not exist "%APP_DIR%..\python\python.exe" (
    echo [ERROR] python runtime not found.
    pause
    exit /b 1
)
if not exist "%APP_DIR%business.db" (
    echo [ERROR] Database file not found: %APP_DIR%business.db
    pause
    exit /b 1
)
cd /d "%APP_DIR%"
"%APP_DIR%..\python\python.exe" -c "import sys; sys.path.insert(0,'.'); import app; ok,msg,_=app.perform_backup('手动'); print(('OK: ' if ok else 'FAIL: ')+msg)"
echo.
pause
endlocal
