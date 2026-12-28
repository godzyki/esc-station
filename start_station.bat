@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === РЕАЛЬНИЙ РЕЖИМ (із залізом). Для демо: start_station_demo.bat ===
python esc_station.py %*
pause
