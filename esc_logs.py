#!/usr/bin/env python3
"""
Читання звітів станції для сторінки «Історія тестів».

Кожен report_*.json (у тому числі старі, з російськими назвами кроків) перетворюється на один рядок таблиці;
подробиці (кроки, ступені тесту, телеметрія, файли) читаються окремо, коли оператор відкриває прогін.
Нічого не змінює на диску.
"""
import csv
import json
import os
import re
from datetime import datetime

REPORT_RE = re.compile(r"^report_.*?(\d{8}_\d{6})\.json$")
UNIT_RE = re.compile(r"^(FL|FR|RL|RR)_try(\d+)$")
UNIT_NAMES = {"FL": "Передній лівий", "FR": "Передній правий", "RL": "Задній лівий", "RR": "Задній правий"}
VESC_IDS = {"FR": 1, "RR": 11, "FL": 2, "RL": 22}  # VESC ID за місцем мотора на борту
STEP_UA = {  # назви кроків у перших звітах
    "Идентификация": "Ідентифікація", "Сброс на дефолт": "Скидання до дефолту", "Загрузка настроек": "Завантаження налаштувань",
    "Автоопределение R/L/flux": "Автовизначення R/L/flux", "Таблица Холла": "Таблиця Холла",
    "Приложение на время теста": "Застосунок на час тесту", "Тест связки": "Тест зв'язки",
    "Возврат приложения": "Повернення застосунку", "Исключение": "Виняток",
}
TELEMETRY_KEYS = ("erpm", "i_motor", "i_in", "vin", "t_fet", "duty")
_cache = {}  # шлях -> (ключ змін, рядок таблиці)


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _target(text):
    """Ціль ступеня в ерпм із підпису («+4000 ерпм», «rpm-8000»); для duty - None."""
    m = re.search(r"rpm([+-]?\d+)|([+-]?\d+)\s*ерпм", str(text))
    return int(m[1] or m[2]) if m else None


def _telemetry_file(path, stamp):
    folder = os.path.dirname(path)
    for n in os.listdir(folder):
        if n.startswith("telemetry_") and n.endswith(stamp + ".csv"):
            return os.path.join(folder, n)
    return None


def _vesc_id(path, stamp):
    """VESC ID, прочитаний назад з ESC наприкінці повного прогону; None, якщо його не читали."""
    try:
        with open(os.path.join(os.path.dirname(path), f"app_readback_{stamp}.xml"), encoding="utf-8") as f:
            return int(re.search(r"<controller_id>(\d+)<", f.read())[1])
    except (OSError, TypeError):
        return None


def _read_telemetry(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _load(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    steps = [dict(s, step=STEP_UA.get(s.get("step"), s.get("step", ""))) for s in d.get("steps", [])]
    return d, d.get("device") or {}, steps


def _row(root, path):
    d, dev, steps = _load(path)
    stamp = REPORT_RE.match(os.path.basename(path))[1]
    start = datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    parts = os.path.relpath(path, root).replace("\\", "/").split("/")
    unit = UNIT_RE.match(parts[-2]) if len(parts) > 1 else None
    by = {s["step"]: s for s in steps}

    fw = f"{dev['major']}.{dev['minor']:02d}" if "major" in dev else ""
    m = re.search(r"(\S+) fw (\d+\.\d+)", by.get("Ідентифікація", {}).get("detail", ""))
    secs = os.path.getmtime(path) - start.timestamp()
    row = {
        "id": "/".join(parts), "time": start.strftime("%Y-%m-%d %H:%M:%S"),
        "vehicle": d.get("vehicle") or "",
        "series": parts[0] if len(parts) > 2 else "", "unit": unit[1] if unit else "",
        "unit_name": UNIT_NAMES[unit[1]] if unit else "", "attempt": int(unit[2]) if unit else None,
        "vesc_id": _vesc_id(path, stamp), "vesc_need": VESC_IDS[unit[1]] if unit else None,
        "overall": d.get("overall", ""), "mode": "quick" if "Параметри мотора" in by else "full",
        "uuid": dev.get("uuid", ""), "hw": dev.get("hw", ""), "fw": fw,
        "hw_before": m[1] if m else "", "fw_before": m[2] if m else "",
        "flashed": by.get("Прошивка", {}).get("status") == "PASS",
        "secs": round(secs) if 0 < secs < 3600 else None,
        "error": "; ".join(f"{s['step']}: {s['detail']}" for s in steps if s["status"] == "FAIL"),
        "warn": "; ".join(f"{s['step']}: {s['detail']}" for s in steps if s["status"] == "SKIP" and s["step"] != "Прошивка"),
    }
    motor = dev.get("motor") or {}
    if motor.get("R_ohm"):
        row.update(r=round(motor["R_ohm"] * 1e3, 1), l=round(motor["L_H"] * 1e6, 1), flux=round(motor["lambda_Wb"] * 1e3, 3))
    gaps = dev.get("hall_gaps_deg")
    if gaps:
        row.update(hall_min=min(gaps), hall_max=max(gaps))

    tests = dev.get("test_steps") or []
    if tests:
        top = max(abs(t["erpm"]) for t in tests)
        high = [t for t in tests if abs(t["erpm"]) > 0.9 * top]  # верхня швидкість, вперед і назад
        errs = [abs(t["erpm"] - tg) / abs(tg) * 100 for t in tests for tg in [_target(t["target"])] if tg]
        row.update(rpm=max(abs(t["rpm"]) for t in high), speed_err=round(max(errs), 1) if errs else None,
                   im_max=max(t["i_motor_max"] for t in tests), im_avg=max(t["i_motor_avg"] for t in high),
                   ib_avg=max(t["i_in_avg"] for t in high))
    tel = _telemetry_file(path, stamp)
    if tel:
        rows = _read_telemetry(tel)
        temps = [v for v in (_num(r.get("t_fet")) for r in rows) if v is not None]
        vins = [v for v in (_num(r.get("vin")) for r in rows) if v is not None]
        row.update(t_fet=max(temps, default=None), vin_min=min(vins, default=None),
                   faults=sorted({int(v) for v in (_num(r.get("fault")) for r in rows) if v}))
    return row


def list_runs(root):
    """Усі прогони з папки звітів, нові зверху. Пошкоджений звіт не ховаємо: рядок із поясненням."""
    out = []
    for folder, _, names in os.walk(root):
        for n in names:
            if not REPORT_RE.match(n):
                continue
            path = os.path.join(folder, n)
            try:
                key = (root, os.path.getmtime(path), len(names))
                if _cache.get(path, (None,))[0] != key:
                    _cache[path] = (key, _row(root, path))
                out.append(_cache[path][1])
            except Exception as e:
                stamp = REPORT_RE.match(n)[1]
                out.append({"id": os.path.relpath(path, root).replace("\\", "/"), "overall": "BROKEN", "vehicle": "", "uuid": "", "unit": "",
                            "time": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}",
                            "error": f"звіт не читається: {e!r}"})
    return sorted(out, key=lambda r: r["time"], reverse=True)


def find_report(root, rid):
    """Шлях звіту за id із таблиці. Тільки всередині папки звітів."""
    base = os.path.realpath(root)
    path = os.path.realpath(os.path.join(base, rid or ""))
    inside = os.path.normcase(path).startswith(os.path.normcase(base) + os.sep)
    return path if inside and REPORT_RE.match(os.path.basename(path)) and os.path.isfile(path) else None


def _files(path, stamp):
    """Файли саме цього прогону. У папці з кількома звітами беремо лише ті, що мають мітку часу прогону."""
    folder = os.path.dirname(path)
    names = os.listdir(folder)
    single = sum(bool(REPORT_RE.match(n)) for n in names) == 1
    out = []
    for n in sorted(names):
        full = os.path.join(folder, n)
        if os.path.isfile(full) and (stamp in n or single):
            m = re.match(r"vesctool_(\d{13})\.log$", n)
            at = datetime.fromtimestamp(int(m[1]) / 1000) if m else datetime.fromtimestamp(os.path.getmtime(full))
            rec = {"name": n, "size": os.path.getsize(full), "time": at.strftime("%H:%M:%S")}
            if m:  # логи VESC Tool короткі - показуємо текст одразу в таблиці
                with open(full, encoding="utf-8", errors="replace") as f:
                    rec["text"] = " ".join(f.read(600).split())
            out.append(rec)
    return out


def run_detail(root, rid):
    path = find_report(root, rid)
    if not path:
        return None
    stamp = REPORT_RE.match(os.path.basename(path))[1]
    _, dev, steps = _load(path)
    tel = _telemetry_file(path, stamp)
    series, segments, t0, last = [], [], 0.0, None
    for r in _read_telemetry(tel) if tel else []:
        t, tag = _num(r.get("t")) or 0.0, r.get("step") or r.get("target") or ""
        if last is None or tag != last[0]:  # час у файлі починається з нуля на кожній ступені: склеюємо
            t0 = series[-1][0] + 0.1 if series else 0.0
            segments.append({"tag": tag, "from": round(t0, 2), "target": _target(tag)})
        last = (tag,)
        series.append([round(t0 + t, 2)] + [_num(r.get(k)) for k in TELEMETRY_KEYS])
    return {"row": _row(root, path), "steps": steps, "test_steps": dev.get("test_steps") or [],
            "hall_table": dev.get("hall_table"), "hall_gaps": dev.get("hall_gaps_deg"), "keys": ["t", *TELEMETRY_KEYS],
            "telemetry": series, "segments": segments, "files": _files(path, stamp), "folder": os.path.dirname(path)}


def run_file(root, rid, name):
    """Вміст файлу прогону; лише імена зі списку файлів цього ж прогону."""
    path = find_report(root, rid)
    if not path or name not in {f["name"] for f in _files(path, REPORT_RE.match(os.path.basename(path))[1])}:
        return None
    with open(os.path.join(os.path.dirname(path), name), "rb") as f:
        return f.read()
