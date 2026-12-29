"""Збірка dist/esc_station.exe. Використовують build_exe.bat і GitHub Actions. Версія - VERSION в esc_station.py."""
import os
import subprocess
import sys

here = os.path.dirname(os.path.abspath(__file__))
data = []
for src, dst in (("station_ui.html", "."), ("station_logs.html", "."), ("station_load.html", "."), ("station_wiring.js", "."), ("station_board.js", "."),
                 ("Firmware", "Firmware"), ("Presets", "Presets")):
    data += ["--add-data", f"{os.path.join(here, src)}{os.pathsep}{dst}"]
sys.exit(subprocess.call([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--name", "esc_station",
                          "--specpath", "build", *data, "--hidden-import", "serial.tools.list_ports_windows",
                          "--collect-all", "heatshrink2", "esc_station.py"], cwd=here))
