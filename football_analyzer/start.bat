@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在啟動 Football Quant Analyzer Web Dashboard...
python server.py --port 8765
pause
