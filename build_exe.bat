@echo off
chcp 65001 >nul
cd /d "%~dp0"
pip install pyinstaller -r requirements.txt || goto err
python build.py || goto err
echo.
echo Готово: dist\esc_station.exe
echo Рядом с ним нужна папка "VESC Tool" с vesc_tool_7.00.exe.
echo Папки Firmware и Presets программа создаст сама, если их нет.
pause
exit /b 0
:err
echo ОШИБКА сборки
pause
exit /b 1
