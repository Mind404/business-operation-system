@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 自动识别平台根目录：工具放在根目录、或放在 app\tools\demand_migrate 都能启动。
set "ROOT=%~dp0.."
if exist "%~dp0..\app\business.db" goto found
set "ROOT=%~dp0..\.."
if exist "%~dp0..\..\app\business.db" goto found
set "ROOT=%~dp0..\..\.."
if exist "%~dp0..\..\..\app\business.db" goto found

echo 没有找到平台根目录。
echo 请把本工具文件夹放在平台根目录下（与 app、python 文件夹同级），再双击启动。
pause
exit /b 1

:found
set "DEMAND_MIGRATE_PLATFORM_ROOT=%ROOT%"

if exist "%ROOT%\python\python.exe" (
  start "" "%ROOT%\python\python.exe" "%~dp0migrate_app.py"
  exit /b 0
)

where python >nul 2>nul
if %errorlevel%==0 (
  start "" python "%~dp0migrate_app.py"
  exit /b 0
)

echo 没有找到 Python 运行环境。
echo 平台目录下应有 python\python.exe，或系统已安装 python 命令。
pause
exit /b 1
