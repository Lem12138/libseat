@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在安装「每天 20:55 自动抢座」的计划任务…
echo 如果提示"拒绝访问"，请右键这个文件 -> 以管理员身份运行
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "deploy\install_task.ps1"
echo.
pause >nul
