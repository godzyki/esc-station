"""Збірка esc_station.exe (PyInstaller). Використовується build_exe.bat і GitHub Actions.
Версія береться з аргументу або змінної ESC_VERSION (напр. v1.2.0); без неї — dev."""
import os
import subprocess
import sys

here = os.path.dirname(os.path.abspath(__file__))
os.chdir(here)
version = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("ESC_VERSION", "dev")).strip() or "dev"
with open("_version.py", "w", encoding="utf-8") as f:
    f.write(f'VERSION = "{version}"\n')
sep = os.pathsep
cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--name", "esc_station",
       "--add-data", f"station_ui.html{sep}.",
       "--add-data", f"app_min.xml{sep}.",
       "--add-data", f"motor_general_1kvt_min.xml{sep}.",
       "--add-data", f"firmware{sep}firmware",
       "--hidden-import", "serial.tools.list_ports_windows",
       "--collect-all", "heatshrink2",
       "esc_station.py"]
print("Version:", version)
sys.exit(subprocess.call(cmd))
