#!/usr/bin/env python3
"""Збірка dist/esc_station_setup_X_Y_Z.exe: остання опублікована станція + усі vesc_tool_X.XX.exe з папки VESC Tool.

python build_setup.py [--tools "папка VESC Tool"] [--exe свій_esc_station.exe]
Лише для власних ПК, на GitHub не викладати (див. station_setup.py)."""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

import updater

here = os.path.dirname(os.path.abspath(__file__))
SOURCE = """VESC Tool: Benjamin Vedder та автори, ліцензія GNU GPL v3.
Офіційний сайт: https://vesc-project.com
Вихідний код: https://github.com/vedderb/vesc_tool (гілки release_7_00, release_6_05)
VESC - зареєстрована торгова марка Benjamin Vedder. Ця копія лише для внутрішнього користування.
"""


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tools", default=os.path.join(here, "dist", "VESC Tool"))
    p.add_argument("--exe")
    a = p.parse_args()
    tools = [n for n in sorted(os.listdir(a.tools)) if n.lower().startswith("vesc_tool_") and n.lower().endswith(".exe")]
    if not tools:
        sys.exit(f"У папці {a.tools} немає vesc_tool_X.XX.exe")
    with tempfile.TemporaryDirectory() as tmp:
        pay = os.path.join(tmp, "payload")
        os.makedirs(os.path.join(pay, "VESC Tool"))
        exe = os.path.join(pay, "esc_station.exe")
        if a.exe:
            shutil.copyfile(a.exe, exe)
        else:
            rel = updater.check("0.0.0")
            if not rel.get("url") or not rel.get("sha_url"):
                sys.exit("Не вдалося отримати останній реліз з GitHub: " + str(rel.get("error") or ""))
            with updater._get(rel["sha_url"]) as r:
                want = r.read(200).decode("ascii").split()[0].lower()
            with updater._get(rel["url"], 60) as r:
                body = r.read()
            if hashlib.sha256(body).hexdigest() != want:
                sys.exit("Контрольна сума esc_station.exe не збіглася")
            with open(exe, "wb") as f:
                f.write(body)
        ver = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        for n in tools:
            shutil.copyfile(os.path.join(a.tools, n), os.path.join(pay, "VESC Tool", n))
        for path, text in ((os.path.join(pay, "version.txt"), ver), (os.path.join(pay, "VESC Tool", "ДЖЕРЕЛО.txt"), SOURCE)):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        name = "esc_station_setup_" + ver.replace(".", "_")
        print("Станція", ver, "+", ", ".join(tools), flush=True)
        return subprocess.call([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--noconsole", "--name", name,
                                "--workpath", os.path.join(tmp, "work"), "--specpath", tmp, "--distpath", os.path.join(here, "dist"),
                                "--add-data", f"{pay}{os.pathsep}payload", os.path.join(here, "station_setup.py")], cwd=here)


if __name__ == "__main__":
    sys.exit(main())
