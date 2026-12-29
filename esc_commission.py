#!/usr/bin/env python3
"""
Автоматизация ввода в строй связки FlipSky FSESC75200 (VESC fw 7.00) + BLDC мотор с датчиками Холла.

Шаги:
  1. Поиск ESC по USB (виртуальный COM, ST VID 0483:5740) и чтение версии/имени платы/UUID
  2. Прошивка: сначала встроенный бутлоадер, затем .bin (если версия/плата не та или указан --fw)
  2b. Сброс mcconf/appconf на дефолты прошивки (как в мастере Setup Motors FOC)
  3. Загрузка app/motor XML через `VESC_Tool --setAppConf / --setMcConf` + проверка чтением обратно
  4. Автоопределение R / L / flux linkage (COMM_DETECT_APPLY_ALL_FOC, прошивка сама сохраняет результат)
  5. Автоопределение таблицы Холла (COMM_DETECT_HALL_FOC) и запись её в конфиг
  6. Ступенчатый тест на оборотах с контролем тока, напряжения, температуры и fault-кодов
  7. Отчёт: report_<uuid>_<время>.json + telemetry_<uuid>_<время>.csv

Направление правых моторов задаётся перестановкой фаз, m_invert_direction скрипт не пишет.

ВАЖНО: шаги 4-6 вращают мотор. Мотор должен быть свободен от нагрузки и закреплён.
Порт COM нельзя держать открытым одновременно в этом скрипте и в VESC Tool, закройте GUI VESC Tool.
"""
import argparse
import csv
import json
import re
import os
import struct
import subprocess
import threading
import sys
import time
import zlib
import xml.etree.ElementTree as ET
from datetime import datetime

import serial
import serial.tools.list_ports

# ---------- COMM id из bldc/datatypes.h (fw 6.05; на 7.00 с железом ещё не проверено) ----------
COMM_FW_VERSION = 0
COMM_SET_DUTY = 5
COMM_SET_CURRENT = 6
COMM_SET_RPM = 8
COMM_DETECT_HALL_FOC = 28
COMM_GET_VALUES_SELECTIVE = 50
COMM_DETECT_APPLY_ALL_FOC = 58

ST_VID, VESC_PID = 0x0483, 0x5740


# ---------- Транспорт VESC ----------
def crc16(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


class Vesc:
    def __init__(self, port):
        self.port = port
        self.ser = serial.Serial(port, 115200, timeout=0.05)

    def close(self):
        if self.ser.is_open:
            self.ser.close()

    def send(self, payload: bytes):
        n = len(payload)
        head = bytes([2, n]) if n < 256 else bytes([3]) + n.to_bytes(2, "big")
        self.ser.write(head + payload + crc16(payload).to_bytes(2, "big") + b"\x03")

    def _read(self, n, deadline):
        buf = b""
        while len(buf) < n and time.time() < deadline:
            buf += self.ser.read(n - len(buf))
        return buf if len(buf) == n else None

    def recv(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            s = self._read(1, deadline)
            if s not in (b"\x02", b"\x03"):
                continue
            ln = self._read(1 if s == b"\x02" else 2, deadline)
            if ln is None:
                return None
            ln = int.from_bytes(ln, "big")
            body = self._read(ln + 3, deadline)
            if body is None:
                return None
            payload, crc, end = body[:ln], int.from_bytes(body[ln:ln + 2], "big"), body[-1]
            if end == 3 and crc == crc16(payload):
                return payload
        return None

    def request(self, payload: bytes, expect_id: int, timeout=2.0):
        self.ser.reset_input_buffer()
        self.send(payload)
        deadline = time.time() + timeout
        while time.time() < deadline:
            p = self.recv(max(0.05, deadline - time.time()))
            if p and p[0] == expect_id:
                return p
        return None

    # --- команды ---
    def fw_version(self):
        p = self.request(bytes([COMM_FW_VERSION]), COMM_FW_VERSION)
        if not p:
            return None
        end = p.index(0, 3)
        return {"major": p[1], "minor": p[2], "hw": p[3:end].decode(errors="replace"),
                "uuid": p[end + 1:end + 13].hex()}

    def fw_prepare(self, raw: bytes):
        """Готовит образ так же, как VESC Tool. Возвращает (размер_для_стирания, данные_с_заголовком).
        Заголовок: [uint32 размер (0xCC<<24 если сжато)][uint16 crc]. Сжатие heatshrink, окно 13, упреждение 5."""
        if len(raw) > 6:
            size, crc = struct.unpack(">IH", raw[:6])
            if crc == crc16(raw[6:]) and (size & 0xFFFFFF) == len(raw) - 6:
                return len(raw) - 6, raw  # заголовок уже есть
        erase_size = len(raw)
        if 393208 < len(raw) < 700000:
            try:
                import heatshrink2
            except ImportError:
                raise RuntimeError("для цього файлу потрібна бібліотека: pip install heatshrink2")
            comp = heatshrink2.compress(raw, window_sz2=13, lookahead_sz2=5)
            if heatshrink2.decompress(comp, window_sz2=13, lookahead_sz2=5) != raw:
                raise RuntimeError("перевірка стиснення не пройшла (розпакування не збіглося)")
            if len(comp) > 393208:
                raise RuntimeError(f"після стиснення {len(comp)} байт, не вміщується в буфер прошивки")
            return erase_size, struct.pack(">IH", (0xCC << 24) | len(comp), crc16(comp)) + comp
        if len(raw) > 393208:
            raise RuntimeError("файл занадто великий для завантаження")
        return erase_size, struct.pack(">IH", len(raw), crc16(raw)) + raw

    def fw_upload(self, raw: bytes, progress=None):
        """Прошивка напрямую по протоколу VESC: стирание, запись, переход в бутлоадер."""
        erase_size, image = self.fw_prepare(raw)
        p = self.request(bytes([2]) + struct.pack(">I", erase_size), 2, timeout=60.0)
        if p is None:
            return "стирання буфера: немає відповіді за 60 с"
        if len(p) < 2 or p[1] != 1:
            return "стирання буфера: ESC повернув помилку"
        addr, total = 0, len(image)
        while addr < total:
            chunk = image[addr:addr + 384]
            if any(b != 0xFF for b in chunk):
                ok = False
                for _ in range(3):
                    p = self.request(bytes([3]) + struct.pack(">I", addr) + chunk, 3, timeout=3.0)
                    if p is not None and len(p) >= 2 and p[1] == 1:
                        ok = True
                        break
                if not ok:
                    return f"запис за зміщенням {addr}: немає підтвердження"
            addr += len(chunk)
            if progress:
                progress(addr, total)
        self.send(bytes([1]))  # COMM_JUMP_TO_BOOTLOADER
        return None

    def set_duty(self, duty):
        self.send(bytes([COMM_SET_DUTY]) + struct.pack(">i", int(duty * 100000)))

    def set_current_brake(self, amps):
        self.send(bytes([7]) + struct.pack(">i", int(amps * 1000)))

    def set_rpm(self, erpm):
        self.send(bytes([COMM_SET_RPM]) + struct.pack(">i", int(erpm)))

    def set_current(self, amps):
        self.send(bytes([COMM_SET_CURRENT]) + struct.pack(">i", int(amps * 1000)))

    def values(self):
        # биты маски: 0 T_fet, 2 I_motor, 3 I_in, 6 duty, 7 erpm, 8 Vin, 15 fault
        mask = sum(1 << b for b in (0, 2, 3, 6, 7, 8, 15))
        p = self.request(bytes([COMM_GET_VALUES_SELECTIVE]) + struct.pack(">I", mask),
                         COMM_GET_VALUES_SELECTIVE, 0.5)
        if not p:
            return None
        t_fet, i_m, i_in, duty, erpm, vin, fault = struct.unpack(">hiihihB", p[5:5 + 19])
        return {"t_fet": t_fet / 10, "i_motor": i_m / 100, "i_in": i_in / 100,
                "duty": duty / 1000, "erpm": erpm, "vin": vin / 10, "fault": fault}


def _controller_id(self):
    """VESC ID (controller_id) - бит 17 в COMM_GET_VALUES_SELECTIVE; None, если ESC не ответил."""
    p = self.request(bytes([COMM_GET_VALUES_SELECTIVE]) + struct.pack(">I", 1 << 17), COMM_GET_VALUES_SELECTIVE, 1.0)
    return p[5] if p and len(p) == 6 else None


Vesc.controller_id = _controller_id


def app_text_with_id(text, vesc_id):
    """app XML с заданным VESC ID: тег заменяется, а если его нет - добавляется."""
    tag = f"<controller_id>{int(vesc_id)}</controller_id>"
    text, n = re.subn(r"<controller_id>[^<]*</controller_id>", tag, text)
    return text if n else text.replace("</APPConfiguration>", f"    {tag}\n</APPConfiguration>")


def _load_defaults(self):
    """Как мастер Setup Motors FOC: берём дефолты у прошивки и записываем их обратно."""
    for get_id, set_id, name in ((15, 13, "mcconf"), (18, 16, "appconf")):
        p = self.request(bytes([get_id]), get_id, 5.0)
        if not p or len(p) < 100:
            return f"немає дефолтного {name}"
        if not self.request(bytes([set_id]) + p[1:], set_id, 8.0):
            return f"{name} не записано"
    return None


Vesc.load_defaults = _load_defaults


def find_port(explicit=None, wait=0):
    t0 = time.time()
    while True:
        if explicit:
            return explicit
        cands = [p.device for p in serial.tools.list_ports.comports()
                 if p.vid == ST_VID and p.pid == VESC_PID]
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            raise RuntimeError(f"Знайдено кілька VESC: {cands}. Вкажіть --port")
        if time.time() - t0 > wait:
            raise RuntimeError("ESC не знайдено по USB (VID 0483, PID 5740)")
        time.sleep(0.5)


def hw_matches(names, hw):
    """names: имена плат через запятую; достаточно совпадения с одним."""
    return any(n.strip().upper() in hw.upper() for n in names.split(",") if n.strip())


def fw_image_hw(raw):
    """Имя платы, зашитое в образ (строка org.vesc.<плата>), или None."""
    m = re.search(rb"org\.vesc\.([ -~]+)", raw)
    return m.group(1).decode() if m else None


# git-хэш сборки (есть внутри .bin) -> версия; проверено по github.com/vedderb/bldc, conf_general.h
KNOWN_BUILDS = {
    "b794314b": "6.00", "f7c2b34e": "6.02", "820e853e": "6.05", "94b305ec124b": "6.06",
    "a4388529522c": "7.00", "c835e9f10989": "7.00", "2a8de79a5f57": "7.00", "20cbb3626872": "7.00",
}


def fw_file_info(path):
    """Что за .bin: плата и версия. Версия - по git-хэшу сборки, иначе по имени файла (7_0_..., 6.05...), иначе ""."""
    with open(path, "rb") as f:
        raw = f.read()
    version, source = next(((v, "build") for h, v in KNOWN_BUILDS.items() if h.encode() in raw), ("", ""))
    if not version:
        m = re.search(r"(?<!\d)([3-9])[._](\d{1,2})(?!\d)", os.path.basename(path))
        if m:
            version, source = f"{m[1]}.{int(m[2]):02d}", "name"
    return {"file": os.path.basename(path), "hw": fw_image_hw(raw) or "", "version": version, "version_source": source,
            "crc": zlib.crc32(raw)}


# ---------- VESC Tool CLI и XML ----------
LOG_DIR = "."


def _run_tool(exe, port_args, args, timeout):
    log_path = os.path.abspath(os.path.join(LOG_DIR, f"vesctool_{int(time.time() * 1000)}.log"))
    r = subprocess.run([exe, *port_args, "--debugOutFile", log_path, *args],
                       capture_output=True, text=True, timeout=timeout)
    text = (r.stdout + r.stderr).strip()
    if os.path.exists(log_path):
        with open(log_path, errors="replace") as f:
            text = (text + "\n" + f.read()).strip()
    code = r.returncode & 0xFFFFFFFF if r.returncode < 0 else r.returncode
    return r.returncode == 0, f"код {code}: {text}"


def vesc_tool(exe, port, *args, timeout=180):
    """Запуск VESC Tool CLI. Windows-версия не печатает в консоль, поэтому берём --debugOutFile.
    Если VESC Tool не принял имя порта, повторяем без --vescPort (автоподключение к единственному ESC)."""
    time.sleep(1.5)  # дать Windows освободить COM-порт после закрытия в этом скрипте
    ok, text = _run_tool(exe, ["--vescPort", port], args, timeout)
    if not ok and "Invalid serial port" in text:
        time.sleep(1.0)
        ok, text2 = _run_tool(exe, [], args, timeout)
        text = text + "\n[повтор без --vescPort] " + text2
    return ok, text


def read_flat_xml(path):
    """Плоский XML VESC Tool: <имя>значение</имя>. Повторяющиеся теги: последний выигрывает."""
    out = {}
    for el in ET.parse(path).getroot():
        if el.tag != "ConfigVersion" and el.text is not None:
            out[el.tag] = el.text.strip()
    return out


def compare(expected, actual, tol=1e-3):
    bad = []
    for k, v in expected.items():
        a = actual.get(k)
        try:
            ok = a is not None and abs(float(a) - float(v)) <= tol * max(1.0, abs(float(v)))
        except ValueError:
            ok = a == v
        if not ok:
            bad.append(f"{k}: очікувалось {v}, в ESC {a}")
    return bad


STAGE_LABELS = {
    "s1_identify": "Ідентифікація", "s2_firmware": "Прошивка", "s2b_reset_defaults": "Скидання до дефолту",
    "s3_config": "Початкові налаштування", "s4_detect_foc": "Автовизначення R/L/flux", "s5_detect_hall": "Таблиця Холла",
    "s0_quick_params": "Параметри мотора", "s6a_app_none": "Застосунок на час тесту", "s6_run_test": "Тест зв'язки",
}


class Runner:
    def __init__(self, args, on_log=None, on_step=None, on_stage=None, on_progress=None, cancel=None):
        self.a = args
        self.on_log, self.on_step, self.on_stage, self.on_progress = on_log, on_step, on_stage, on_progress
        self.cancel = cancel or threading.Event()
        self.app_overridden = False
        self.config_loaded = False  # s3 записал XML: значит, в конце нужно вернуть лимиты тока
        self.final_limits_done = False
        self.app_backup = None      # быстрый тест: копия текущего app-конфига для возврата
        self.app_saved = ""         # app-конфиг, сохранённый прерванным тестом этого же ESC: сейчас на ESC мог остаться NoApp
        self.quick_poles = None     # быстрый тест: полюса/flux читаются из самого ESC
        self.quick_lam = None
        self.test_steps = []        # по каждой ступени: обороты, макс/средний ток
        self.expected = tuple(int(x) for x in args.fw_version.split("."))
        self.steps = []
        self.telemetry = []
        self.dev = {}
        self.vesc = None
        self.stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    def _say(self, text):
        if self.on_log:
            self.on_log(text)
        else:
            print(text)

    def step(self, name, status, detail=""):
        self._say(f"[{status:4}] {name}: {detail}")
        rec = {"step": name, "status": status, "detail": detail}
        self.steps.append(rec)
        if self.on_step:
            self.on_step(dict(rec))
        return status in ("PASS", "SKIP")

    def connect(self, wait=0):
        if self.vesc:  # не открывать порт второй раз (Windows: Access is denied)
            self.disconnect()
            time.sleep(0.5)
        port = find_port(self.a.port, wait)
        self.vesc = Vesc(port)
        return port

    def disconnect(self):
        if self.vesc:
            self.vesc.close()
            self.vesc = None

    def readback_mc(self, tag):
        path = os.path.join(self.a.out, f"mc_readback_{tag}_{self.stamp}.xml")
        self.disconnect()
        ok, log = vesc_tool(self.a.vesc_tool, self.port, "--getMcConf", path)
        return read_flat_xml(path) if ok and os.path.exists(path) else None

    def s0_quick_params(self):
        """Быстрый тест: ничего не пишем, только читаем из ESC число полюсов и flux (для пересчёта в об/мин и проверки достижимости)."""
        rb = self.readback_mc("quick") or {}
        try:
            self.quick_poles = int(float(rb["si_motor_poles"]))
        except (KeyError, ValueError):
            self.quick_poles = None
        try:
            lam = float(rb["foc_motor_flux_linkage"])
            self.quick_lam = lam if 0.0005 < lam < 0.2 else None
        except (KeyError, ValueError):
            self.quick_lam = None
        if not self.quick_poles:
            return self.step("Параметри мотора", "PASS", "не прочитано з ESC, полюси з XML (перевірку досяжності обертів вимкнено)")
        return self.step("Параметри мотора", "PASS",
                         f"полюсів {self.quick_poles}" + (f", flux {self.quick_lam * 1000:.2f} мВб" if self.quick_lam else ""))

    # ---- шаги ----
    def s1_identify(self):
        self.port = self.connect(wait=10)
        info = self.vesc.fw_version()
        if not info:
            return self.step("Ідентифікація", "FAIL", f"немає відповіді на {self.port}")
        self.dev = info
        ok = hw_matches(self.a.hw_name, info["hw"])
        return self.step("Ідентифікація", "PASS" if ok else "FAIL",
                         f"{info['hw']} fw {info['major']}.{info['minor']:02d} uuid {info['uuid']} {self.port}"
                         + ("" if ok else f" (очікувалась плата {self.a.hw_name})"))

    def s2_firmware(self):
        new_hw = self.a.fw_hw_name or self.a.hw_name  # имя платы, под которым ESC отвечает ПОСЛЕ прошивки
        need = (self.dev["major"], self.dev["minor"]) != self.expected or not hw_matches(new_hw, self.dev["hw"])
        if not (need or self.a.fw):
            return self.step("Прошивка", "SKIP", f"вже {self.a.fw_version} {self.dev['hw']}")
        if not self.a.fw:
            return self.step("Прошивка", "FAIL", f"на ESC не {self.a.fw_version} {new_hw}, вкажіть --fw файл.bin")
        with open(self.a.fw, "rb") as f:
            raw = f.read()
        img_hw = fw_image_hw(raw)
        if img_hw and not hw_matches(new_hw, img_hw):  # до любых записей в ESC
            return self.step("Прошивка", "FAIL", f"файл прошивки для плати {img_hw}, а очікується {new_hw}. Нічого не прошито")
        exe = self.a.vesc_tool
        if not self.a.no_bootloader:
            self.disconnect()
            ok, log = vesc_tool(exe, self.port, "--uploadBootloaderBuiltin", timeout=180)
            if not ok:
                return self.step("Прошивка", "FAIL", f"бутлоадер: {log[-600:]}")
            time.sleep(5)
            self.port = self.connect(wait=30)
            if not self.vesc.fw_version():
                return self.step("Прошивка", "FAIL", "після бутлоадера ESC не відповідає")
        if not self.vesc:
            self.port = self.connect(wait=10)

        def prog(done, total):
            if self.on_progress:
                self.on_progress(f"завантаження прошивки {100 * done // total}%")
            else:
                print(f"\r  завантаження {100 * done // total}%", end="", flush=True)

        err = self.vesc.fw_upload(raw, prog)
        if self.on_progress:
            self.on_progress("")
        else:
            print()
        self.disconnect()
        if err:
            return self.step("Прошивка", "FAIL", err)
        time.sleep(8)  # бутлоадер копирует прошивку и перезапускает ESC
        info = None
        t0 = time.time()
        while time.time() - t0 < 60 and not info:
            try:
                self.port = self.connect(wait=5)
                info = self.vesc.fw_version()
            except Exception:
                self.disconnect()
            if not info:
                self.disconnect()
                time.sleep(2)
        good = bool(info) and (info["major"], info["minor"]) == self.expected and \
            hw_matches(new_hw, info["hw"])
        if info:
            self.dev.update(info)
        return self.step("Прошивка", "PASS" if good else "FAIL",
                         ("бутлоадер+" if not self.a.no_bootloader else "") +
                         (f"fw {info['major']}.{info['minor']:02d} {info['hw']}" if info else "ESC не повернувся після прошивки (зачекайте хвилину і перевірте)"))

    def s2b_reset_defaults(self):
        if self.a.no_reset:
            return self.step("Скидання до дефолту", "SKIP", "--no-reset")
        self.connect()
        err = self.vesc.load_defaults()
        return self.step("Скидання до дефолту", "FAIL" if err else "PASS", err or "mcconf і appconf = дефолти прошивки")

    def _overlay_mc(self, step_name, tags, tag):
        """Читает ПОЛНЫЙ конфиг из ESC, меняет только указанные теги и пишет обратно (результаты детекта, таблица Холла,
        сторона и т.д. не затрагиваются), затем проверяет чтением обратно."""
        before = os.path.join(self.a.out, f"mc_{tag}_before_{self.stamp}.xml")
        self.disconnect()
        ok, log = vesc_tool(self.a.vesc_tool, self.port, "--getMcConf", before)
        if not (ok and os.path.exists(before)):
            return self.step(step_name, "FAIL", f"не вдалося прочитати конфіг з ESC: {log[-300:]}")

        def same(x, y):
            try:
                return abs(float(x) - float(y)) <= 1e-3 * max(1.0, abs(float(y)))
            except (TypeError, ValueError):
                return x == y
        cur = read_flat_xml(before)
        todo = {k: v for k, v in tags.items() if not same(cur.get(k), v)}
        if not todo:
            return self.step(step_name, "PASS", f"{len(tags)} параметрів вже відповідають XML")
        text = open(before, encoding="utf-8").read()
        missing = []
        for k, v in todo.items():
            text, n = re.subn(rf"<{re.escape(k)}>[^<]*</{re.escape(k)}>", lambda m, k=k, v=v: f"<{k}>{v}</{k}>", text)
            if n == 0:
                missing.append(k)
        if missing:
            return self.step(step_name, "FAIL", f"тегів немає в конфігу ESC: {', '.join(missing)}")
        after = os.path.join(self.a.out, f"mc_{tag}_set_{self.stamp}.xml")
        with open(after, "w", encoding="utf-8") as f:
            f.write(text)
        ok, log = vesc_tool(self.a.vesc_tool, self.port, "--setMcConf", after)
        if not ok:
            return self.step(step_name, "FAIL", f"--setMcConf: {log[-300:]}")
        rb = self.readback_mc(tag)
        if rb is None:
            return self.step(step_name, "FAIL", "не вдалося прочитати конфіг назад")
        bad = compare(tags, rb)
        return self.step(step_name, "FAIL" if bad else "PASS",
                         "; ".join(bad) if bad else f"записано {len(todo)} з {len(tags)} параметрів, решта вже збігалася")

    def s3_config(self):
        """До калібрування застосовуємо лише foc_phase_filter_enable=0 (як у майстрі VESC Tool — без попередніх налаштувань).
        Калібрування перезаписує ліміти струму, тому весь набір із XML застосовується в кінці (apply_final_settings)."""
        tags = read_flat_xml(self.a.mc_xml) if self.a.initial_full else {}
        tags["foc_phase_filter_enable"] = "0"  # перед калібруванням фільтр фаз завжди вимкнений, незалежно від XML
        r = self._overlay_mc("Початкові налаштування", tags, "initial")
        self.config_loaded = True  # навіть при збої: у кінці все одно спробуємо застосувати повний набір
        return r

    def apply_final_settings(self):
        """Після калібрування, тесту й повернення лімітів: усі налаштування мотора з XML поверх результатів детекту."""
        self.final_limits_done = True
        tags = read_flat_xml(self.a.mc_xml)
        if not tags:
            return self.step("Фінальні налаштування", "FAIL", "у motor XML немає параметрів")
        return self._overlay_mc("Фінальні налаштування", tags, "final")

    def s4_detect_foc(self):
        mc = read_flat_xml(self.a.mc_xml)
        args = [float(self.a.max_power_loss), float(mc.get("l_in_current_min", 0)),
                float(mc.get("l_in_current_max", 0)), float(mc.get("foc_openloop_rpm", 0)),
                float(mc.get("foc_sl_erpm", 0))]
        self.connect()
        payload = bytes([COMM_DETECT_APPLY_ALL_FOC, 0]) + b"".join(struct.pack(">i", int(x * 1000)) for x in args)
        p = self.vesc.request(payload, COMM_DETECT_APPLY_ALL_FOC, timeout=240)
        if not p:
            return self.step("Автовизначення R/L/flux", "FAIL", "немає відповіді (таймаут)")
        res = struct.unpack(">h", p[1:3])[0]
        if res < 0:
            self.vesc.set_current(0)
            txt = f"fault-код ESC {res + 100}" if res < -1 else "детект не вдався (код -1)"
            return self.step("Автовизначення R/L/flux", "FAIL", txt)
        rb = self.readback_mc("after_detect")
        r, l, lam = (float((rb or {}).get(k, 0)) for k in
                     ("foc_motor_r", "foc_motor_l", "foc_motor_flux_linkage"))
        ok = r > 0 and l > 0 and lam > 0
        self.dev["motor"] = {"R_ohm": r, "L_H": l, "lambda_Wb": lam}
        try:  # третий этап автоопределения (как в мастере Setup Motors FOC) — это и есть определение Холлов
            self.hall_from_apply = [int(float((rb or {}).get(f"foc_hall_table__{i}", -1))) for i in range(8)]
        except ValueError:
            self.hall_from_apply = None
        return self.step("Автовизначення R/L/flux", "PASS" if ok else "FAIL",
                         f"R={r * 1000:.1f} мОм, L={l * 1e6:.1f} мкГн, flux={lam * 1000:.3f} мВб")

    @staticmethod
    def _hall_ok(table):
        valid = table[1:7] if table and len(table) == 8 else []
        return len(valid) == 6 and all(0 <= v != 255 for v in valid) and len(set(valid)) == 6

    def _hall_report(self, table, source):
        ang = sorted(table[1:7])
        gaps = [ang[i + 1] - ang[i] for i in range(5)] + [ang[0] + 200 - ang[5]]
        deg = [round(g * 360 / 200) for g in gaps]
        note = f"; проміжки між станами, град: {deg} (ідеал ~60)"
        if max(deg) > 90 or min(deg) < 30:
            note += " - нерівномірно, виміряйте з більшим --hall-current або перевірте датчики"
        self.dev["hall_table"], self.dev["hall_gaps_deg"] = table, deg
        return self.step("Таблиця Холла", "PASS", f"{source}: {table}{note}")

    def s5_detect_hall(self):
        """Холли визначає стандартне автовизначення (COMM_DETECT_APPLY_ALL_FOC), як у майстрі VESC Tool.
        Окремого тесту Холлів немає: тут лише перевіряємо таблицю, яку записала прошивка."""
        table = getattr(self, "hall_from_apply", None)
        if self._hall_ok(table):
            return self._hall_report(table, "визначена автовизначенням")
        return self.step("Таблиця Холла", "FAIL",
                         f"автовизначення не дало валідну таблицю: {table}. Перевірте дроти датчиків Холла (5 В, GND, H1-H3)")

    def s6a_app_none(self):
        """На время теста отключаем приложение (NoApp): PPM-приложение перебивает команды теста."""
        try:
            ver = ET.parse(self.a.app_xml).getroot().findtext("ConfigVersion", "4")
        except Exception:  # быстрый тест может идти без XML
            ver = "4"
        path = os.path.join(self.a.out, f"app_none_{self.stamp}.xml")
        with open(path, "w") as f:
            f.write(f'<?xml version="1.0" encoding="UTF-8"?>\n<APPConfiguration>\n  <ConfigVersion>{ver}</ConfigVersion>\n'
                    f'  <app_to_use>0</app_to_use>\n</APPConfiguration>\n')
        self.disconnect()
        if self.a.quick:  # настройки не трогаем: запоминаем текущий app-конфиг и вернём его после теста
            bpath = os.path.join(self.a.out, f"app_backup_{self.stamp}.xml")
            okb, logb = vesc_tool(self.a.vesc_tool, self.port, "--getAppConf", bpath)
            if not (okb and os.path.exists(bpath)):
                return self.step("Застосунок на час тесту", "SKIP",
                                 f"не вдалося прочитати app-конфіг, залишено як є (PPM може заважати): {logb[-200:]}")
            self.app_backup = bpath
            if self.app_saved and os.path.isfile(self.app_saved) and read_flat_xml(bpath).get("app_to_use") == "0":
                self.app_backup = self.app_saved
        ok, log = vesc_tool(self.a.vesc_tool, self.port, "--setAppConf", path)
        if ok:
            self.app_overridden = True
        return self.step("Застосунок на час тесту", "PASS" if ok else "FAIL",
                         "NoApp (app_to_use=0)" if ok else log[-300:])

    def restore_app(self):
        """Возвращаем рабочий app-конфиг из --app-xml (например PPM)."""
        self.disconnect()
        src = self.app_backup or self.a.app_xml
        vesc_id = 0 if self.app_backup else self.a.vesc_id  # быстрый тест ID не меняет
        if vesc_id:
            with open(src, encoding="utf-8") as f:
                text = app_text_with_id(f.read(), vesc_id)
            src = os.path.join(self.a.out, f"app_id_{self.stamp}.xml")
            with open(src, "w", encoding="utf-8") as f:
                f.write(text)
        ok, log = vesc_tool(self.a.vesc_tool, self.port, "--setAppConf", src)
        if ok:
            self.app_overridden = False
            if not self.app_backup:  # повний режим: перевіряємо, що app XML справді записався (PPM, median filter...)
                path = os.path.join(self.a.out, f"app_readback_{self.stamp}.xml")
                okr, logr = vesc_tool(self.a.vesc_tool, self.port, "--getAppConf", path)
                if not (okr and os.path.exists(path)):
                    return self.step("Повернення застосунку", "FAIL", f"записано, але не вдалося прочитати назад: {logr[-300:]}")
                bad = compare(read_flat_xml(src), read_flat_xml(path))
                if bad:
                    return self.step("Повернення застосунку", "FAIL", "; ".join(bad))
        return self.step("Повернення застосунку", "PASS" if ok else "FAIL",
                         "app-конфіг відновлено" + (f", VESC ID {vesc_id}" if vesc_id else "") if ok else f"НЕ ВІДНОВЛЕНО, завантажте вручну {src}: {log[-300:]}")

    def _drive(self, cmd, secs, tag):
        """Держит команду secs секунд, пишет телеметрию, следит за пределами. Возвращает (сэмплы, причина_остановки)."""
        lim, t0, samples = self.a, time.time(), []
        while time.time() - t0 < secs:
            if self.cancel.is_set():
                return samples, "зупинено оператором"
            cmd()
            s = self.vesc.values()
            if not s:
                continue
            s.update(t=round(time.time() - t0, 2), target=tag, step=tag)
            self.telemetry.append(s)
            samples.append(s)
            why = None
            if s["fault"]:
                why = f"fault {s['fault']}"
            elif abs(s["i_motor"]) > lim.test_max_current:
                why = f"струм мотора {s['i_motor']} А > {lim.test_max_current}"
            elif s["t_fet"] > lim.fet_temp_max:
                why = f"T_fet {s['t_fet']} > {lim.fet_temp_max}"
            elif s["vin"] < lim.vin_min:
                why = f"просадка Vin {s['vin']} В"
            if why:
                return samples, why
            time.sleep(0.05)
        return samples, None

    def _rec(self, label, samples, avg_erpm, poles):
        """Итог ступени: обороты и ток. Максимум — по всей ступени (с разгоном), среднее — по установившемуся участку (последняя секунда)."""
        tail = [x for x in samples if x["t"] > self.a.hold - 1.0] or samples

        def mx(k):
            return round(max((abs(x[k]) for x in samples), default=0.0), 1)

        def av(k):
            return round(sum(abs(x[k]) for x in tail) / max(1, len(tail)), 1)
        rec = {"target": label, "erpm": round(avg_erpm), "rpm": round(avg_erpm / (poles / 2)),
               "i_motor_max": mx("i_motor"), "i_motor_avg": av("i_motor"),
               "i_in_max": mx("i_in"), "i_in_avg": av("i_in")}
        self.test_steps.append(rec)
        self.dev["test_steps"] = self.test_steps
        return rec

    def _stop(self, tag):
        """Торможение малым током до остановки (до 6 с), чтобы не реверсировать на ходу."""
        t0 = time.time()
        while time.time() - t0 < 6:
            self.vesc.set_current_brake(self.a.stop_brake_current)
            s = self.vesc.values()
            if s and abs(s["erpm"]) < 150:
                break
            time.sleep(0.05)
        self.vesc.set_current(0)
        time.sleep(0.3)

    def s6_run_test(self):
        self.connect()
        try:
            poles = self.quick_poles or int(read_flat_xml(self.a.mc_xml).get("si_motor_poles", 2))
        except Exception:
            poles = 2
        lim = self.a
        v0 = self.vesc.values()
        if not v0:
            return self.step("Тест зв'язки", "FAIL", "немає телеметрії")
        if not (lim.vin_min <= v0["vin"] <= lim.vin_max):
            return self.step("Тест зв'язки", "FAIL", f"Vin={v0['vin']} В поза {lim.vin_min}..{lim.vin_max}")
        if v0["fault"]:
            return self.step("Тест зв'язки", "FAIL", f"fault {v0['fault']} до старту")
        lam = (self.dev.get("motor") or {}).get("lambda_Wb") or self.quick_lam
        problems, summary = [], []
        try:
            if lim.test_mode == "duty":
                res = []  # (duty, ожидаемые, среднее вперёд, среднее назад, ток макс)
                for d in lim.test_duty:
                    got, imax_d, exp_d = {}, 0.0, None
                    for sign in (1, -1):
                        cmd_d = sign * d
                        samples, why = self._drive(lambda: self.vesc.set_duty(cmd_d), lim.hold, f"duty{cmd_d:+.3f}")
                        if why:
                            problems.append(f"duty {cmd_d:+.2f}: {why}")
                            return self.step("Тест зв'язки", "FAIL", "; ".join(problems))
                        tail = [x for x in samples if x["t"] > lim.hold - 1.0] or samples
                        got[sign] = sum(x["erpm"] for x in tail) / max(1, len(tail))
                        self._rec(f"duty {cmd_d:+.2f}", samples, got[sign], poles)
                        imax_d = max(imax_d, max((abs(x["i_motor"]) for x in tail), default=0.0))
                        vin = sum(x["vin"] for x in tail) / max(1, len(tail))
                        # без нагрузки: обороты ~ напряжение фазы / flux (трение и мёртвое время дают постоянный недобор)
                        exp_d = d * vin / 1.7320508 / lam * 60 / 6.2831853 if lam else None
                        self._stop(f"stop{cmd_d:+.3f}")
                    res.append((d, exp_d, got[1], got[-1], imax_d))
                    summary.append(f"duty ±{d:.2f}: {got[1]:.0f} / {got[-1]:.0f} ерпм "
                                   f"({got[1] / (poles / 2):.0f} об/хв), I<={imax_d:.1f} А"
                                   + (f", розрахунок ~{exp_d:.0f}" if exp_d else ""))
                # --- оценка по всей лесенке ---
                prev = 0.0
                for i, (d, exp_d, pos, neg, _) in enumerate(res):
                    if pos < 50 or neg > -50:
                        problems.append(f"duty {d:.2f}: напрямок/старт ({pos:.0f}, {neg:.0f})")
                    hi, lo = max(abs(pos), abs(neg)), min(abs(pos), abs(neg))
                    if hi > 100 and lo / hi < lim.test_symmetry:
                        problems.append(f"duty {d:.2f}: несиметрично вперед/назад ({pos:.0f}/{neg:.0f})")
                    avg_abs = (abs(pos) + abs(neg)) / 2
                    if avg_abs <= prev:
                        problems.append(f"duty {d:.2f}: оберти не зросли ({avg_abs:.0f} <= {prev:.0f})")
                    prev = avg_abs
                    if exp_d and avg_abs > 1.5 * exp_d:
                        problems.append(f"duty {d:.2f}: оберти вищі за розрахунок ({avg_abs:.0f} > {1.5 * exp_d:.0f})")
                d, exp_d, pos, neg, _ = res[-1]
                if exp_d and (abs(pos) + abs(neg)) / 2 < lim.test_min_ratio * exp_d:
                    problems.append(f"duty {d:.2f}: на верхній ступені {(abs(pos) + abs(neg)) / 2:.0f} ерпм "
                                    f"< {lim.test_min_ratio:.0%} від розрахункових {exp_d:.0f}")
            else:
                if lam:
                    vin0 = v0["vin"]
                    emax = 0.95 * vin0 / 1.7320508 / lam * 60 / 6.2831853  # потолок оборотов по напряжению (duty 95%)
                    too_high = [t for t in lim.test_erpm if t > 0.9 * emax]
                    if too_high:
                        return self.step("Тест зв'язки", "FAIL",
                                         f"при Vin={vin0:.1f} В без навантаження максимум ~{emax:.0f} ерпм, "
                                         f"цілі {too_high} недосяжні (потрібен запас 10%). Зарядіть акумулятор або знизьте --test-erpm")
                for t in lim.test_erpm:
                    for tgt in (t, -t):
                        samples, why = self._drive(lambda: self.vesc.set_rpm(tgt), lim.hold, f"rpm{tgt:+d}")
                        if why:
                            problems.append(f"{tgt} ерпм: {why}")
                            return self.step("Тест зв'язки", "FAIL", "; ".join(problems))
                        tail = [x["erpm"] for x in samples if x["t"] > lim.hold - 1.0] or [0]
                        avg = sum(tail) / len(tail)
                        r = self._rec(f"{tgt:+d} ерпм", samples, avg, poles)
                        summary.append(f"{tgt}→{avg:.0f} ({avg / (poles / 2):.0f} об/хв), "
                                       f"I мотора макс/сер {r['i_motor_max']}/{r['i_motor_avg']} А, "
                                       f"I батареї макс/сер {r['i_in_max']}/{r['i_in_avg']} А")
                        if abs(avg - tgt) > max(300, 0.2 * abs(tgt)):
                            problems.append(f"ціль {tgt} ерпм не досягнуто: {avg:.0f}")
                        self._stop(f"stop{tgt:+d}")
        finally:
            self.vesc.set_current(0)
        return self.step("Тест зв'язки", "FAIL" if problems else "PASS",
                         "; ".join(problems + summary) if problems else "; ".join(summary))

    def finish(self):
        uid = self.dev.get("uuid", "unknown")
        base = "_".join(x for x in (self.a.vehicle, uid, self.stamp) if x)
        overall = all(s["status"] in ("PASS", "SKIP") for s in self.steps)
        with open(os.path.join(self.a.out, f"report_{base}.json"), "w", encoding="utf-8") as f:
            json.dump({"vehicle": self.a.vehicle, "device": self.dev, "overall": "PASS" if overall else "FAIL", "steps": self.steps},
                      f, ensure_ascii=False, indent=2)
        if self.telemetry:
            with open(os.path.join(self.a.out, f"telemetry_{base}.csv"), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(self.telemetry[0].keys()))
                w.writeheader()
                w.writerows(self.telemetry)
        if self.test_steps:
            with open(os.path.join(self.a.out, f"currents_{base}.csv"), "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=list(self.test_steps[0].keys()), delimiter=";")
                w.writeheader()
                w.writerows(self.test_steps)
        self._say(f"\nПІДСУМОК: {'PASS' if overall else 'FAIL'}  (звіт у {self.a.out})")
        self.overall = overall
        return overall

    def run(self):
        global LOG_DIR
        os.makedirs(self.a.out, exist_ok=True)
        LOG_DIR = self.a.out
        need_files = (("VESC Tool", self.a.vesc_tool),) if self.a.quick else (
            ("VESC Tool", self.a.vesc_tool), ("motor XML", self.a.mc_xml),
            ("app XML", self.a.app_xml), ("прошивка --fw", self.a.fw))
        for label, path in need_files:
            if path and not os.path.isfile(path):
                self.step("Перевірка файлів", "FAIL", f"не знайдено {label}: {path}")
                return self.finish()
        if self.a.quick:  # только идентификация + тест: без прошивки, сброса, загрузки настроек и калибровок
            stages = [self.s1_identify, self.s0_quick_params, self.s6a_app_none, self.s6_run_test]
        else:
            stages = [self.s1_identify, self.s2_firmware, self.s2b_reset_defaults, self.s3_config]
        if not self.a.skip_detect and not self.a.quick:
            stages += [self.s4_detect_foc, self.s5_detect_hall]
        if not self.a.quick:
            if not self.a.skip_test:
                if not self.a.keep_app_in_test:
                    stages += [self.s6a_app_none]
                stages += [self.s6_run_test]
        try:
            for st in stages:
                if self.cancel.is_set():
                    self.step("Зупинено оператором", "FAIL", "серію перервано")
                    break
                if self.on_stage:
                    self.on_stage(STAGE_LABELS.get(st.__name__, st.__name__))
                if st in (self.s4_detect_foc, self.s5_detect_hall, self.s6_run_test) and not self.a.yes:
                    if input("Мотор вільний і закріплений? Зараз він обертатиметься. Enter - продовжити, q - скасувати: ").lower() == "q":
                        self.step("Скасування", "FAIL", "користувач")
                        break
                if not st():
                    break
        except Exception as e:
            self.step("Виняток", "FAIL", repr(e))
        finally:
            try:
                if self.vesc:
                    self.vesc.set_current(0)
            except Exception:
                pass
            self.disconnect()
            if self.on_stage:
                self.on_stage("Завершення")
            full = self.config_loaded and not self.a.quick
            if full and not self.final_limits_done:
                try:
                    self.apply_final_settings()
                except Exception as e:
                    self.step("Фінальні налаштування", "FAIL", repr(e))
            if self.app_overridden or full:  # у повному режимі app-конфіг (PPM) вперше застосовується тут
                try:
                    self.restore_app()
                except Exception as e:
                    self.step("Повернення застосунку", "FAIL", repr(e))
        return self.finish()


def build_parser():
    ap = argparse.ArgumentParser(description="Прошивка/настройка/тест FSESC75200 (VESC 7.00)")
    ap.add_argument("--vesc-tool", required=True, help=r'путь к VESC_Tool.exe')
    ap.add_argument("--mc-xml", required=True)
    ap.add_argument("--app-xml", required=True)
    ap.add_argument("--vehicle", default="", help="номер борта, напр. S0123 (пишется в отчёт)")
    ap.add_argument("--vesc-id", type=int, default=0, choices=range(0, 254), metavar="0..253", help="VESC ID (controller_id) по месту мотора; 0 = не менять")
    ap.add_argument("--fw-version", default="7.00", help="ожидаемая версия прошивки после прошивки, напр. 7.00")
    ap.add_argument("--hw-name", default="75_300_R2,Flipsky_75",
                    help="допустимые имена подключённой платы через запятую (75_300_R2 и Flipsky_75 - варианты прошивки одной платы)")
    ap.add_argument("--fw-hw-name", default="", help="имя платы в файле прошивки и в ESC после неё (пусто = любое из --hw-name)")
    ap.add_argument("--fw", help="файл прошивки .bin (7_0_75300_R2_VESC_default_no_hw_limits.bin); если задан, прошивает всегда")
    ap.add_argument("--no-bootloader", action="store_true", help="не шить бутлоадер перед прошивкой")
    ap.add_argument("--no-reset", action="store_true", help="не сбрасывать конфиг на дефолт")
    ap.add_argument("--port", help="например COM5 (по умолчанию автопоиск)")
    ap.add_argument("--out", default="reports")
    ap.add_argument("--skip-detect", action="store_true")
    ap.add_argument("--skip-test", action="store_true")
    ap.add_argument("--initial-full", action="store_true",
                    help="до калібрування застосувати весь motor XML (за замовчуванням — лише foc_phase_filter_enable, решта — в кінці)")
    ap.add_argument("--quick", action="store_true",
                    help="быстрый тест: только идентификация и тест на --test-erpm, без прошивки/настроек/калибровок")
    ap.add_argument("--yes", action="store_true", help="не спрашивать подтверждение перед вращением")
    ap.add_argument("--max-power-loss", type=float, default=50.0, help="Вт при измерении R/L")
    ap.add_argument("--hall-current", type=float, default=20.0, help="А при определении Холлов")
    ap.add_argument("--keep-app-in-test", action="store_true",
                    help="не отключать приложение (PPM и т.п.) на время теста")
    ap.add_argument("--test-mode", choices=["duty", "rpm"], default="rpm",
                    help="duty = команда по напряжению (скважности), rpm = по скорости")
    ap.add_argument("--test-duty", type=lambda s: [float(x) for x in s.split(",")], default=[0.05, 0.10, 0.15],
                    help="ступени скважности, напр. 0.05,0.10,0.15")
    ap.add_argument("--test-min-ratio", type=float, default=0.6,
                    help="верхняя ступень: минимум від розрахункових оборотов (доля)")
    ap.add_argument("--test-symmetry", type=float, default=0.75,
                    help="минимальное отношение оборотов назад/вперёд")
    ap.add_argument("--stop-brake-current", type=float, default=5.0, help="А тормозного тока между ступенями")
    ap.add_argument("--test-erpm", type=lambda s: [int(x) for x in s.split(",")], default=[4000, 8000, 16000])
    ap.add_argument("--hold", type=float, default=4.0, help="с на ступень")
    ap.add_argument("--test-max-current", type=float, default=40.0, help="А мотора, выше = аварийная остановка")
    ap.add_argument("--fet-temp-max", type=float, default=70.0)
    ap.add_argument("--vin-min", type=float, default=44.0, help="16S LiFePO4: отсечка 44.8 В")
    ap.add_argument("--vin-max", type=float, default=58.4)
    return ap


def main():
    sys.exit(0 if Runner(build_parser().parse_args()).run() else 1)


if __name__ == "__main__":
    main()
