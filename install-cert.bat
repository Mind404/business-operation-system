@echo off
chcp 65001 >nul 2>&1
title Install HTTPS Certificate
echo Installing local HTTPS certificate...
echo.
certutil -addstore -f Root "%~dp0app\cert\server.crt"
echo.
echo Done. You can now use HTTPS mode.
pause
