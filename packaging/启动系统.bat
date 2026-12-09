@echo off
chcp 65001 >nul 2>&1
title 业务高效运转系统 v17.8.14.1
set "CUR=%~dp0"

:: 防止在压缩包预览里直接运行
set "INZIP=NO"
if not "%CUR:.zip\=%"=="%CUR%" set "INZIP=YES"
if "%INZIP%"=="YES" (
    cls
    echo ============================================================
    echo   [重要] 你正在压缩包里面直接运行！
    echo.
    echo   1. 关闭本窗口
    echo   2. 右键点击 zip 文件，选择「全部解压」
    echo   3. 打开解压后的文件夹
    echo   4. 双击里面的「启动系统.bat」
    echo ============================================================
    echo.
    pause
    exit /b 1
)

:: 兼容“解压后又套了一层同名文件夹”的情况，自动下钻一层
if not exist "%CUR%app\app.py" (
    for /d %%D in ("%CUR%业务系统v*-含演示数据") do (
        if exist "%%D\app\app.py" set "CUR=%%D\"
    )
)

cd /d "%CUR%app"

if not exist "%CUR%python\python.exe" (
    echo [错误] 未找到 python\python.exe，请完整解压 zip 后再运行。
    echo 当前目录：%CUR%
    pause
    exit /b 1
)
if not exist "%CUR%app\start_console.py" (
    echo [错误] 未找到 app\start_console.py，文件可能没有解压完整。
    echo 当前目录：%CUR%
    pause
    exit /b 1
)

echo ============================================================
echo   业务高效运转系统 v17.8.14.1
echo   正在启动：http://127.0.0.1:5000
echo   默认账号：admin / admin123（首次登录后请改密）
echo   关闭本窗口即停止系统
echo ============================================================
echo.
"%~dp0python\python.exe" -u start_console.py
echo.
echo 系统已停止。若未正常打开，请查看 app\启动日志.txt
pause
