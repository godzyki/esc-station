@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Сборка esc_station.exe ===
pip install pyinstaller pyserial heatshrink2 || goto err
python -m PyInstaller --noconfirm --clean --onefile --name esc_station ^
  --add-data "station_ui.html;." ^
  --hidden-import serial.tools.list_ports_windows ^
  --collect-all heatshrink2 ^
  esc_station.py || goto err
echo.
echo Готово: dist\esc_station.exe
echo Положите рядом с ним: vesc_tool_6.05.exe (+ его dll/res рядом, если есть),
echo VESC_default_no_hw_limits.bin, app_min.xml, motor_general_1kvt_min.xml
pause
exit /b 0
:err
echo ОШИБКА сборки
pause
exit /b 1
