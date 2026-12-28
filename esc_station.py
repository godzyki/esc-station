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
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

for _st in (sys.stdout, sys.stderr):  # консоль Windows може бути не UTF-8; без цього друк укр. тексту падає
    try:
        _st.reconfigure(errors="replace")
    except Exception:
        pass

import esc_commission as ec
import updater

FROZEN = getattr(sys, "frozen", False)  # запущено как собранный .exe (PyInstaller)
# BASE — папка рядом с exe/скриптом: сюда пишутся настройки и отчёты, отсюда берутся .bin/.xml/VESC Tool
BASE = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
RES = getattr(sys, "_MEIPASS", BASE)  # встроенные ресурсы exe (интерфейс)
CONFIG_PATH = os.path.join(BASE, "station_config.json")
UNITS_PATH = os.path.join(BASE, "station_units.json")
UI_PATH = os.path.join(RES, "station_ui.html")

UNITS = [  # порядок обхода
    ("FL", "Передній лівий", "left"),
    ("FR", "Передній правий", "right"),
    ("RL", "Задній лівий", "left"),
    ("RR", "Задній правий", "right"),
]

PLAN = ["Ідентифікація", "Прошивка", "Скидання до дефолту", "Початкові налаштування", "Автовизначення R/L/flux",
        "Таблиця Холла", "Застосунок на час тесту", "Тест зв'язки", "Фінальні налаштування",
        "Повернення застосунку"]

QUICK_PLAN = ["Ідентифікація", "Параметри мотора", "Застосунок на час тесту", "Тест зв'язки", "Повернення застосунку"]

DEFAULT_CONFIG = {
    "vesc_tool": next((n for n in ("vesc_tool_7.00.exe", "vesc_tool_7.0.exe", "vesc_tool_6.05.exe")
                       if os.path.isfile(os.path.join(BASE, n))), r"c:\vesc_tool_free_windows\vesc_tool_7.00.exe"),
    "fw": "firmware/7_0_flipsky_75_no_limits.bin",
    "mc_xml": "motor_general_1kvt_min.xml",
    "app_xml": "app_min.xml",
    "out": "reports",
    "port": "",
    "hw_name": "75_300_R2",
    "fw_version": "7.00",
    "fw_mode": "force",           # force: всегда шить (бутлоадер + прошивка); auto: только если версия не совпала; skip: не шить
    "flash_bootloader": True,
    "max_power_loss": 20.0,
    "hall_current": 25.0,
    "test_mode": "rpm",
    "test_erpm": "4000,8000,16000",
    "hold": 4.0,
    "test_max_current": 40.0,
    "fet_temp_max": 70.0,
    "vin_min": 44.0,
    "vin_max": 58.4,
}
NUM_KEYS = {"max_power_loss", "hall_current", "hold", "test_max_current", "fet_temp_max", "vin_min", "vin_max"}
BOOL_KEYS = {"flash_bootloader"}


def resolve(path):
    path = (path or "").strip()
    if not path:
        return ""
    if os.path.isabs(path) or (len(path) > 1 and path[1] == ":"):
        return path
    ext = os.path.join(BASE, path)          # файл поруч з exe/скриптом має пріоритет (можна підмінити вбудований)
    emb = os.path.join(RES, path)           # вбудований у exe (прошивка, XML)
    return ext if os.path.exists(ext) or not os.path.exists(emb) else emb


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
        self.dev = {"uuid": f"4200350000000000{self.code}", "hw": "75_300_R2", "major": 6, "minor": 5}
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
                    self._step(name, "PASS", "бутлоадер + прошивка 7.00 (демо)")
                else:
                    self._step(name, "SKIP", "версія вже 7.00")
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
                self._step(name, "PASS", "ok")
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
        self.upd = {"checking": False, "checked": False, "ok": False, "latest": "", "available": False,
                    "error": "", "notes": "", "applying": False, "message": "", "info": None}
        self.quick = False
        self.summary_csv = ""
        self.run_dir = ""
        self.log_lines = deque(maxlen=600)

    # ---------- конфиг ----------
    def load_config(self):
        if os.path.isfile(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    self.cfg.update(json.load(f))
            except Exception:
                pass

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
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, ensure_ascii=False, indent=2)

    def load_units(self):
        try:
            with open(UNITS_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_units(self):
        try:
            with open(UNITS_PATH, "w", encoding="utf-8") as f:
                json.dump(self.uuid_map, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def reset_units(self):
        self.units = [{"code": c, "name": n, "side": s, "status": "pending", "steps": [], "uuid": "", "fw": "",
                       "motor": None, "hall_gaps": None, "test": "", "test_steps": None, "time": "", "report_dir": "", "error": ""}
                      for c, n, s in UNITS]

    # ---------- журнал ----------
    def log(self, text):
        with self.lock:
            code = self.units[self.current]["code"] if 0 <= self.current < len(self.units) else "--"
            for line in str(text).splitlines() or [""]:
                self.log_lines.append(f"{now_s()} [{code}] {line}")

    # ---------- снимок для интерфейса ----------
    def snapshot(self):
        with self.lock:
            try:
                poles = int(ec.read_flat_xml(resolve(self.cfg["mc_xml"])).get("si_motor_poles", 2))
            except Exception:
                poles = 0
            snap = {
                "demo": self.demo, "cfg": self.cfg, "units": self.units, "current": self.current,
                "phase": self.phase, "message": self.message, "warn": self.warn, "device": self.device,
                "stage": self.stage, "progress": self.progress, "attempt": self.attempt,
                "plan": QUICK_PLAN if self.quick else PLAN, "quick": self.quick, "poles": poles, "sel": self.sel, "summary_csv": self.summary_csv, "run_dir": self.run_dir,
                "log": list(self.log_lines)[-250:],
                "version": updater.VERSION, "can_update": updater.FROZEN,
                "update": {k: v for k, v in self.upd.items() if k != "info"},
            }
            return json.dumps(snap, ensure_ascii=False)  # внутри блокировки, чтобы данные не менялись при сериализации

    # ---------- оновлення клієнта ----------
    def update_check(self):
        with self.lock:
            if self.upd["checking"] or self.upd["applying"]:
                return
            self.upd.update(checking=True, message="")

        def work():
            r = updater.check()
            with self.lock:
                self.upd.update(checking=False, checked=True, ok=r["ok"], latest=r["latest"], available=r["available"],
                                error=r["error"], notes=r["notes"], info=r)
        threading.Thread(target=work, daemon=True).start()

    def update_apply(self):
        """Повертає (ok, повідомлення). Під час серії не оновлюємо."""
        with self.lock:
            if self.phase not in ("idle", "finished"):
                return False, "Оновлення неможливе під час серії"
            info = self.upd.get("info")
            if not info or not self.upd["available"]:
                return False, "Немає доступного оновлення"
            self.upd.update(applying=True, message="Завантаження оновлення…")
        ok, msg = updater.download_and_swap(info)
        with self.lock:
            self.upd.update(applying=False, message=msg)
        return ok, msg

    # ---------- действия оператора ----------
    def post_action(self, name, data=None):
        with self.lock:
            if name == "reset":
                if self.phase == "finished":
                    self.phase, self.current, self.message, self.warn, self.sel = "idle", -1, "", "", []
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

    # ---------- запуск серии ----------
    def start(self, codes, quick=False):
        with self.lock:
            if self.phase not in ("idle", "finished"):
                return "Серія вже триває"
            err = self.check_files(quick)
            if err:
                return err
            selected = [i for i, u in enumerate(self.units) if u["code"] in codes]
            if not selected:
                return "Не вибрано жодного комплекту"
            self.reset_units()
            self.sel = selected
            self.quick = bool(quick)
            self.attempt = 0
            self.log_lines.clear()
            self.summary_csv = ""
            self.message = self.warn = ""
            self.run_dir = os.path.join(resolve(self.cfg["out"]), datetime.now().strftime("%Y%m%d_%H%M%S"))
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
            return {"hw": self.cfg["hw_name"], "major": 6, "minor": 5, "uuid": f"4200350000000000{code}"}, ""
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
        if self.cfg["hw_name"].upper() not in info["hw"].upper():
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
            if err:
                with self.lock:
                    self.message = err
                self.log(err)
                ack_needed = False
                continue
            other = [c for c, uid in self.uuid_map.items() if uid == info["uuid"] and c != u["code"]]
            if other and not ack_needed:
                name = next(nm for c, nm, _ in UNITS if c == other[0])
                with self.lock:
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
        need = (info["major"], info["minor"]) != tuple(int(x) for x in c["fw_version"].split("."))
        fw_arg = None
        if not self.quick and (c["fw_mode"] == "force" or (c["fw_mode"] == "auto" and need)):
            fw_arg = resolve(c["fw"])
        out_dir = os.path.join(self.run_dir, f"{u['code']}_try{self.attempt}")
        os.makedirs(out_dir, exist_ok=True)
        argv = ["--vesc-tool", resolve(c["vesc_tool"]), "--mc-xml", resolve(c["mc_xml"]), "--app-xml", resolve(c["app_xml"]),
                "--out", out_dir, "--yes", "--fw-version", c["fw_version"], "--hw-name", c["hw_name"],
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
        with self.lock:
            self.runner, self.phase, u["status"] = runner, "running", "running"
            self.log(f"Запуск: {'ШВИДКИЙ ТЕСТ (без прошивки та налаштувань)' if self.quick else 'прошивка ' + ('буде залита' if fw_arg else 'не потрібна')}")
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
            path = os.path.join(self.run_dir or resolve(self.cfg["out"]), "station_summary.csv")
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f, delimiter=";")
                    w.writerow(["Комплект", "Результат", "UUID", "Прошивка", "R, мОм", "L, мкГн",
                                "flux, мВб", "Холл, проміжки град", "Тест", "Помилка", "Час"])
                    for u in self.units:
                        m = u["motor"] or {}
                        w.writerow([u["name"], u["status"], u["uuid"], u["fw"], m.get("R_mohm", ""),
                                    m.get("L_uH", ""), m.get("flux_mWb", ""),
                                    " ".join(str(x) for x in (u["hall_gaps"] or [])), u["test"], u["error"], u["time"]])
                self.summary_csv = path
                with open(os.path.join(os.path.dirname(path), "station_currents.csv"), "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f, delimiter=";")
                    w.writerow(["Комплект", "Результат", "Ступінь", "ерпм", "об/хв", "I мотора макс, А", "I мотора сер, А",
                                "I батареї макс, А", "I батареї сер, А"])
                    for u in self.units:
                        for t in (u.get("test_steps") or []):
                            w.writerow([u["name"], u["status"], t["target"], t["erpm"], t["rpm"], t["i_motor_max"],
                                        t["i_motor_avg"], t["i_in_max"], t["i_in_avg"]])
            except Exception as e:
                self.log(f"Не вдалося записати CSV: {e!r}")
            self.save_units()

    def open_reports(self):
        folder = self.run_dir or resolve(self.cfg["out"])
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


STATION = None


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

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            try:
                with open(UI_PATH, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, "station_ui.html не знайдено поруч зі скриптом", "text/plain; charset=utf-8")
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
        if self.path == "/api/config":
            if st.phase in ("idle", "finished"):
                st.save_config(data)
                self._send(200, json.dumps({"ok": True}))
            else:
                self._send(200, json.dumps({"ok": False, "error": "Налаштування не можна змінювати під час серії"}))
        elif self.path == "/api/start":
            err = st.start(data.get("units") or [], data.get("quick", False))
            self._send(200, json.dumps({"ok": not err, "error": err}, ensure_ascii=False))
        elif self.path == "/api/action":
            self._send(200, json.dumps({"ok": st.post_action(data.get("action", ""), data)}))
        elif self.path == "/api/update_check":
            st.update_check()
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/update_apply":
            ok, msg = st.update_apply()
            self._send(200, json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))
            if ok:
                threading.Timer(0.8, restart_after_update).start()
        elif self.path == "/api/open_reports":
            st.open_reports()
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, "{}")


SERVER = None


def restart_after_update():
    """Новий exe вже на місці: закриваємо сервер (звільняємо порт), запускаємо нову копію й виходимо."""
    try:
        if SERVER is not None:
            SERVER.shutdown()
            SERVER.server_close()
    except Exception:
        pass
    updater.relaunch(["--no-browser"])
    os._exit(0)


def main():
    global STATION, SERVER
    ap = argparse.ArgumentParser(description="Станція прошивки та тесту ESC (4 комплекти)")
    ap.add_argument("--demo", action="store_true", help="демо без заліза")
    ap.add_argument("--http-port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    STATION = Station(demo=a.demo)
    class Server(ThreadingHTTPServer):
        allow_reuse_address = False  # на Windows SO_REUSEADDR позволяет второй копии занять тот же порт — и браузер попадает в старую
        daemon_threads = True

        def server_bind(self):
            import socket
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    try:
        srv = Server(("127.0.0.1", a.http_port), Handler)
    except OSError as e:
        print(f"\nПОМИЛКА: порт {a.http_port} зайнятий ({e}).\n"
              f"Швидше за все, вже запущена стара копія станції (можливо, демо).\n"
              f"Закрийте її вікно cmd або виконайте:  taskkill /F /IM python.exe\n"
              f"Або запустіть на іншому порту:  python esc_station.py --http-port {a.http_port + 1}")
        sys.exit(1)
    SERVER = srv
    updater.cleanup_old()
    url = f"http://127.0.0.1:{a.http_port}/"
    threading.Timer(1.5, STATION.update_check).start()  # перевірка оновлень при кожному запуску (у фоні, без блокування)
    print(f"Станцію запущено: {url}  (версія {updater.VERSION}; закрити: Ctrl+C){'  [ДЕМО]' if a.demo else ''}")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        STATION.cancel.set()
        print("\nЗупинено")


if __name__ == "__main__":
    main()
