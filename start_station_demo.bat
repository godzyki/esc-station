@echo off
chcp 65001 >nul
cd /d "%~dp0"
python esc_station.py --demo
pause
