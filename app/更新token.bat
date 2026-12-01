@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo  更新登录状态（token 过期时用这个）
echo  会打开浏览器，你登录一次，剩下的程序自动完成。
echo ============================================================
echo.
python grab_token_from_edge.py --open --follow --upload --restart
echo.
pause >nul
