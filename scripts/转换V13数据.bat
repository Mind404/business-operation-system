@echo off
chcp 65001 >nul
setlocal EnableExtensions
title V13 数据转换（WBS + 用户）
set "ROOT=%~dp0.."
cd /d "%ROOT%"

echo ============================================================
echo   V13 business.db 转换工具（只保留用户 + WBS 计划）
echo ============================================================
echo.
echo 【重要】请先关闭正在运行的新旧业务系统，确认两个窗口都已退出。
echo.
echo 1. 旧版 business.db 一般在：旧包\app\business.db
echo 2. 旧版 WBS 附件一般在：旧包\app\plugins\wbs\uploads
echo    如果旧包没有单独附件目录，可直接回车，让程序自动查找。
echo.

set "OLD_DB="
set "OLD_UP="
set /p OLD_DB=请把旧版 business.db 拖到这里，然后回车：
set OLD_DB=%OLD_DB:"=%
if not exist "%OLD_DB%" (
    echo.
    echo [错误] 找不到文件：%OLD_DB%
    pause
    exit /b 1
)

set /p OLD_UP=请把旧版 WBS 附件目录拖到这里；没有就直接回车：
set OLD_UP=%OLD_UP:"=%

set "NEW_DB=%ROOT%\app\business.db"
set "NEW_UP=%ROOT%\app\plugins\wbs\uploads"
set "CONVERTER=%~dp0convert_v13_wbs_users.py"
set "PY=%ROOT%\python\python.exe"

if not exist "%CONVERTER%" (
    echo [错误] 缺少转换脚本：%CONVERTER%
    pause
    exit /b 1
)
if not exist "%PY%" (
    echo [错误] 缺少便携版 Python：%PY%
    pause
    exit /b 1
)

echo.
echo 正在做只读检查，不会改动任何数据...
echo.
if defined OLD_UP (
    "%PY%" "%CONVERTER%" --source "%OLD_DB%" --target "%NEW_DB%" --attachments "%OLD_UP%" --target-attachments "%NEW_UP%" --dry-run
) else (
    "%PY%" "%CONVERTER%" --source "%OLD_DB%" --target "%NEW_DB%" --target-attachments "%NEW_UP%" --dry-run
)
if errorlevel 1 (
    echo.
    echo [检查未通过] 请根据上面的提示处理，数据没有被改动。
    pause
    exit /b 1
)

echo.
choice /c YN /m "检查通过。是否正式转换并覆盖新包 app\business.db"
if errorlevel 2 (
    echo 已取消，没有改动任何数据。
    pause
    exit /b 0
)

echo.
echo 正在正式转换；如目标已存在，会自动留备份...
echo.
if defined OLD_UP (
    "%PY%" "%CONVERTER%" --source "%OLD_DB%" --target "%NEW_DB%" --attachments "%OLD_UP%" --target-attachments "%NEW_UP%" --force
) else (
    "%PY%" "%CONVERTER%" --source "%OLD_DB%" --target "%NEW_DB%" --target-attachments "%NEW_UP%" --force
)
if errorlevel 1 (
    echo.
    echo [转换失败] 目标库没有被破坏，请查看上面的错误和迁移报告。
    pause
    exit /b 1
)

echo.
echo [完成] 请启动新系统，用旧账号登录，检查“计划管理”和“用户管理”。
echo 迁移报告在同目录，文件名以 business.db.migration_report_ 开头。
pause
