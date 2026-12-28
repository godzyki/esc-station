#!/usr/bin/env python3
"""
Достаёт .bin прошивок из Qt-ресурса VESC Tool (.rcc).

Использование:
    pip install PySide6
    python extract_fw.py res_fw_6.05.rcc [выходная_папка] [фильтр]
    пример: python extract_fw.py res_fw_6.05.rcc fw 75_300_R2

Результат: fw\\<плата>\\VESC_default_no_hw_limits.bin и т.п.
"""
import os
import sys

from PySide6.QtCore import QCoreApplication, QDirIterator, QFile, QIODevice, QResource


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    rcc = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else "fw"
    flt = sys.argv[3].lower() if len(sys.argv) > 3 else ""
    _app = QCoreApplication([])
    if not QResource.registerResource(rcc):
        sys.exit(f"Не удалось открыть {rcc}")
    it = QDirIterator(":/", QDirIterator.Subdirectories)
    n = 0
    seen = []
    while it.hasNext():
        path = it.next()
        seen.append(path)
        if not path.lower().endswith(".bin") or flt not in path.lower():
            continue
        f = QFile(path)
        if not f.open(QIODevice.ReadOnly):
            continue
        data = bytes(f.readAll())
        f.close()
        dst = os.path.join(out, path.lstrip(":/").replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as fo:
            fo.write(data)
        print(f"{len(data):>8} байт  {dst}")
        n += 1
    print(f"Извлечено файлов: {n}")
    if n == 0:
        print("Подходящих .bin нет. Содержимое .rcc (первые 80 путей):")
        for x in seen[:80]:
            print("  ", x)


if __name__ == "__main__":
    main()
