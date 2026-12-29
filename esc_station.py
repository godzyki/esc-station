#!/usr/bin/env python3
"""
Станція прошивки та тесту ESC: 4 комплекта подряд (передний левый/правый, задний левый/правый).

Запуск:   python esc_station.py            (откроется страница в браузере http://127.0.0.1:8765)
Демо:     python esc_station.py --demo     (без железа, для просмотра интерфейса)

Для каждого комплекта программа говорит, какой ESC подключить по USB, проверяет, что он найден,
запускает esc_commission.Runner (прошивка, настройки, детект, тест) и показывает результат.
Итоговая таблица и CSV пишутся в папку отчётов.
"""
import argparse
import csv
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

for _st in (sys.stdout, sys.stderr):  # консоль Windows бывает не UTF-8 и не кириллическая: без этого печать украинского текста роняет станцию
    try:
        _st.reconfigure(errors="replace")
    except Exception:
        pass

import esc_commission as ec
import esc_load
import esc_logs
import updater

VERSION = "1.19.0"  # шапка интерфейса и автообновление; тег релиза на GitHub должен быть таким же: v1.15.5

FROZEN = getattr(sys, "frozen", False)  # запущено как собранный .exe (PyInstaller)
# BASE — папка рядом с exe/скриптом: сюда пишутся настройки и отчёты, отсюда берутся .bin/.xml/VESC Tool
BASE = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
RES = getattr(sys, "_MEIPASS", BASE)  # встроенные ресурсы exe (интерфейс)
# Раскладка папок рядом с программой. Если файла нет в своей папке, он ищется и просто рядом с программой.
CONF_DIR, FW_DIR, PRESET_DIR, VT_DIR = "Conf", "Firmware", "Presets", "VESC Tool"
FILE_DIRS = {"vesc_tool": VT_DIR, "fw": FW_DIR, "mc_xml": PRESET_DIR, "app_xml": PRESET_DIR}
CONFIG_PATH = os.path.join(BASE, CONF_DIR, "station_config.json")
UNITS_PATH = os.path.join(BASE, CONF_DIR, "station_units.json")
UI_PATH = os.path.join(RES, "station_ui.html")
LOGS_UI_PATH = os.path.join(RES, "station_logs.html")
LOAD_UI_PATH = os.path.join(RES, "station_load.html")
WIRING_JS_PATH = os.path.join(RES, "station_wiring.js")
BOARD_JS_PATH = os.path.join(RES, "station_board.js")
SERIES_PATH = os.path.join(BASE, CONF_DIR, "series.json")  # незавершённая серия: удаляется, когда серия закончилась
LOAD_CONFIG_PATH = os.path.join(BASE, CONF_DIR, "load_config.json")

UNITS = [  # порядок обхода
    ("FL", "Передній лівий"),
    ("FR", "Передній правий"),
    ("RL", "Задній лівий"),
    ("RR", "Задній правий"),
]

PLAN = ["Ідентифікація", "Прошивка", "Скидання до дефолту", "Початкові налаштування", "Автовизначення R/L/flux",
        "Таблиця Холла", "Застосунок на час тесту", "Тест зв'язки", "Фінальні налаштування",
        "Повернення застосунку"]

QUICK_PLAN = ["Ідентифікація", "Параметри мотора", "Застосунок на час тесту", "Тест зв'язки", "Повернення застосунку"]

DEFAULT_CONFIG = {
    "vesc_tool": os.path.join(VT_DIR, "vesc_tool_7.00.exe"),
    "fw": os.path.join(FW_DIR, "7_0_75300_R2_VESC_default_no_hw_limits.bin"),
    "mc_xml": os.path.join(PRESET_DIR, "motor_general_1kvt_min.xml"),
    "app_xml": os.path.join(PRESET_DIR, "app_min.xml"),
    "out": "reports",
    "port": "",
    "hw_name": "75_300_R2,Flipsky_75",  # допустимые платы: варианты прошивки одного и того же железа
    "fw_hw_name": "75_300_R2",  # плата после прошивки; эти два поля станция берёт из выбранного .bin
    "fw_version": "7.00",
    "fw_mode": "auto",           # force: всегда шить (бутлоадер + прошивка); auto: только если версия не совпала; skip: не шить
    "flash_bootloader": True,
    "max_power_loss": 20.0,
    "hall_current": 25.0,
    "test_mode": "rpm",
    "test_erpm": "4000,8000,16000",
    "hold": 4.0,
    "test_max_current": 70.0,
    "fet_temp_max": 70.0,
    "vin_min": 41.0,
    "vin_max": 58.4,
}
NEED_UPDATE = "Спочатку оновіть станцію: кнопка «Оновити» на головній сторінці"
UPDATING = "Встановлюється оновлення станції: зачекайте перезапуску"
NUM_KEYS = {"max_power_loss", "hall_current", "hold", "test_max_current", "fet_temp_max", "vin_min", "vin_max"}
BOOL_KEYS = {"flash_bootloader"}


def resolve(path):
    path = (path or "").strip()
    if not path:
        return ""
    return path if os.path.isabs(path) or (len(path) > 1 and path[1] == ":") else os.path.join(BASE, path)


def seed_files():
    """Новый ПК: рядом с exe нет ни прошивок, ни настроек - кладём встроенные. Существующие файлы не трогаем."""
    for sub, ext in ((FW_DIR, ".bin"), (PRESET_DIR, ".xml")):
        src, dst = os.path.join(RES, sub), os.path.join(BASE, sub)
        beside = [n for n in os.listdir(BASE) if n.lower().endswith(ext)]
        if FROZEN and os.path.isdir(src) and not os.path.exists(dst) and not beside:
            try:
                shutil.copytree(src, dst)
            except OSError as e:
                print(f"Не вдалося створити папку {dst}: {e}")


def first_run():
    """Первый запуск: базовые настройки в Conf и пустая папка отчётов, чтобы всё было на месте сразу."""
    try:
        if not os.path.isfile(conf_read_path(CONFIG_PATH)):
            STATION.save_config({})
        os.makedirs(resolve(STATION.cfg["out"]), exist_ok=True)
    except OSError as e:
        print(f"Не вдалося створити папки поруч із програмою: {e}")


def pick_tool():
    """Стандартное окно Windows «Открыть файл». Возвращает путь или "" при отмене."""
    import ctypes
    from ctypes import wintypes as w

    class OFN(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("owner", w.HWND), ("inst", w.HINSTANCE), ("filter", w.LPCWSTR), ("cust", w.LPWSTR), ("ncust", w.DWORD),
                    ("ifilter", w.DWORD), ("file", w.LPWSTR), ("nfile", w.DWORD), ("ftitle", w.LPWSTR), ("nftitle", w.DWORD), ("dir", w.LPCWSTR),
                    ("title", w.LPCWSTR), ("flags", w.DWORD), ("off", w.WORD), ("ext", w.WORD), ("defext", w.LPCWSTR), ("data", w.LPARAM),
                    ("hook", ctypes.c_void_p), ("tmpl", w.LPCWSTR), ("res", ctypes.c_void_p), ("dres", w.DWORD), ("flagsex", w.DWORD)]

    ctypes.windll.ole32.CoInitialize(None)
    try:
        fg = ctypes.windll.user32.GetForegroundWindow
        fg.restype = w.HWND
        buf = ctypes.create_unicode_buffer(2048)
        o = OFN(size=ctypes.sizeof(OFN), owner=fg(), filter="VESC Tool (*.exe)\0*.exe\0", file=ctypes.cast(buf, w.LPWSTR), nfile=2048,
                title="Оберіть файл VESC Tool", flags=0x00081808)  # EXPLORER | FILEMUSTEXIST | PATHMUSTEXIST | NOCHANGEDIR
        ask = ctypes.windll.comdlg32.GetOpenFileNameW
        ask.argtypes = [ctypes.POINTER(OFN)]
        return buf.value if ask(ctypes.byref(o)) else ""
    finally:
        ctypes.windll.ole32.CoUninitialize()


def locate(key, value):
    """Путь из настроек -> где файл лежит на самом деле: как указано, в своей папке, рядом с программой."""
    name = os.path.basename(value.replace("\\", "/"))
    for cand in (value, os.path.join(FILE_DIRS[key], name), name):
        if name and os.path.isfile(resolve(cand)):
            return cand
    return value


def conf_read_path(path):
    """Файл из Conf; если его там ещё нет - старое место рядом с программой."""
    old = os.path.join(BASE, os.path.basename(path))
    return old if not os.path.isfile(path) and os.path.isfile(old) else path


TOOL_DIR = r"c:\vesc_tool_free_windows"  # запасная папка поиска VESC Tool


def tool_version(path):
    """(6, 5) из vesc_tool_6.05.exe; None, если имя нестандартное."""
    m = re.fullmatch(r"vesc_tool_(\d+)\.(\d+)\.exe", os.path.basename(path or "").lower())
    return (int(m[1]), int(m[2])) if m else None


def tool_for(version, current=""):
    """VESC Tool той же версии, что и прошивка; нет такой - ближайшая более новая; нет и её - текущая.
    Программа с нестандартным именем выбрана вручную, её не меняем."""
    if not version or (current and tool_version(current) is None):
        return current
    need = tuple(int(x) for x in version.split("."))
    if tool_version(current) == need and os.path.isfile(resolve(current)):
        return current
    found = {}
    beside = os.path.dirname(current)  # папка, которую указал пользователь: там могут лежать и другие версии
    for folder, prefix in ((resolve(beside), beside), (os.path.join(BASE, VT_DIR), VT_DIR), (BASE, ""), (TOOL_DIR, TOOL_DIR)):
        for n in (os.listdir(folder) if os.path.isdir(folder) else []):
            v = tool_version(n)
            if v and v >= need:
                found.setdefault(v, os.path.join(prefix, n))
    return found[min(found)] if found else current


def vehicle_no(text):
    """Номер борту «S» + 4 цифри або "". Кирилична «С» і малі літери теж приймаються."""
    m = re.fullmatch(r"[SСsс]?(\d{4})", str(text or "").strip(), re.ASCII)
    return "S" + m[1] if m else ""


_FW_CACHE = {}


def fw_info(path):
    """Сведения о .bin с кэшем по дате/размеру (опрашивается интерфейсом каждую секунду). None, если файла нет."""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime, st.st_size)
        if key not in _FW_CACHE:
            _FW_CACHE[key] = ec.fw_file_info(path)
        return _FW_CACHE[key]
    except OSError:
        return None


def list_firmwares(current, tool=""):
    """.bin из папки Firmware (без вложенных), рядом с программой и в fw, без дублей по содержимому; текущий выбор всегда в списке."""
    names = [current] if current else []
    for sub in (FW_DIR, "", "fw"):
        folder = os.path.join(BASE, sub)
        if os.path.isdir(folder):
            names += [os.path.join(sub, n) for n in sorted(os.listdir(folder)) if n.lower().endswith(".bin")]
    out, seen = [], set()
    for n in names:
        info = fw_info(resolve(n))
        if info is None and n != current or info and info["crc"] in seen:
            continue
        if info:
            seen.add(info["crc"])
        out.append(dict(info or {"hw": "", "version": "", "missing": True}, path=n, tool=tool_for(info["version"], tool) if info else tool))
    return sorted(out, key=lambda x: (x["version"], x["hw"]), reverse=True)


def now_s():
    return datetime.now().strftime("%H:%M:%S")


class DemoRunner:
    """Имитация Runner для просмотра интерфейса без железа."""

    def __init__(self, args, code, attempt, on_log, on_step, on_stage, on_progress, cancel):
        self.a, self.code, self.attempt = args, code, attempt
        self.on_log, self.on_step, self.on_stage, self.on_progress, self.cancel = on_log, on_step, on_stage, on_progress, cancel
        self.steps, self.dev = [], {}

    def _step(self, name, status, detail=""):
        rec = {"step": name, "status": status, "detail": detail}
        self.steps.append(rec)
        self.on_log(f"[{status:4}] {name}: {detail}")
        self.on_step(dict(rec))

    def run(self):
        fail_here = self.code == "RR" and self.attempt == 1
        major, minor = (int(x) for x in self.a.fw_version.split("."))
        self.dev = {"uuid": f"4200350000000000{self.code}", "hw": self.a.fw_hw_name, "major": major, "minor": minor}
        for name in (QUICK_PLAN if self.a.quick else PLAN):
            if self.cancel.is_set():
                self._step("Зупинено оператором", "FAIL", "серію перервано")
                return False
            self.on_stage(name)
            if name == "Прошивка":
                for pct in (20, 60, 100):
                    self.on_progress(f"завантаження прошивки {pct}%")
                    time.sleep(0.5)
                self.on_progress("")
                if getattr(self.a, "fw", None):
                    self._step(name, "PASS", f"бутлоадер + прошивка {self.a.fw_version} (демо)")
                else:
                    self._step(name, "SKIP", f"версія вже {self.a.fw_version}")
                continue
            time.sleep(1.0)
            if name == "Автовизначення R/L/flux":
                self.dev["motor"] = {"R_ohm": 0.0304, "L_H": 72.3e-6, "lambda_Wb": 0.011648}
                self._step(name, "PASS", "R=30.4 мОм, L=72.3 мкГн, flux=11.648 мВб")
            elif name == "Таблиця Холла":
                self.dev["hall_gaps_deg"] = [52, 52, 59, 59, 68, 68]
                self._step(name, "PASS", "[255, 32, 94, 61, 165, 3, 127, 255]; проміжки, град: [52, 52, 59, 59, 68, 68]")
            elif name == "Тест зв'язки":
                if fail_here:
                    self._step(name, "FAIL", "ціль 16000 ерпм не досягнуто: 10310; ціль -16000 ерпм не досягнуто: -10310")
                    return False
                ts = []
                for t, v, im, ia, ii, iia in ((4000, 3993, 3.1, 0.9, 0.4, 0.1), (-4000, -3993, 3.0, 0.9, 0.4, 0.1),
                                              (8000, 7992, 4.2, 1.3, 0.8, 0.2), (-8000, -7996, 4.4, 1.3, 0.8, 0.2),
                                              (16000, 16000, 6.8, 2.6, 1.9, 0.5), (-16000, -16000, 7.0, 2.6, 1.9, 0.5)):
                    ts.append({"target": f"{t:+d} ерпм", "erpm": v, "rpm": round(v / 4), "i_motor_max": im,
                               "i_motor_avg": ia, "i_in_max": ii, "i_in_avg": iia})
                self.dev["test_steps"] = ts
                self._step(name, "PASS", "; ".join(f"{x['target']}→{x['erpm']} ({x['rpm']} об/хв), I мотора макс/сер "
                                                   f"{x['i_motor_max']}/{x['i_motor_avg']} А" for x in ts))
            else:
                self._step(name, "PASS", f"app-конфіг відновлено, VESC ID {self.a.vesc_id}" if name == "Повернення застосунку" and not self.a.quick else "ok")
        return True


class Station:
    def __init__(self, demo=False):
        self.demo = demo
        self.lock = threading.RLock()
        self.evt = threading.Event()
        self.action = None
        self.action_data = {}
        self.cancel = threading.Event()
        self.runner = None
        self.thread = None
        self.cfg = dict(DEFAULT_CONFIG)
        self.load_config()
        self.expect = ""
        self._held = (-9.0, [])
        self.uuid_map = self.load_units()
        self.reset_units()
        self.phase = "idle"
        self.current = -1
        self.message = ""
        self.warn = ""
        self.device = None
        self.stage = ""
        self.progress = ""
        self.attempt = 0
        self.sel = []
        self.quick = False
        self.vehicle = ""
        self.swap = ""  # де цей ESC стояв раніше, якщо оператор підключив його на інше місце
        self.summary_csv = ""
        self.run_dir = ""
        self.log_lines = deque(maxlen=600)
        self.upd = {"state": "", "latest": "", "available": False, "error": "", "notes": "", "pct": 0}  # state: "", checking, installing, restarting
        self.upd_info = None

    # ---------- конфиг ----------
    def load_config(self):
        path = conf_read_path(CONFIG_PATH)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    saved = json.load(f)
            except Exception:
                saved = {"fw_hw_name": self.cfg["fw_hw_name"]}
            if "fw_hw_name" not in saved:  # настройки от версии под 6.05: переводим на 7.00, пороги и прочее сохраняем
                for k in ("vesc_tool", "fw", "fw_version", "hw_name"):
                    saved.pop(k, None)
            self.cfg.update(saved)
        self.sync_fw()

    def sync_fw(self):
        """Версия и плата берутся из выбранного .bin, VESC Tool - под эту версию; вручную заданная версия остаётся, только если файл её не раскрывает."""
        for key in FILE_DIRS:
            self.cfg[key] = locate(key, self.cfg[key])
        info = fw_info(resolve(self.cfg["fw"]))
        if info:
            self.cfg["fw_version"] = info["version"] or self.cfg["fw_version"]
            self.cfg["fw_hw_name"] = info["hw"] or self.cfg["fw_hw_name"]
        self.cfg["vesc_tool"] = tool_for(self.cfg["fw_version"], self.cfg["vesc_tool"])

    def save_config(self, new):
        with self.lock:
            for k, default in DEFAULT_CONFIG.items():
                if k not in new:
                    continue
                v = new[k]
                if k in NUM_KEYS:
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        v = default
                elif k in BOOL_KEYS:
                    v = bool(v)
                else:
                    v = str(v).strip()
                self.cfg[k] = v
            self.sync_fw()
            os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, ensure_ascii=False, indent=2)

    def load_units(self):
        try:
            with open(conf_read_path(UNITS_PATH), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_units(self):
        try:
            os.makedirs(os.path.dirname(UNITS_PATH), exist_ok=True)
            with open(UNITS_PATH, "w", encoding="utf-8") as f:
                json.dump(self.uuid_map, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def reset_units(self):
        self.units = [{"code": c, "name": n, "vesc_id": esc_logs.VESC_IDS[c], "status": "pending", "steps": [], "uuid": "", "fw": "",
                       "motor": None, "hall_gaps": None, "test": "", "test_steps": None, "time": "", "report_dir": "", "error": ""}
                      for c, n in UNITS]

    # ---------- журнал ----------
    def log(self, text):
        with self.lock:
            code = self.units[self.current]["code"] if 0 <= self.current < len(self.units) else "--"
            for line in str(text).splitlines() or [""]:
                self.log_lines.append(f"{now_s()} [{code}] {line}")

    # ---------- снимок для интерфейса ----------
    def snapshot(self):
        held = self.held(False)
        with self.lock:
            try:
                poles = int(ec.read_flat_xml(resolve(self.cfg["mc_xml"])).get("si_motor_poles", 2))
            except Exception:
                poles = 0
            snap = {
                "version": VERSION, "update": dict(self.upd, can=updater.FROZEN, held=held), "need_tool": not self.demo and not os.path.isfile(resolve(self.cfg["vesc_tool"])), "demo": self.demo, "cfg": self.cfg, "units": self.units, "current": self.current,
                "phase": self.phase, "message": self.message, "warn": self.warn, "swap": self.swap if self.warn else "", "device": self.device,
                "stage": self.stage, "progress": self.progress, "attempt": self.attempt,
                "plan": QUICK_PLAN if self.quick else PLAN, "quick": self.quick, "vehicle": self.vehicle, "fw_target": fw_info(resolve(self.cfg["fw"])), "poles": poles, "sel": self.sel, "summary_csv": self.summary_csv, "run_dir": self.run_dir,
                "log": list(self.log_lines)[-250:],
            }
            return json.dumps(snap, ensure_ascii=False)  # внутри блокировки, чтобы данные не менялись при сериализации

    def set_tool(self, path):
        """Путь к VESC Tool из вопроса при первом запуске: файл или папка с vesc_tool_X.XX.exe. Возвращает ошибку или ""."""
        path = str(path or "").strip().strip('"')
        need = self.cfg["fw_version"]
        if os.path.isdir(resolve(path)) and path:
            path = tool_for(need, os.path.join(path, f"vesc_tool_{need}.exe"))
        full = os.path.abspath(resolve(path)) if path else ""
        if not os.path.isfile(full) or not full.lower().endswith(".exe"):
            return f"Файл не знайдено. Вкажіть vesc_tool_{need}.exe або папку, де він лежить"
        if os.path.normcase(full) == os.path.normcase(os.path.abspath(sys.executable)):
            return "Це сама станція, а потрібен VESC Tool"
        v = tool_version(full)
        if v and v < tuple(int(x) for x in need.split(".")):
            return f"{os.path.basename(full)} старіший за прошивку {need}: потрібна версія {need} або новіша"
        with self.lock:
            if self.phase not in ("idle", "finished"):
                return "Налаштування не можна змінювати під час серії"
            if os.path.normcase(full).startswith(os.path.normcase(BASE + os.sep)):
                full = os.path.relpath(full, BASE)
            self.save_config({"vesc_tool": full})
        return ""

    # ---------- обновление программы ----------
    def update_check(self):
        with self.lock:
            if self.upd["state"]:
                return
            self.upd["state"] = "checking"
        info = updater.check(VERSION)
        with self.lock:
            self.upd_info = info
            self.upd.update({k: info[k] for k in ("latest", "available", "error", "notes")}, state="")

    def update_loop(self):
        while True:  # станция может работать сутками: новая версия не должна ждать перезапуска
            self.update_check()
            time.sleep(3600)

    def held(self, fresh=True):
        """Новая версия блокирует работу. None - не блокирует, иначе борта с незавершённым тестом на стенде: их можно закончить."""
        if not (self.upd["available"] and updater.FROZEN and LOAD):
            return None
        if fresh or time.monotonic() - self._held[0] > 2:  # страницы опрашивают состояние каждую секунду
            self._held = (time.monotonic(), sorted({x["vehicle"] for x in LOAD.unfinished()}))
        return self._held[1]

    def held_for(self, vehicle):
        h = self.held()
        return h is not None and vehicle not in h

    def updating(self):
        return self.upd["state"] in ("installing", "restarting")

    def update_install(self):
        """Возвращает текст ошибки или "" - тогда загрузка пошла, а после неё станция перезапустится."""
        with self.lock:
            if self.upd["state"]:
                return "Зачекайте: перевірка або оновлення вже триває"
            if self.phase not in ("idle", "finished") or LOAD and LOAD.busy():
                return "Спочатку завершіть серію або тест на стенді"
            if not self.upd["available"]:
                return "Нової версії немає"
            self.upd.update(state="installing", pct=0, error="")
        threading.Thread(target=self._update_install, daemon=True).start()
        return ""

    def _update_install(self):
        err = updater.install(self.upd_info, lambda pct: self.upd.update(pct=pct))
        with self.lock:
            self.upd.update(state="" if err else "restarting", error=err)
        if not err:
            time.sleep(2.5)  # страница успевает увидеть restarting
            SERVER.shutdown()
            SERVER.server_close()
            updater.relaunch()
            os._exit(0)

    # ---------- действия оператора ----------
    def post_action(self, name, data=None):
        with self.lock:
            if name == "reset":
                if self.phase == "finished":
                    self.phase, self.current, self.message, self.warn, self.sel = "idle", -1, "", "", []
                    self.vehicle = ""
                    self.reset_units()
                return True
            self.action, self.action_data = name, data or {}
            if name in ("stop", "abort"):
                self.cancel.set()
            self.evt.set()
        return True

    def wait_action(self, allowed):
        while True:
            self.evt.wait(0.3)
            with self.lock:
                if self.evt.is_set():
                    self.evt.clear()
                    act, data = self.action, self.action_data
                    self.action, self.action_data = None, {}
                    if act in allowed or act == "abort":
                        return act, data

    # ---------- незавершённая серия ----------
    def series_path(self):
        return SERIES_PATH.replace("series", "series_demo") if self.demo else SERIES_PATH

    def series(self):
        """Серия, прерванная сбоем: {"vehicle", "quick", "codes", "left", "time"} или None."""
        if self.phase not in ("idle", "finished"):
            return None
        try:
            with open(self.series_path(), encoding="utf-8") as f:
                d = json.load(f)
            d["left"] = [c for c in d["codes"] if c not in d["done"]]
            return d if d["left"] and vehicle_no(d["vehicle"]) else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save_series(self, **kw):
        if self.expect:  # серию ведёт стенд, у него свой журнал
            return
        self.series_now.update(kw, time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        try:
            path = self.series_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self.series_now, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path + ".tmp", path)
        except OSError as e:
            self.log(f"Не вдалося записати журнал серії: {e!r}")

    def drop_series(self):
        try:
            os.remove(self.series_path())
        except OSError:
            pass

    def resume_series(self, fresh):
        d = self.series()
        if not d:
            return "Незавершеної серії немає"
        app = d.get("app")  # быстрый тест прерван: на ESC мог остаться NoApp, исходный app-конфиг лежит в папке прогона
        return self.start(d["codes"] if fresh else d["left"], d["quick"], d["vehicle"], app=app)

    # ---------- запуск серии ----------
    def start(self, codes, quick=False, vehicle="", expect="", app=None):
        with self.lock:
            if self.phase not in ("idle", "finished"):
                return "Серія вже триває"
            if self.updating():
                return UPDATING
            if LOAD and LOAD.busy():
                return "Зараз іде тест на навантажувальному стенді: дочекайтеся завершення"
            number = vehicle_no(vehicle)
            if not number:
                return "Введіть номер борту: S і 4 цифри, наприклад S0123"
            err = self.check_files(quick)
            if err:
                return err
            selected = [i for i, u in enumerate(self.units) if u["code"] in codes]
            if not selected:
                return "Не вибрано жодного комплекту"
            self.reset_units()
            self.sel = selected
            self.quick = bool(quick)
            self.expect = expect  # UUID, если серию ведёт стенд: другой ESC не принимать
            self.vehicle = number
            self.series_app = app
            self.series_now = {"vehicle": number, "quick": self.quick, "codes": [self.units[i]["code"] for i in selected], "done": [], "app": app}
            self.save_series()
            self.attempt = 1 if expect and self.demo else 0  # демо-сбой RR нужен только в обычной серии
            self.log_lines.clear()
            self.summary_csv = ""
            self.message = self.warn = ""
            self.run_dir = os.path.join(resolve(self.cfg["out"]), datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + number)
            self.cancel.clear()
            self.evt.clear()
            self.action = None
            self.phase = "await_connect"
            self.thread = threading.Thread(target=self.sequence, args=(selected,), daemon=True)
            self.thread.start()
        return ""

    def check_files(self, quick=False):
        if self.demo:
            return ""
        c = self.cfg
        keys = (("vesc_tool", "VESC Tool"),) if quick else (("vesc_tool", "VESC Tool"), ("mc_xml", "XML мотора"), ("app_xml", "XML застосунку"))
        for key, label in keys:
            if not os.path.isfile(resolve(c[key])):
                return f"Не знайдено файл: {label}: {resolve(c[key])}"
        if not quick and c["fw_mode"] != "skip" and not os.path.isfile(resolve(c["fw"])):
            return f"Не знайдено файл прошивки: {resolve(c['fw'])} (вкажіть шлях у налаштуваннях або оберіть режим «не шити»)"
        if not quick and c["fw_mode"] != "skip":
            hw = fw_info(resolve(c["fw"]))["hw"]
            if hw and not ec.hw_matches(c["hw_name"], hw):
                return f"Прошивка {c['fw']} зібрана для плати {hw}, а дозволені лише {c['hw_name']}"
        tool = tool_version(c["vesc_tool"])
        if not quick and tool and tool < tuple(int(x) for x in c["fw_version"].split(".")):
            return f"{os.path.basename(c['vesc_tool'])} старіший за прошивку {c['fw_version']}: оберіть новіший VESC Tool у налаштуваннях"
        return ""

    def sequence(self, selected):
        try:
            for n, i in enumerate(selected):
                while True:
                    res = self.process_unit(i, n, len(selected))
                    if res == "retry":
                        continue
                    break
                if res == "abort":
                    break
                self.save_series(done=self.series_now["done"] + [self.units[i]["code"]])
        except Exception as e:  # не оставляем интерфейс в подвешенном состоянии
            self.log(f"Внутрішня помилка: {e!r}")
            with self.lock:
                self.message = f"Внутрішня помилка: {e!r}"
        finally:
            self.finish_series()

    def probe(self, idx):
        """Быстрая проверка, что подключён один ESC нужной платы."""
        if self.demo:
            time.sleep(1.0)
            code = self.units[idx]["code"]
            if self.expect:
                return {"hw": self.cfg["hw_name"].split(",")[0], "major": 6, "minor": 5, "uuid": self.expect}, ""
            return {"hw": self.cfg["hw_name"].split(",")[0], "major": 6, "minor": 5, "uuid": f"4200350000000000{code}"}, ""
        try:
            port = ec.find_port(self.cfg["port"] or None, wait=8)
            v = ec.Vesc(port)
            try:
                info = v.fw_version()
            finally:
                v.close()
            time.sleep(0.7)
        except Exception as e:
            return None, f"ESC не знайдено або підключено кілька: {e}"
        if not info:
            return None, "ESC не відповідає. Перевірте живлення та кабель USB"
        if not ec.hw_matches(self.cfg["hw_name"], info["hw"]):
            return None, f"Підключена плата {info['hw']}, а очікується {self.cfg['hw_name']}"
        info["port"] = port
        return info, ""

    def process_unit(self, idx, n, total):
        u = self.units[idx]
        ack_needed = False
        with self.lock:
            self.current, self.attempt = idx, self.attempt + 1
            u.update(status="waiting", steps=[], error="", test="", motor=None, hall_gaps=None, test_steps=None, time="")
            self.device, self.stage, self.progress = None, "", ""
            self.cancel.clear()
        while True:
            with self.lock:
                self.phase = "await_connect"
            act, data = self.wait_action({"start", "skip"})
            if act == "abort":
                with self.lock:
                    u["status"] = "skipped"
                return "abort"
            if act == "skip":
                with self.lock:
                    u["status"] = "skipped"
                self.log("Комплект пропущено оператором")
                return "skip"
            if ack_needed and not data.get("ack"):
                continue
            with self.lock:
                self.phase, self.message, self.warn = "checking", "", ""
            info, err = self.probe(idx)
            if not err and self.expect and info["uuid"] != self.expect:
                err = "Підключено інший ESC, ніж під час перевірки"
            if err:
                with self.lock:
                    self.message = err
                self.log(err)
                ack_needed = False
                continue
            other = [c for c, uid in self.uuid_map.items() if uid == info["uuid"] and c != u["code"]]
            if other and not ack_needed:
                name = next(nm for c, nm in UNITS if c == other[0])
                with self.lock:
                    self.swap = other[0]
                    self.warn = (f"Цей ESC (UUID {info['uuid'][-8:]}) раніше проходив як «{name}», "
                                 f"а зараз ви тестуєте «{u['name']}». Якщо ви підключили не той ESC, відключіть USB. "
                                 f"Якщо все вірно, поставте галочку підтвердження та натисніть «Старт» ще раз.")
                    self.device = info
                ack_needed = True
                continue
            break
        with self.lock:
            self.device = info
            u["uuid"] = info["uuid"]
            self.message = ""
        return self.run_unit(idx, info)

    def run_unit(self, idx, info):
        u, c = self.units[idx], self.cfg
        need = (info["major"], info["minor"]) != tuple(int(x) for x in c["fw_version"].split(".")) \
            or not ec.hw_matches(c["fw_hw_name"] or c["hw_name"], info["hw"])
        fw_arg = None
        if not self.quick and (c["fw_mode"] == "force" or (c["fw_mode"] == "auto" and need)):
            fw_arg = resolve(c["fw"])
        out_dir = os.path.join(self.run_dir, f"{u['code']}_try{self.attempt}")
        os.makedirs(out_dir, exist_ok=True)
        # быстрый тест не шьёт, поэтому VESC Tool нужен под версию, которая уже стоит на ESC
        tool = tool_for(f"{info['major']}.{info['minor']:02d}", c["vesc_tool"]) if self.quick else c["vesc_tool"]
        self.log(f"VESC Tool: {tool}")
        argv = ["--vesc-tool", resolve(tool), "--mc-xml", resolve(c["mc_xml"]), "--app-xml", resolve(c["app_xml"]),
                "--out", out_dir, "--yes", "--vehicle", self.vehicle, "--vesc-id", str(u["vesc_id"]), "--fw-version", c["fw_version"], "--hw-name", c["hw_name"],
                "--fw-hw-name", c["fw_hw_name"],
                "--max-power-loss", str(c["max_power_loss"]), "--hall-current", str(c["hall_current"]),
                "--test-mode", c["test_mode"], "--test-erpm", c["test_erpm"], "--hold", str(c["hold"]),
                "--test-max-current", str(c["test_max_current"]), "--fet-temp-max", str(c["fet_temp_max"]),
                "--vin-min", str(c["vin_min"]), "--vin-max", str(c["vin_max"])]
        if fw_arg:
            argv += ["--fw", fw_arg]
        if self.quick:
            argv.append("--quick")
        if not c["flash_bootloader"]:
            argv.append("--no-bootloader")
        if c["port"]:
            argv += ["--port", c["port"]]
        args = ec.build_parser().parse_args(argv)

        def on_step(rec):
            with self.lock:
                u["steps"].append(rec)

        def on_stage(label):
            with self.lock:
                self.stage = label

        def on_progress(text):
            with self.lock:
                self.progress = text

        hooks = dict(on_log=self.log, on_step=on_step, on_stage=on_stage, on_progress=on_progress, cancel=self.cancel)
        runner = DemoRunner(args, u["code"], self.attempt, **hooks) if self.demo else ec.Runner(args, **hooks)
        if self.quick:
            app = self.series_app if self.series_app and self.series_app["uuid"] == info["uuid"] else None
            runner.app_saved = saved = next((p for p in [app["file"]] + sorted(glob.glob(os.path.join(app["out"], "app_backup_*.xml"))) if p and os.path.isfile(p)), "") if app else ""
            self.save_series(app={"uuid": info["uuid"], "out": out_dir, "file": saved})
        with self.lock:
            self.runner, self.phase, u["status"] = runner, "running", "running"
            self.log(f"Борт {self.vehicle}, запуск: {'ШВИДКИЙ ТЕСТ (без прошивки та налаштувань)' if self.quick else 'прошивка ' + ('буде залита' if fw_arg else 'не потрібна')}")
        try:
            ok = runner.run()
        except Exception as e:
            self.log(f"Виняток: {e!r}")
            ok = False
            on_step({"step": "Виняток", "status": "FAIL", "detail": repr(e)})
        self.collect(u, runner, ok, out_dir)
        with self.lock:
            self.phase, self.stage, self.progress = "unit_done", "", ""
            self.save_units() if ok else None
        allowed = {"next", "retry"} if ok else {"retry", "skip"}
        act, _ = self.wait_action(allowed)
        if act == "abort":
            return "abort"
        return "next" if act in ("next", "skip") else "retry"

    def collect(self, u, runner, ok, out_dir):
        dev = runner.dev or {}
        with self.lock:
            u["status"] = "PASS" if ok else "FAIL"
            u["time"] = now_s()
            u["report_dir"] = out_dir
            if dev.get("uuid"):
                u["uuid"] = dev["uuid"]
                if ok:
                    self.uuid_map[u["code"]] = dev["uuid"]
                    if self.demo and not self.quick and not self.expect:
                        LOAD.demo_done(self.vehicle, u["code"], dev["uuid"])
            if "major" in dev:
                u["fw"] = f"{dev['major']}.{dev['minor']:02d}"
            m = dev.get("motor")
            if m:
                u["motor"] = {"R_mohm": round(m["R_ohm"] * 1000, 1), "L_uH": round(m["L_H"] * 1e6, 1),
                              "flux_mWb": round(m["lambda_Wb"] * 1000, 3)}
            u["hall_gaps"] = dev.get("hall_gaps_deg")
            u["test_steps"] = dev.get("test_steps")
            for s in u["steps"]:
                if s["step"] == "Тест зв'язки":
                    u["test"] = s["detail"]
            bad = [s for s in u["steps"] if s["status"] == "FAIL"]
            u["error"] = f"{bad[0]['step']}: {bad[0]['detail']}" if bad else ""

    def finish_series(self):
        with self.lock:
            self.phase, self.current, self.stage, self.progress = "finished", -1, "", ""
            if not self.expect:
                self.drop_series()
            path = os.path.join(self.run_dir or resolve(self.cfg["out"]), "station_summary.csv")
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f, delimiter=";")
                    w.writerow(["Борт", "Комплект", "Результат", "UUID", "Прошивка", "R, мОм", "L, мкГн",
                                "flux, мВб", "Холл, проміжки град", "Тест", "Помилка", "Час"])
                    for u in self.units:
                        m = u["motor"] or {}
                        w.writerow([self.vehicle, u["name"], u["status"], u["uuid"], u["fw"], m.get("R_mohm", ""),
                                    m.get("L_uH", ""), m.get("flux_mWb", ""),
                                    " ".join(str(x) for x in (u["hall_gaps"] or [])), u["test"], u["error"], u["time"]])
                self.summary_csv = path
                with open(os.path.join(os.path.dirname(path), "station_currents.csv"), "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f, delimiter=";")
                    w.writerow(["Борт", "Комплект", "Результат", "Ступінь", "ерпм", "об/хв", "I мотора макс, А", "I мотора сер, А",
                                "I батареї макс, А", "I батареї сер, А"])
                    for u in self.units:
                        for t in (u.get("test_steps") or []):
                            w.writerow([self.vehicle, u["name"], u["status"], t["target"], t["erpm"], t["rpm"], t["i_motor_max"],
                                        t["i_motor_avg"], t["i_in_max"], t["i_in_avg"]])
            except Exception as e:
                self.log(f"Не вдалося записати CSV: {e!r}")
            self.save_units()

    def open_reports(self, folder=None):
        folder = folder or self.run_dir or resolve(self.cfg["out"])
        os.makedirs(folder, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # noqa
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception:
            pass


# Тема спільна для всіх сторінок: вибір зберігає браузер, відкриті вкладки перемикаються разом
THEME_JS = """(()=>{
const q=matchMedia("(prefers-color-scheme:dark)"), ok=["light","dark"];
window.getTheme=()=>{let t="";try{t=localStorage.getItem("theme");}catch(e){} return ok.includes(t)?t:"auto";};
const apply=t=>{document.documentElement.dataset.theme=t==="auto"?(q.matches?"dark":"light"):t;};
window.setTheme=t=>{try{localStorage.setItem("theme",t);}catch(e){} apply(t);};
q.addEventListener("change",()=>apply(getTheme())); addEventListener("storage",()=>apply(getTheme()));
apply(getTheme());
})();"""

STATION = None
LOAD = None
SERVER = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _page(self, path):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        except OSError:
            self._send(500, f"{os.path.basename(path)} не знайдено поруч зі скриптом", "text/plain; charset=utf-8")

    def _logs(self, url):
        """Історія тестів: лише читання папки звітів."""
        root, q = resolve(STATION.cfg["out"]), {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/api/logs":
            return self._send(200, json.dumps({"root": root, "runs": esc_logs.list_runs(root)}, ensure_ascii=False))
        if url.path == "/api/log":
            d = esc_logs.run_detail(root, q.get("id"))
            return self._send(200 if d else 404, json.dumps(d, ensure_ascii=False))
        data = esc_logs.run_file(root, q.get("id"), q.get("name"))
        self._send(404 if data is None else 200, data or b"", "text/plain; charset=utf-8")

    def _load_get(self, url):
        """Навантажувальний стенд: стан і результати."""
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        veh, js = vehicle_no(q.get("vehicle")), lambda d: self._send(200, json.dumps(d, ensure_ascii=False))
        if url.path == "/api/load/state":
            return js(dict(LOAD.state(), held=STATION.held(False), latest=STATION.upd["latest"]))
        if url.path == "/api/load/unfinished":
            s = STATION.series()
            busy = STATION.phase not in ("idle", "finished") or LOAD.phase not in ("idle", "ready")
            return js([] if busy else ([dict(s, kind="series")] if s else []) + LOAD.unfinished())
        if url.path == "/api/load/vehicles":
            return js(LOAD.vehicles())
        if veh and url.path == "/api/load/board":
            b = LOAD.board(veh)
            return js({k: v for k, v in b.items() if k not in ("raw_units", "good")})
        if veh and url.path == "/api/load/run":
            d = esc_load.run_detail(LOAD.root, veh, q.get("id"))
            return js(d) if d else self._send(404, "null")
        if veh and url.path == "/api/load/csv":
            return self._send(200, LOAD.csv(veh), "text/csv; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="load_{veh}.csv"'})
        self._send(404, "null")

    def _load_post(self, data):
        cmd, err = self.path.rsplit("/", 1)[-1], ""
        if cmd in ("identify", "start", "vesc_id", "setup", "rearrange", "proceed", "restart") and STATION.updating():
            err = UPDATING
        elif cmd in ("identify", "rearrange", "restart", "start", "vesc_id", "setup") and STATION.held_for(
                "" if cmd == "restart" else vehicle_no(data.get("vehicle")) if cmd in ("identify", "rearrange") else LOAD.vehicle):
            err = NEED_UPDATE
        elif cmd == "identify":
            err = LOAD.identify(vehicle_no(data.get("vehicle")))
        elif cmd == "start":
            err = LOAD.start(data.get("place"), data.get("swap"), data.get("ack"))
        elif cmd == "resume":
            err = LOAD.resume()
        elif cmd == "vesc_id":
            err = LOAD.write_id(data.get("place"))
        elif cmd == "proceed":
            err = LOAD.proceed(vehicle_no(data.get("vehicle")), data.get("uuid"), bool(data.get("fresh")))
        elif cmd == "restart":
            err = LOAD.restart(vehicle_no(data.get("vehicle")))
        elif cmd == "rearrange":
            err = LOAD.rearrange(vehicle_no(data.get("vehicle")), bool(data.get("on")))
        elif cmd == "setup":
            err = LOAD.setup(data.get("ack"))
        elif cmd == "stop":
            LOAD.stop()
        elif cmd == "config":
            err = LOAD.save_config(data)
        elif cmd == "open":
            STATION.open_reports(LOAD.root)
        else:
            return self._send(404, "{}")
        self._send(200, json.dumps({"ok": not err, "error": err}, ensure_ascii=False))

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/", "/index.html"):
            self._page(UI_PATH)
        elif url.path in ("/wiring.js", "/board.js"):
            try:
                with open(BOARD_JS_PATH if url.path == "/board.js" else WIRING_JS_PATH, "rb") as f:
                    self._send(200, f.read(), "text/javascript; charset=utf-8")
            except OSError:
                self._send(404, "", "text/javascript; charset=utf-8")
        elif url.path == "/theme.js":
            self._send(200, THEME_JS, "text/javascript; charset=utf-8")
        elif url.path == "/logs":
            self._page(LOGS_UI_PATH)
        elif url.path == "/load":
            self._page(LOAD_UI_PATH)
        elif url.path.startswith("/api/load/"):
            self._load_get(url)
        elif url.path in ("/api/logs", "/api/log", "/api/logfile"):
            self._logs(url)
        elif self.path.startswith("/api/state"):
            self._send(200, STATION.snapshot())
        elif self.path == "/api/ports":
            try:
                import serial.tools.list_ports as lp
                ports = [{"device": p.device, "desc": p.description or "",
                          "vesc": p.vid == ec.ST_VID and p.pid == ec.VESC_PID}
                         for p in sorted(lp.comports(), key=lambda x: x.device)]
            except Exception:
                ports = []
            self._send(200, json.dumps(ports, ensure_ascii=False))
        elif self.path == "/api/firmwares":
            self._send(200, json.dumps(list_firmwares(STATION.cfg["fw"], STATION.cfg["vesc_tool"]), ensure_ascii=False))
        elif self.path.startswith("/api/csv"):
            p = STATION.summary_csv
            if p and os.path.isfile(p):
                with open(p, "rb") as f:
                    self._send(200, f.read(), "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="station_summary.csv"'})
            else:
                self._send(404, "немає CSV", "text/plain; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            data = {}
        st = STATION
        if self.path.startswith("/api/load/"):
            self._load_post(data)
        elif self.path == "/api/config":
            if st.phase in ("idle", "finished"):
                st.save_config(data)
                self._send(200, json.dumps({"ok": True}))
            else:
                self._send(200, json.dumps({"ok": False, "error": "Налаштування не можна змінювати під час серії"}))
        elif self.path == "/api/start":
            err = NEED_UPDATE if st.held_for(vehicle_no(data.get("vehicle"))) else st.start(data.get("units") or [], data.get("quick", False), data.get("vehicle", ""))
            self._send(200, json.dumps({"ok": not err, "error": err}, ensure_ascii=False))
        elif self.path == "/api/series":
            err = ""
            if data.get("drop"):
                if st.phase in ("idle", "finished"):
                    st.drop_series()
            elif data.get("fresh") and st.held() is not None:
                err = NEED_UPDATE
            else:
                err = st.resume_series(bool(data.get("fresh")))
            self._send(200, json.dumps({"ok": not err, "error": err}, ensure_ascii=False))
        elif self.path == "/api/action":
            self._send(200, json.dumps({"ok": st.post_action(data.get("action", ""), data)}))
        elif self.path == "/api/log_open":
            path = esc_logs.find_report(resolve(st.cfg["out"]), data.get("id"))
            if path:
                st.open_reports(os.path.dirname(path))
            self._send(200, json.dumps({"ok": bool(path)}))
        elif self.path == "/api/tool_pick":
            self._send(200, json.dumps({"path": pick_tool()}, ensure_ascii=False))
        elif self.path == "/api/tool_set":
            err = st.set_tool(data.get("path"))
            self._send(200, json.dumps({"ok": not err, "error": err}, ensure_ascii=False))
        elif self.path == "/api/update_check":
            st.update_check()
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/update_install":
            err = st.update_install()
            self._send(200, json.dumps({"ok": not err, "error": err}, ensure_ascii=False))
        elif self.path == "/api/open_reports":
            st.open_reports()
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, "{}")


def port_busy(port, e):
    print(f"\nПОМИЛКА: порт {port} зайнятий ({e}).\n"
          f"Швидше за все, вже запущена стара копія станції (можливо, демо).\n"
          f"Закрийте її вікно cmd або виконайте:  taskkill /F /IM esc_station.exe\n"
          f"Або запустіть на іншому порту:  esc_station.exe --http-port {port + 1}")
    sys.exit(1)


def main():
    global STATION, LOAD, SERVER
    ap = argparse.ArgumentParser(description="Станція прошивки та тесту ESC (4 комплекти)")
    ap.add_argument("--demo", action="store_true", help="демо без заліза")
    ap.add_argument("--http-port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--after-update", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--version", action="version", version=VERSION)
    a = ap.parse_args()
    seed_files()
    STATION = Station(demo=a.demo)
    first_run()
    LOAD = esc_load.LoadStand(STATION, resolve, tool_for, LOAD_CONFIG_PATH)
    class Server(ThreadingHTTPServer):
        allow_reuse_address = False  # на Windows SO_REUSEADDR позволяет второй копии занять тот же порт — и браузер попадает в старую
        daemon_threads = True

        def server_bind(self):
            import socket
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    for left in range(20 if a.after_update else 0, -1, -1):  # после обновления старая копия освобождает порт не сразу
        try:
            srv = Server(("127.0.0.1", a.http_port), Handler)
            break
        except OSError as e:
            if left:
                time.sleep(1)
                continue
            port_busy(a.http_port, e)
    SERVER = srv
    updater.cleanup()
    threading.Thread(target=STATION.update_loop, daemon=True).start()
    url = f"http://127.0.0.1:{a.http_port}/"
    print(f"Станція ESC {VERSION} запущена: {url}  (закрити: Ctrl+C){'  [ДЕМО]' if a.demo else ''}")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
        time.sleep(60)  # сервер остановлен обновлением: процесс завершит _update_install
    except KeyboardInterrupt:
        STATION.cancel.set()
        LOAD.stop()
        for _ in range(300):  # дати стенду зняти тягу й повернути PPM
            if not LOAD.busy():
                break
            time.sleep(0.1)
        print("\nЗупинено")


if __name__ == "__main__":
    main()
