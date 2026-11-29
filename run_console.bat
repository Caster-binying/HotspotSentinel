@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 热点哨兵正在启动……
echo 启动后会打开历史主窗口，新闻提醒会自动弹出。
echo 可最小化本窗口；关闭本窗口将退出热点哨兵。
python app.py --window
if errorlevel 1 pause
