@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Збірка esc_station.exe ===
pip install pyinstaller pyserial heatshrink2 || goto err
python build.py %1 || goto err
echo.
echo Готово: dist\esc_station.exe  (прошивка, XML та інтерфейс вбудовані)
echo Поруч з exe покладіть лише vesc_tool_7.00.exe.
pause
exit /b 0
:err
echo ПОМИЛКА збірки
pause
exit /b 1
