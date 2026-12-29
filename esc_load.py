#!/usr/bin/env python3
"""
Навантажувальний стенд: окремий від прошивки розділ станції.

Стенд: випробуваний мотор зі СВОЇМ ESC <-> навантажувальний мотор з ESC, на DC-шині якого стоїть ТЕН у воді.
Струм рекуперації навантаження постійний (заданий у його налаштуваннях), станція ним НЕ керує. Ступені тесту - відсотки
від максимальних обертів. Для кожної ступені всі мотори отримують ОДНАКОВУ напругу (розраховану для типового мотора),
а не однакові оберти: на борту газ працює в режимі Duty Cycle, і різниця обертів за однакової напруги - це те, що тягне
борт убік. Duty рахується від поточної напруги батареї, тому її заряд на порівняння не впливає.

Сторони. Праві мотори підключені з двома переставленими дротами, програмний реверс не використовується: він поводиться
інакше, ніж перестановка фаз. Тому повний тест має два етапи, обидва з додатним duty: з дротами своєї сторони, потім пауза,
оператор переставляє дроти, станція калібрує Холли, і мотор випробовується з дротами іншої сторони. Наприкінці дроти
повертаються, їх положення перевіряється за Холлами, і лише тоді ESC отримує початкову таблицю та PPM.

Рух назад. На борту «назад» - це від'ємний duty з тими самими дротами, тому він перевіряється окремо, для кожного положення дротів:
ті самі ступені назад, малий газ і рушання з місця в обидва боки. Усі ці виміри беруть участь у підборі місць.
"""
import csv
import glob
import io
import itertools
import json
import math
import os
import random
import re
import struct
import threading
import time
from datetime import datetime, timedelta

import esc_commission as ec
import esc_logs

PLACES = ("FL", "FR", "RL", "RR")
LEFT = ("FL", "RL")
NAMES, VESC_IDS = esc_logs.UNIT_NAMES, esc_logs.VESC_IDS
RUN_RE = re.compile(r"^(\d{8}_\d{6})_(FL|FR|RL|RR)_[0-9A-Za-z]+$")
VEH_RE = re.compile(r"^S\d{4}$")
NOM_LAM, NOM_R, NOM_I, MAX_DUTY = 0.0118, 0.045, 25.0, 0.95  # типовий мотор борту: з нього рахується напруга ступені
W_AXLE = 0.5  # вага різниці на осі. Струм у підборі не бере участі: на стенді він плаває на 2-3 % навіть у того самого мотора
HALL_AVG, HALL_MAX = 14, 30  # допуски порівняння таблиць Холла, 1/200 оберту: середнє та для одного стану; стани стоять через ~33
SIDE_UA = {"L": "лівої", "R": "правої"}

DEFAULTS = {
    "speeds": "50,80,100", "warmup": 10.0, "step_time": 8.0, "measure_time": 3.0, "ramp": 0.15,
    "max_current": 80.0, "max_erpm": 22000.0, "min_load_current": 12.0, "fet_temp_max": 70.0, "vin_min": 44.5, "vin_max": 58.4,
    "min_gain": 0.3, "hall_current": 10.0, "back": 1.0,
}
LIMITS = {"warmup": (0, 120), "step_time": (3, 60), "measure_time": (1, 30), "ramp": (0.02, 0.5), "max_current": (5, 150), "max_erpm": (1000, 100000),
          "min_load_current": (0, 100), "fet_temp_max": (40, 90), "vin_min": (20, 60), "vin_max": (30, 75),
          "min_gain": (0, 5), "hall_current": (2, 40), "back": (0, 1)}
LOW_GAS, LOW_TIME, LOW_MEASURE = (5, 10, 20), 4.0, 2.0  # малий газ, % duty від батареї 51,2 В: тут ESC працює за датчиками Холла
START_GAS, START_RAMP, START_TIME, STARTS = 15, 1 / 0.7, 1.5, 3  # рушання: газ, швидкість наростання як у PPM (0,7 с на повний хід), с, разів у кожен бік
WAY_UA = {1: "вперед", -1: "назад"}
BACK_TOL, LOW_TOL, START_TOL = 1.0, 5.0, 0.15  # помітна різниця вперед/назад: ступені й малий газ, %; рушання, с


def parse_speeds(text):
    try:
        vals = sorted({round(float(x)) for x in str(text).replace(";", ",").replace("%", "").split(",") if x.strip()})
    except ValueError:
        vals = []
    if not vals or len(vals) > 6 or vals[0] < 20 or vals[-1] > 100:
        raise ValueError("ступені: від 1 до 6 чисел від 20 до 100 %, через кому")
    return vals


def step_voltage(pct, max_erpm):
    """Фазна напруга, з якою типовий мотор під навантаженням дає pct % від max_erpm."""
    return NOM_LAM * pct / 100 * max_erpm * math.pi / 30 + NOM_I * NOM_R


def low_voltage(pct):
    """Фазна напруга малого газу: duty pct % від номінальної батареї 16S."""
    return pct / 100 * 51.2 / math.sqrt(3)


def clean_config(new, base):
    """Перевірені налаштування або ValueError із поясненням."""
    out = dict(base)
    if "speeds" in new:
        out["speeds"] = ",".join(str(v) for v in parse_speeds(new["speeds"]))
    for k, (lo, hi) in LIMITS.items():
        if k in new:
            try:
                v = float(str(new[k]).replace(",", "."))
            except ValueError:
                raise ValueError(f"{k}: потрібне число")
            if not lo <= v <= hi:
                raise ValueError(f"{k}: допустимо від {lo} до {hi}")
            out[k] = v
    if out["measure_time"] > out["step_time"] - 1:
        raise ValueError("час вимірювання має бути хоча б на 1 с менший за час ступеня")
    if out["vin_min"] >= out["vin_max"]:
        raise ValueError("мінімальна напруга має бути меншою за максимальну")
    return out


def side_of(place):
    return "L" if place in LEFT else "R"


def hall_dev(vals, center=0.0):
    """Відхилення від center на колі з 200 поділок: (середнє квадратичне, найбільше)."""
    d = [abs((v - center + 100) % 200 - 100) for v in vals]
    return math.sqrt(sum(x * x for x in d) / len(d)), max(d)


def hall_relation(a, b):
    """Як дроти таблиці b стоять відносно a: same - так само, mirror - дві фази переставлено, shift - усі три по колу, other - незрозуміло.
    Шість станів оцінюються разом: окремий стан залежить від струму вимірювання й тертя, а чужа проводка дає середнє відхилення понад 35."""
    def center(vals):
        return math.atan2(sum(math.sin(v * math.pi / 100) for v in vals), sum(math.cos(v * math.pi / 100) for v in vals)) * 100 / math.pi

    def close(vals, c):
        avg, top = hall_dev(vals, c)
        return avg <= HALL_AVG and top <= HALL_MAX
    diff, summ = [y - x for x, y in zip(a[1:7], b[1:7])], [y + x for x, y in zip(a[1:7], b[1:7])]
    if close(diff, 0):
        return "same"
    if close(summ, center(summ)):
        return "mirror"
    return "shift" if abs(center(diff)) > 33 and close(diff, center(diff)) else "other"


# ---------- прогін ----------
class Clock:
    now = staticmethod(time.time)
    sleep = staticmethod(time.sleep)


class LoadRunner(ec.Runner):
    """Один мотор під навантаженням. Прошивку не змінює. PPM вимикає на час тесту й повертає; у двосторонньому тесті таблиця Холла
    на час другого етапу замінюється каліброваною для переставлених дротів, потім повертається початкова."""
    clock = Clock

    def __init__(self, args, cfg, place, swap, **hooks):
        super().__init__(args, **hooks)
        self.c, self.place, self.swap = cfg, place, swap
        self.side = side_of(place)       # з дротами якої сторони мотор підключений зараз
        self.wait, self.go = None, threading.Event()  # пауза: {"kind": "swap"|"back", "message"} та натискання «Продовжити»
        self.unsafe = False              # дроти могли переставити, а повернення ще не перевірено: PPM не вмикати
        self.on_unsafe = lambda flag: None
        self.mc0, self.hall0 = {}, None  # hall0 - таблиця з ESC, її повертаємо наприкінці
        self.hall_ref = None             # та сама проводка, виміряна на стенді: з нею порівнюємо після роботи з дротами
        self.results, self.warnings, self.sample = [], [], None
        self.energy, self.t0, self.dir, self.duty_set = 0.0, 0.0, 1, 0.0
        self.way, self.extra, self.starts = 1, [], []  # 1 - вперед, -1 - назад; ступені назад і малий газ; рушання
        self.R = None
        self.vin, self.engaged = 0.0, False
        self.on_save = lambda stage: None  # станція записує стан на диск: після збою ПК тест можна продовжити
        self.resume, self.resume_stage = None, ""  # "go" - продовжити перерваний тест, "drop" - лише повернути дроти й налаштування

    SAVED = ("stamp", "side", "hall0", "hall_ref", "mc0", "dev", "quick_poles", "quick_lam", "R", "results", "warnings", "steps", "telemetry", "energy", "app_backup", "extra", "starts")

    def state(self):
        return {k: getattr(self, k) for k in self.SAVED}

    def load_state(self, d, mode):
        for k in self.SAVED:
            if k in d:  # журнал міг записати старіший випуск станції
                setattr(self, k, d[k])
        # PPM ще вимкнено, положення дротів невідоме: доки його не перевірено, PPM не вмикати
        self.resume, self.app_overridden, self.unsafe = mode, True, True

    def resume_run(self, stage):
        self.on_unsafe(True)
        ok = self.step("Тест перервано", "FAIL", "розпочато заново") if self.resume == "drop" else True
        if stage == "swap" and self.resume == "go":
            try:
                ok = self._swap_stage()
            except Exception as e:
                ok = self.step("Другий етап", "FAIL", repr(e))
        return self._back_stage() and ok

    def _ensure_app_off(self):
        """Після перерви: PPM мав лишитися вимкненим, але перевіряємо, перш ніж крутити мотор."""
        self.disconnect()
        path = os.path.join(self.a.out, f"app_check_{self.stamp}.xml")
        ok, log = ec.vesc_tool(self.a.vesc_tool, self.port, "--getAppConf", path)
        if ok and os.path.exists(path) and ec.read_flat_xml(path).get("app_to_use") == "0":
            return True
        return self.step("Вимкнення PPM", "FAIL", "після перерви PPM на ESC увімкнено або не читається. Почніть тест заново " + ("" if ok else log[-200:]))

    def params(self):
        rb = self.readback_mc("load") or {}
        try:
            self.quick_poles, self.quick_lam, self.R = (int(float(rb["si_motor_poles"])), float(rb["foc_motor_flux_linkage"]),
                                                        float(rb["foc_motor_r"]))
        except (KeyError, ValueError):
            return self.step("Параметри мотора", "FAIL", "не вдалося прочитати конфіг мотора з ESC")
        if not (self.quick_poles >= 2 and self.quick_lam > 0 and self.R > 0):
            return self.step("Параметри мотора", "FAIL", "мотор на цьому ESC ще не відкалібровано: спочатку пройдіть прошивку та налаштування")
        if float(rb.get("m_invert_direction") or 0):
            return self.step("Параметри мотора", "FAIL", "на ESC увімкнено програмний реверс. Підключіть дроти за схемою для цього місця і пройдіть прошивку та налаштування")
        self.mc0 = rb
        try:
            self.hall0 = [int(float(rb[f"foc_hall_table__{i}"])) for i in range(8)]
        except (KeyError, ValueError):
            self.hall0 = None
        self.dev["motor"] = {"R_ohm": self.R, "lambda_Wb": self.quick_lam, "poles": self.quick_poles}
        return self.step("Параметри мотора", "PASS", f"полюсів {self.quick_poles}, R={self.R * 1000:.1f} мОм, flux={self.quick_lam * 1000:.3f} мВб")

    def app_off(self):
        self.s6a_app_none()
        if not self.app_overridden:  # без цього PPM перебиватиме команди стенда
            return self.step("Вимкнення PPM", "FAIL", "застосунок на ESC не вимкнено, тест під навантаженням не починаємо")
        if ec.read_flat_xml(self.app_backup).get("app_to_use") == "0":
            self.warnings.append("Керування (PPM) на цьому ESC було вимкнене ще до тесту. Пройдіть налаштування, інакше мотор не слухатиметься пульта")
        return True

    # --- другий етап: перестановка дротів ---
    def _hall(self):
        """Калібрування Холлів без запису в ESC. Повертає (таблиця, помилка)."""
        s = self.vesc.values()
        if not s:
            return None, "немає телеметрії"
        if s["fault"] or not self.c["vin_min"] <= s["vin"] <= self.c["vin_max"]:
            return None, f"fault {s['fault']}, батарея {s['vin']} В (допустимо {self.c['vin_min']}..{self.c['vin_max']} В)"
        if abs(s["erpm"]) > 150:
            return None, "мотор обертається: зачекайте зупинки"
        p = self.vesc.request(bytes([ec.COMM_DETECT_HALL_FOC]) + struct.pack(">i", int(self.c["hall_current"] * 1000)), ec.COMM_DETECT_HALL_FOC, 60)
        table = list(p[1:9]) if p and len(p) >= 9 else None
        return (table, "") if self._hall_ok(table) else (None, f"Холли не визначились на струмі {self.c['hall_current']:g} А ({table}): перевірте дроти мотора, датчики Холла і чи легко обертається вал")

    def hall_base(self):
        """До зміни дротів: калібрування на стенді працює, а таблиця в ESC відповідає дротам."""
        if not self.swap:
            return True
        if not self._hall_ok(self.hall0):
            return self.step("Перевірка Холлів", "FAIL", "у ESC немає таблиці Холла: спочатку пройдіть прошивку та налаштування")
        self.connect()
        table, err = self._hall()
        if err:
            return self.step("Перевірка Холлів", "FAIL", err)
        if hall_relation(self.hall0, table) != "same":
            return self.step("Перевірка Холлів", "FAIL", f"таблиця в ESC {self.hall0[1:7]} не відповідає дротам, виміряно {table[1:7]} на {self.c['hall_current']:g} А. "
                             "Перевірте дроти за схемою; якщо вони правильні, пройдіть повне налаштування")
        self.hall_ref = table
        avg, top = hall_dev([y - x for x, y in zip(self.hall0[1:7], table[1:7])])
        return self.step("Перевірка Холлів", "PASS", f"таблиця в ESC відповідає дротам: {table[1:7]}, відхилення середнє {avg:.0f}, найбільше {top:.0f}, струм {self.c['hall_current']:g} А")

    def _write_hall(self, table, name, tag):
        return self._overlay_mc(name, {f"foc_hall_table__{i}": str(v) for i, v in enumerate(table)}, tag)

    def _verify_mc(self):
        rb = self.readback_mc("load_end")
        return ["не вдалося прочитати конфіг мотора"] if rb is None else ec.compare(self.mc0, rb)

    def _ask(self, kind, message):
        """Пауза для роботи з дротами. False - оператор натиснув «СТОП»."""
        self.disconnect()
        self.go.clear()
        self.sample, self.wait = None, {"kind": kind, "message": message}
        if message:
            self._say(message)
        try:
            while not self.go.wait(0.1):
                if self.cancel.is_set():
                    return False
            return not self.cancel.is_set()
        finally:
            self.wait = None

    def _reopen(self):
        """Після паузи ESC вмикається заново: той самий ESC, порт міг змінитися."""
        try:
            self.port = self.connect(wait=15)
            info = self.vesc.fw_version()
        except Exception as e:
            return f"ESC не підключився: {e}"
        if not info:
            return "ESC не відповідає"
        return "" if info["uuid"] == self.dev["uuid"] else "підключено інший ESC"

    def _wires(self, kind):
        """Пауза, доки Холли не підтвердять потрібне положення дротів. Повертає таблицю або None, якщо оператор зупинив."""
        want, msg = "mirror" if kind == "swap" else "same", ""
        while self._ask(kind, msg):
            if self.on_stage:
                self.on_stage("Перевірка дротів і калібрування Холлів")
            try:
                table, msg = None, self._reopen()
                if not msg:
                    table, msg = self._hall()
            except Exception as e:
                table, msg = None, f"немає зв'язку з ESC: {e!r}"
            if msg:
                continue
            rel = hall_relation(self.hall_ref, table)
            if rel == want:
                return table
            msg = {"same": "Дроти ще стоять по-старому. Поміняйте місцями жовтий і зелений",
                   "mirror": "Дроти ще переставлені. Поверніть жовтий і зелений на свої місця",
                   "shift": "Зсунуто всі три дроти. Підключіть їх за схемою"}.get(rel, "Таблиця Холла не збігається зі схемою. Перевірте дроти мотора й датчики Холла")
        return None

    def _swap_stage(self):
        table = self._wires("swap")
        if not table:
            return self.step("Перестановка дротів", "FAIL", "зупинено оператором")
        if self.resume and not self._ensure_app_off():
            return False
        if not self._write_hall(table, "Холли для переставлених дротів", "hall_swap"):
            return False
        self.dev["hall_swapped"] = table
        self.side = "R" if self.side == "L" else "L"
        return self._stage_run() and (not self.c.get("back") or self._back_run())

    def _back_stage(self):
        self.on_save("back")
        self.cancel.clear()  # «СТОП» під час другого етапу не скасовує повернення дротів
        if not self._wires("back"):
            return self.step("Повернення дротів", "FAIL", "не перевірено, PPM на ESC лишено вимкненим. Продовжіть цей тест, щоб повернути дроти, або підключіть їх за схемою і пройдіть повну прошивку та налаштування")
        if not self._write_hall(self.hall0, "Повернення таблиці Холла", "hall_back"):
            return False
        bad = self._verify_mc()
        if bad:
            return self.step("Повернення дротів", "FAIL", "налаштування мотора відрізняються від початкових, PPM лишено вимкненим: " + "; ".join(bad)[:400])
        self.unsafe = False
        self.on_unsafe(False)
        return self.step("Повернення дротів", "PASS", "положення дротів перевірено за Холлами, налаштування мотора як до тесту")

    def run_load(self):
        if not self._stage_run() or self.c.get("back") and not self._back_run():
            return False
        if not self.swap:
            return True
        self.on_save("swap")
        self.on_unsafe(True)
        self.unsafe = True
        try:
            ok = self._swap_stage()
        except Exception as e:
            ok = self.step("Другий етап", "FAIL", repr(e))
        return self._back_stage() and ok

    def restore_app(self):
        ok = super().restore_app()
        if ok and self.app_backup:
            path = os.path.join(self.a.out, f"app_after_{self.stamp}.xml")
            okr, log = ec.vesc_tool(self.a.vesc_tool, self.port, "--getAppConf", path)
            bad = ec.compare(ec.read_flat_xml(self.app_backup), ec.read_flat_xml(path)) if okr and os.path.exists(path) else [log[-200:]]
            if bad:
                return self.step("Перевірка застосунку", "FAIL", "PPM після тесту не підтверджено: " + "; ".join(bad)[:400])
        return ok

    def _hold(self, start, end, secs, tag, low=False):
        """Тримає duty (лінійно start->end за secs) у напрямку self.way. Повертає (семпли, причина зупинки).
        low - малий газ: навантаження ще немає, а нерухомий мотор - це результат, а не аварія."""
        c, t0, out, last, over, lost = self.c, self.clock.now(), [], self.clock.now(), 0, None
        while True:
            now = self.clock.now()
            el = now - t0
            if el >= secs:
                return out, None
            if self.cancel.is_set():
                return out, "зупинено оператором"
            self.duty_set = self.way * (end if start == end else start + (end - start) * el / secs)
            self.vesc.set_duty(self.duty_set)
            s = self.vesc.values()
            if not s:
                if self.clock.now() - last > 0.7:
                    return out, "немає зв'язку з ESC"
                continue
            now = self.clock.now()
            p = s["vin"] * s["i_in"]
            self.energy += max(0.0, p) * min(0.5, now - last)
            last = now
            s.update(t=round(now - self.t0, 2), dir=self.dir, side=self.side, step=tag, duty_set=round(self.duty_set, 4), p_in=round(p, 1), el=el)
            self.telemetry.append(s)
            self.sample, self.vin = s, s["vin"]
            out.append(s)
            # межа струму має триматися ~0,15 с: під час рушання опитуємо частіше
            over = over + 1 if abs(s["i_motor"]) > c["max_current"] else 0
            if s["fault"]:
                return out, f"fault {s['fault']}"
            if over >= (15 if tag == "рушання" else 3) or abs(s["i_motor"]) > 1.3 * c["max_current"]:
                return out, f"струм мотора {abs(s['i_motor']):.0f} А > {c['max_current']:.0f} А"
            if abs(s["erpm"]) > 1.08 * c["max_erpm"]:  # запас: без навантаження мотор на тій самій напрузі крутиться на ~5 % швидше
                return out, f"оберти {abs(s['erpm'])} ерпм, більше ніж на 8 % вище межі {c['max_erpm']:.0f}"
            if start == end and not low:
                self.engaged = self.engaged or abs(s["i_motor"]) >= c["min_load_current"]
                lost = (lost or now) if self.engaged and abs(s["i_motor"]) < c["min_load_current"] / 2 else None
                if lost and now - lost > 0.5:
                    return out, "навантаження зникло (муфта, ТЕН або ESC навантаження)"
            if s["t_fet"] > c["fet_temp_max"]:
                return out, f"температура ключів {s['t_fet']} °C > {c['fet_temp_max']:.0f} °C"
            if not c["vin_min"] <= s["vin"] <= c["vin_max"]:
                return out, f"напруга батареї {s['vin']} В поза {c['vin_min']}..{c['vin_max']} В"
            if start == end and not low and el > 2 and s["erpm"] * self.way < 200:
                return out, "мотор не обертається або обертається не в той бік"
            self.clock.sleep(0.01 if tag == "рушання" else 0.05)

    def _coast(self):
        """Знімає тягу і чекає зупинки: гальмує саме навантаження, після 5 с допомагаємо малим струмом."""
        t0 = self.clock.now()
        self.vesc.set_current(0)
        while self.clock.now() - t0 < 20:
            if self.clock.now() - t0 > 5:
                self.vesc.set_current_brake(self.a.stop_brake_current)
            s = self.vesc.values()
            if s:
                self.sample = dict(s, dir=self.dir, duty_set=0.0, p_in=s["vin"] * s["i_in"], t=round(self.clock.now() - self.t0, 2))
                if abs(s["erpm"]) < 150:
                    self.vesc.set_current(0)
                    return True
            self.clock.sleep(0.05)
        self.vesc.set_current(0)
        return False

    def _measure(self, pct, duty, samples, low=False):
        t_from = LOW_TIME - LOW_MEASURE if low else self.c["step_time"] - self.c["measure_time"]
        tail = [s for s in samples if s["el"] > t_from] or samples
        av = lambda f: sum(f(s) for s in tail) / len(tail)
        pp, lam, R = self.quick_poles / 2, self.quick_lam, self.R
        erpm, im, iin, vin, pin = (av(lambda s: abs(s["erpm"])), av(lambda s: abs(s["i_motor"])), av(lambda s: s["i_in"]),
                                   av(lambda s: s["vin"]), av(lambda s: s["p_in"]))
        rpm = erpm / pp
        # duty задає фазну напругу duty*Vin/√3; залишок різниці (просідання батареї за час ступеня) зводимо до напруги ступені
        drop = im * R
        v_step = low_voltage(pct) if low else step_voltage(pct, self.c["max_erpm"])
        v_now, v_ref = duty * vin / math.sqrt(3) - drop, v_step - drop
        rpm_ref = rpm * v_ref / v_now if v_now > 0.5 and v_ref > 0 else rpm
        torque = 1.5 * pp * lam * im  # електромагнітний момент, без тертя
        p_mech = torque * rpm * math.pi / 30
        half = len(tail) // 2
        m1, m2 = (sum(abs(s["erpm"]) for s in part) / max(1, len(part)) for part in (tail[:half], tail[half:]))
        rec = {"dir": self.dir, "side": self.side, "pct": pct, "target": round(pct * self.c["max_erpm"] / 100), "duty": round(duty, 3), "rpm": round(rpm, 1), "rpm_ref": round(rpm_ref, 1), "i_motor": round(im, 2),
               "i_in": round(iin, 2), "vin": round(vin, 2), "p_in": round(pin), "torque": round(torque, 2), "p_mech": round(p_mech),
               "eff": round(100 * p_mech / pin, 1) if pin > 20 else None,
               "drift": round(100 * abs(m2 - m1) / max(1.0, erpm), 2) if half else 0.0,
               "t_fet": round(max(s["t_fet"] for s in samples), 1), "loaded": im >= self.c["min_load_current"]}
        if low or self.way < 0:
            turn = av(lambda s: s["erpm"]) * self.way
            rec.update(way=self.way, low=low, v_step=round(v_step, 4), stalled=turn < 100)
            self.extra.append(rec)
        else:
            self.results.append(rec)
        return rec

    def _halt(self):
        """Плавно знімає газ і чекає повної зупинки перед зміною напрямку."""
        d, why = abs(self.duty_set), None
        if d > 0.05:
            _, why = self._hold(d, 0.05, (d - 0.05) / self.c["ramp"], "гальмування", low=True)
        if not self._coast() and not why:
            why = "мотор не зупинився за 20 с"
        self.duty_set = 0.0
        self.clock.sleep(0.7)
        return why

    def _start_once(self, n):
        """Рушання з місця з таким самим наростанням газу, як від пульта."""
        d = min(MAX_DUTY, low_voltage(START_GAS) * math.sqrt(3) / self.vin)
        a, why = self._hold(0.0, d, d / START_RAMP, "рушання", low=True)
        if not why:
            b, why = self._hold(d, d, START_TIME, "рушання", low=True)
        if why:
            return why
        run = [(s["t"] - a[0]["t"], s["erpm"] * self.way, abs(s["i_motor"])) for s in a + b] if a else []
        if not run:
            return "немає телеметрії під час рушання"
        end = [e for t, e, _ in run if t > run[-1][0] - 0.5]
        top = sum(end) / len(end)
        ok = top >= 200
        self.starts.append({"side": self.side, "way": self.way, "n": n, "ok": ok, "t": round(next((t for t, e, _ in run if e >= 0.9 * top), run[-1][0]), 2) if ok else None,
                            "i_max": round(max(i for *_, i in run), 1), "rpm": round(top / (self.quick_poles / 2)), "kick": min(e for _, e, _ in run) < -100})
        return None

    def _back_run(self):
        """Рух назад, малий газ і рушання в обидва боки з поточним положенням дротів."""
        c, speeds, why = self.c, parse_speeds(self.c["speeds"]), None
        say = lambda text: self.on_stage and self.on_stage(text)
        try:
            self.clock.sleep(0.7)
            self.way, self.engaged, prev = -1, False, 0.0
            for pct in speeds:
                say(f"Назад, ступінь {pct} %")
                d = min(MAX_DUTY, step_voltage(pct, c["max_erpm"]) * math.sqrt(3) / self.vin)
                _, why = self._hold(prev, d, abs(d - prev) / c["ramp"], "розгін")
                if not why:
                    got, why = self._hold(d, d, c["step_time"], "назад")
                if why:
                    why = f"назад, {pct} %: {why}"
                    break
                prev = d
                r = self._measure(pct, d, got)
                self._say(f"назад, {pct} %: {r['rpm']:.0f} об/хв, мотор {r['i_motor']:.1f} А" + ("" if r["loaded"] else " - НАВАНТАЖЕННЯ НЕ ВВІМКНУЛОСЬ"))
            why = why or self._halt()
            for pct in LOW_GAS if not why else ():
                for self.way in (1, -1):
                    say(f"Малий газ {pct} %, {WAY_UA[self.way]}")
                    d = min(MAX_DUTY, low_voltage(pct) * math.sqrt(3) / self.vin)
                    _, why = self._hold(0.0, d, d / c["ramp"], "розгін", low=True)
                    if not why:
                        got, why = self._hold(d, d, LOW_TIME, "малий газ", low=True)
                    if not why:
                        r = self._measure(pct, d, got, low=True)
                        self._say(f"малий газ {pct} %, {WAY_UA[self.way]}: " + ("мотор не рушив" if r["stalled"] else f"{r['rpm']:.0f} об/хв, мотор {r['i_motor']:.1f} А"))
                        why = self._halt()
                    if why:
                        why = f"малий газ {pct} %, {WAY_UA[self.way]}: {why}"
                        break
                if why:
                    break
            for n in range(1, STARTS + 1) if not why else ():
                for self.way in (1, -1):
                    say(f"Рушання {n} з {STARTS}, {WAY_UA[self.way]}")
                    why = self._start_once(n) or self._halt()
                    if why:
                        why = f"рушання {WAY_UA[self.way]}: {why}"
                        break
                if why:
                    break
        finally:
            self.vesc.set_current(0)
        if why:
            self._coast()
        self.way = 1
        if why:
            return self.step("Рух назад і малий газ", "FAIL", why)
        b = back_motor(self.results, self.extra, self.starts, self.side)
        self.warnings += [f"Вперед і назад по-різному, дроти {SIDE_UA[self.side]} сторони: {t}" for t in b["notes"]]
        return self.step("Рух назад і малий газ", "PASS", "; ".join(b["notes"]) or "вперед і назад однаково")

    def _stage_run(self):
        """Усі ступені з поточним положенням дротів."""
        c, speeds = self.c, parse_speeds(self.c["speeds"])
        self.open()
        v0 = self.vesc.values()
        if not v0:
            return self.step("Тест під навантаженням", "FAIL", "немає телеметрії")
        if v0["fault"] or not c["vin_min"] <= v0["vin"] <= c["vin_max"]:
            return self.step("Тест під навантаженням", "FAIL", f"до старту: fault {v0['fault']}, батарея {v0['vin']} В (допустимо {c['vin_min']}..{c['vin_max']} В)")
        if abs(v0["erpm"]) > 150:
            return self.step("Тест під навантаженням", "FAIL", "мотор уже обертається: зачекайте зупинки")
        need = step_voltage(speeds[-1], c["max_erpm"]) * math.sqrt(3)
        if need > v0["vin"]:
            return self.step("Тест під навантаженням", "FAIL", f"батарея {v0['vin']} В: для {speeds[-1]} % обертів треба щонайменше {need:.1f} В. Зарядіть батарею")
        self.vin = v0["vin"]
        self.t0 = self.clock.now() - (self.telemetry[-1]["t"] + 1 if self.telemetry else 0)  # паузу на графіку не показуємо
        self.dir = 1 if self.side == side_of(self.place) else -1  # -1: дроти переставлено
        why = None
        try:
            prev, self.engaged, word = 0.0, False, f"дроти {SIDE_UA[self.side]} сторони"
            plan = ([("прогрів", speeds[0], c["warmup"])] if c["warmup"] else []) + [("ступінь", v, c["step_time"]) for v in speeds]
            for kind, pct, secs in plan:
                label = f"{word}, {kind} {pct} %"
                d = min(MAX_DUTY, step_voltage(pct, c["max_erpm"]) * math.sqrt(3) / self.vin)
                if self.on_stage:
                    self.on_stage(label[0].upper() + label[1:])
                if d != prev:
                    _, why = self._hold(prev, d, abs(d - prev) / c["ramp"], "розгін")
                if not why:
                    got, why = self._hold(d, d, secs, kind)
                if why:
                    why = f"{label}: {why}"
                    break
                prev = d
                if kind == "ступінь":
                    r = self._measure(pct, d, got)
                    self._say(f"{label} (duty {d:.2f}): {r['rpm']:.0f} об/хв, мотор {r['i_motor']:.1f} А, батарея {r['i_in']:.1f} А / {r['p_in']} Вт"
                              + ("" if r["loaded"] else " - НАВАНТАЖЕННЯ НЕ ВВІМКНУЛОСЬ"))
                    if r["drift"] > 2:
                        self.warnings.append(f"{label}: оберти ще змінювались ({r['drift']} %), збільште час ступеня")
            if not why:
                if self.on_stage:
                    self.on_stage("Плавна зупинка")
                _, why = self._hold(prev, 0.05, (prev - 0.05) / c["ramp"], "гальмування")
                if not self._coast() and not why:
                    why = "мотор не зупинився за 20 с"
        finally:
            self.vesc.set_current(0)
        if why:
            self._coast()
            return self.step("Тест під навантаженням", "FAIL", why)
        mine = [r for r in self.results if r["side"] == self.side]
        idle = [r for r in mine if not r["loaded"]]
        if any(r["pct"] == speeds[-1] for r in idle):
            return self.step("Тест під навантаженням", "FAIL", f"навантаження не ввімкнулось: на {speeds[-1]} % обертів струм мотора "
                             f"менший за {c['min_load_current']:.0f} А. Перевірте ESC навантаження, ТЕН і муфту")
        if idle:
            self.warnings.append(f"Дроти {SIDE_UA[self.side]} сторони: без навантаження пройшли ступені " + ", ".join(f"{p} %" for p in sorted({r["pct"] for r in idle}))
                                 + ": вони не беруть участі в порівнянні")
        top = [r for r in mine if r["pct"] == speeds[-1]]
        return self.step("Тест під навантаженням", "PASS", "; ".join(
            f"дроти {SIDE_UA[r['side']]} сторони, {r['pct']} %: {r['rpm']:.0f} об/хв, {r['i_motor']:.1f} А, {r['p_in']} Вт" for r in top))

    def open(self):
        self.connect()

    def stages(self):
        return [("Ідентифікація", self.s1_identify), ("Параметри мотора", self.params), ("Вимкнення PPM", self.app_off), ("Перевірка Холлів", self.hall_base), ("Старт", self.run_load)]

    def run(self):
        os.makedirs(self.a.out, exist_ok=True)
        ec.LOG_DIR = self.a.out
        try:
            for label, st in [("Продовження тесту", lambda: self.resume_run(self.resume_stage))] if self.resume else self.stages():
                if self.cancel.is_set():
                    self.step("Зупинено оператором", "FAIL", "")
                    break
                if self.on_stage:
                    self.on_stage(label)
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
            if self.app_overridden and self.unsafe:  # невідомо, як стоять дроти: пульт не має керувати мотором
                self._say("PPM лишено вимкненим")
            elif self.app_overridden:
                if self.on_stage:
                    self.on_stage("Повернення PPM")
                try:
                    self.restore_app()
                except Exception as e:
                    self.step("Повернення застосунку", "FAIL", repr(e))
        return self.finish()

    def finish(self):
        self.overall = bool(self.results) and all(s["status"] in ("PASS", "SKIP") for s in self.steps)
        d = {"kind": "load", "vehicle": self.a.vehicle, "place": self.place, "stamp": self.stamp, "swap": self.swap,
             "overall": "PASS" if self.overall else "FAIL", "device": self.dev, "config": self.c, "results": self.results, "extra": self.extra, "starts": self.starts,
             "energy_kj": round(self.energy / 1000, 1), "warnings": self.warnings, "steps": self.steps}
        if self.telemetry:
            keys = ["t", "side", "step", "duty_set", "duty", "erpm", "i_motor", "i_in", "vin", "p_in", "t_fet", "fault"]
            with open(os.path.join(self.a.out, "telemetry.csv"), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
                w.writeheader()
                w.writerows(self.telemetry)
        with open(os.path.join(self.a.out, "load.json"), "w", encoding="utf-8") as f:  # останнім: є load.json - прогін повний
            json.dump(d, f, ensure_ascii=False, indent=2)
        return self.overall


# ---------- демо: фізична модель замість заліза, решта коду та сама ----------
class SimClock:
    K = 10.0  # демо йде вдесятеро швидше
    now = staticmethod(lambda: time.time() * SimClock.K)
    sleep = staticmethod(lambda s: time.sleep(s / SimClock.K))


def sim_load_current(w_el, lam=0.0118, R=0.045, L=71.5e-6, heater=48 ** 2 / 1500, setpoint=25.0):
    """Струм гальмування: заданий, доки напруги на ТЕНі вистачає ESC для регулювання; далі росте сам, доки шина не підніметься."""
    e, i = lam * w_el, setpoint
    while i < 80 and 3 * ((e - i * R) ** 2 + (w_el * L * i) ** 2) > MAX_DUTY ** 2 * 1.5 * (e * i - i * i * R) * heater:
        i += 0.5
    return i


_SIM_I = [sim_load_current(w * 20.0) if w > 8 else 25.0 for w in range(200)]


class SimVesc:
    BACK = 1.003  # назад трохи повільніше
    LAM = {"FL": 0.01165, "RL": 0.01172, "FR": 0.01200, "RR": 0.01208}

    def __init__(self, place, R=0.045, load=3.54, flip=False):
        self.k = 1.004 if flip else 1.0  # невелика різниця між положеннями дротів
        self.lam, self.R, self.T, self.w, self.mode, self.x = self.LAM[place], R, load, 0.0, "i", 0.0
        self.t, self.on, self.I, self.vin = SimClock.now(), 0.0, 0.0, 52.6

    def close(self):
        pass

    def set_duty(self, d):
        self._go(); self.mode, self.x = "d", d

    def set_current(self, a):
        self._go(); self.mode, self.x = "i", a

    def set_current_brake(self, a):
        self._go(); self.mode, self.x = "b", a

    def _go(self):
        now, pp, h = SimClock.now(), 8, 0.002
        n = min(5000, int((now - self.t) / h))
        for _ in range(n):
            if self.mode == "d":
                self.I = max(-100, min(100, (self.x * self.vin / math.sqrt(3) - pp * self.w * self.lam * self.k * (self.BACK if self.w < 0 else 1)) / self.R))
            else:
                self.I = self.x if self.mode == "i" else (-math.copysign(self.x, self.w) if abs(self.w) > 1 else 0.0)
            self.on = self.on + h if abs(self.w) > 60 else 0.0  # ESC навантаження живиться від обертання і стартує не одразу
            drag = 0.25 + (self.T * _SIM_I[min(199, int(abs(self.w) * pp / 20))] / 25 if self.on > 1.5 else 0.0)
            self.w += (1.5 * pp * self.lam * self.I - math.copysign(min(drag, abs(self.w) * 5), self.w)) / 0.01 * h
        self.t += n * h

    def values(self):
        time.sleep(0.001)
        self._go()
        p = 1.5 * 8 * self.lam * self.I * self.w + 1.5 * self.I ** 2 * self.R + 12
        self.vin = 52.6 - 0.02 * p / 52
        return {"t_fet": 31.0, "i_motor": round(self.I * (-1 if self.w < 0 else 1) + random.gauss(0, 0.2), 2), "i_in": round(p / self.vin, 2), "duty": self.x if self.mode == "d" else 0.0,
                "erpm": round(self.w * 8 * 30 / math.pi + random.gauss(0, 8)), "vin": round(self.vin, 1), "fault": 0}


class DemoLoadRunner(LoadRunner):
    clock = SimClock
    wires = 1

    def _ensure_app_off(self):
        return True

    def restore_app(self):
        self.app_overridden = False
        return True

    def stages(self):
        return [("Ідентифікація", self.ident), ("Перевірка Холлів", self.hall_base), ("Старт", self.run_load)]

    def ident(self):
        self.quick_poles, self.R, self.quick_lam = 16, 0.045, SimVesc.LAM[self.place]
        self.dev = {"uuid": demo_uuid(self.place), "hw": "75_300_R2", "major": 7, "minor": 0,
                    "motor": {"R_ohm": self.R, "lambda_Wb": self.quick_lam, "poles": 16}}
        self.hall0, self.wires = [255, 29, 98, 66, 169, 199, 130, 255], 1
        return self.step("Ідентифікація", "PASS", "демо: модель мотора")

    def open(self):
        self.vesc = SimVesc(self.place, flip=self.side != side_of(self.place))

    # демо: «Продовжити» означає, що дроти переставлено правильно
    def connect(self, wait=0):
        self.vesc = SimVesc(self.place)

    def _ask(self, kind, message):
        ok = super()._ask(kind, message)
        self.wires = {"swap": -1, "back": 1}[kind] if ok else self.wires
        return ok

    def _reopen(self):
        return ""

    def _hall(self):
        time.sleep(1)
        return [255] + [self.wires * v % 200 for v in self.hall0[1:7]] + [255], ""

    def _write_hall(self, table, name, tag):
        return self.step(name, "PASS", "демо")

    def _verify_mc(self):
        return []


def demo_uuid(place):
    return f"4200350000000000{place}"


# ---------- читання результатів ----------
_cache = {}


def list_load(root, vehicle):
    """Прогони борта, нові зверху."""
    folder, out = os.path.join(root, vehicle), []
    for n in sorted(os.listdir(folder), reverse=True) if VEH_RE.match(vehicle) and os.path.isdir(folder) else []:
        path = os.path.join(folder, n, "load.json")
        if not RUN_RE.match(n) or not os.path.isfile(path):
            continue
        try:
            key = os.path.getmtime(path)
            if _cache.get(path, (None,))[0] != key:
                with open(path, encoding="utf-8") as f:
                    _cache[path] = (key, json.load(f))
            d = _cache[path][1]
            bad = [s for s in d["steps"] if s["status"] == "FAIL"]
            out.append({"id": n, "time": datetime.strptime(d["stamp"], "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M:%S"), "place": d["place"],
                        "uuid": d["device"].get("uuid", ""), "overall": d["overall"], "swap": bool(d.get("swap")), "results": d["results"], "extra": d.get("extra") or [], "starts": [{"side": side_of(d["place"]), **x} for x in d.get("starts") or []],
                        "r_ohm": (d["device"].get("motor") or {}).get("R_ohm") or NOM_R, "hall_swapped": d["device"].get("hall_swapped"),
                        "energy_kj": d["energy_kj"], "warnings": d["warnings"], "error": "; ".join(f"{s['step']}: {s['detail']}" for s in bad)})
        except Exception as e:
            out.append({"id": n, "time": "", "place": RUN_RE.match(n)[2], "uuid": "", "overall": "FAIL", "swap": False, "results": [], "extra": [], "starts": [],
                        "energy_kj": 0, "warnings": [], "error": f"звіт не читається: {e!r}"})
    return out


def run_detail(root, vehicle, rid):
    if not VEH_RE.match(vehicle or "") or not RUN_RE.match(rid or ""):
        return None
    path = os.path.join(root, vehicle, rid, "telemetry.csv")
    if not os.path.isfile(path):
        return {"id": rid, "telemetry": []}
    with open(path, newline="", encoding="utf-8", errors="replace") as f:  # старі файли записано в кодуванні Windows; потрібні лише числа
        rows = list(csv.DictReader(f))
    return {"id": rid, "telemetry": thin(rows)}


def thin(rows, n=700):
    """Проріджена телеметрія для графіків: [t, об/хв-ерпм, I мотора, P, Vin, duty]."""
    st = max(1, math.ceil(len(rows) / n))
    return [[round(float(r[k]), 3) for k in ("t", "erpm", "i_motor", "p_in", "vin", "duty_set")] for r in rows[::st]]


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def wires_wrong(table, expected):
    """Чи дроти після переходу на іншу сторону підключені неправильно. expected - таблиця цього мотора з переставленими дротами зі стенда.
    Струм калібрування там інший, тому тут м'якший допуск, ніж у hall_relation: чужа проводка дає понад 35."""
    ok, _ = hall_dev([y - x for x, y in zip(expected[1:7], table[1:7])])
    home, _ = hall_dev([y + x for x, y in zip(expected[1:7], table[1:7])])
    if home < ok and home <= 25:
        return "жовтий і зелений дроти не переставлено"
    return "дроти підключено не за схемою" if ok > 25 else ""


def crosses(a, b):
    return (a in LEFT) != (b in LEFT)


def places_now(commission, load, vehicle, ids=None):
    """uuid -> де ESC стоїть зараз: за найновішою подією (налаштування, тест на стенді, запис VESC ID)."""
    ev = [(r["time"], r["uuid"], r["unit"]) for r in commission if r.get("vehicle") == vehicle and r.get("overall") == "PASS"]
    ev += [(r["time"], r["uuid"], r["place"]) for r in load if r["overall"] == "PASS"]
    ev += [(x["time"], u, next(p for p in PLACES if VESC_IDS[p] == x["id"])) for u, x in (ids or {}).items() if x.get("written")]
    out = {}
    for _, uid, place in sorted(ev, reverse=True):
        if uid and place and uid not in out and place not in out.values():
            out[uid] = place
    return out


def placement(commission, load, vehicle, plan, ids):
    """Де стоять ESC з урахуванням розпочатої перестановки. Повертає (місця для порівняння, місця окремих ESC, готові uuid, чи триває).
    Поки переставлено не всі мотори, порівняння показує вихідну розстановку - інакше на одному місці опиняться два ESC.
    Перехід в межах сторони завершує запис VESC ID; між сторонами - лише повне налаштування (там калібруються Холли)."""
    base = places_now(commission, load, vehicle, ids)
    if not plan:
        return base, base, set(), False
    origin, target = {u: p for p, u in plan["from"].items()}, {u: p for p, u in plan["assign"].items()}
    moved = {u for u in target if target[u] != origin[u]}
    last = {}
    for r in sorted((r for r in commission if r.get("vehicle") == vehicle and r.get("overall") == "PASS" and r["time"] >= plan["time"]), key=lambda r: r["time"]):
        if r["uuid"] not in target or r["unit"] not in (target[r["uuid"]], origin[r["uuid"]]):
            return base, base, set(), False  # борт змінився не за планом
        if r["mode"] == "full" and r["time"] > plan.get("bad", {}).get(r["uuid"], ""):  # bad: відкалібровано з непереставленими дротами
            last[r["uuid"]] = r["unit"]
    done = {u for u in moved if last.get(u, origin[u]) == target[u] or not crosses(origin[u], target[u]) and u not in last
            and ids.get(u, {}).get("written") and ids[u]["id"] == VESC_IDS[target[u]] and ids[u]["time"] >= plan["time"]}
    if done == moved:
        return target, target, done, False
    return origin, {u: target[u] if u in done else origin[u] for u in origin}, done, True


# ---------- вперед і назад ----------
def back_motor(results, extra, starts, side, key="rpm_ref"):
    """Один мотор: однакові ступені вперед і назад. diff, % - наскільки назад швидше (+) або повільніше (-)."""
    fwd = {(False, r["pct"]): r for r in results if r.get("side") == side and r["loaded"]}
    extra, starts = [r for r in extra if r["side"] == side], [x for x in starts if x["side"] == side]
    fwd.update({(True, r["pct"]): r for r in extra if r["low"] and r["way"] > 0})
    rows, notes = [], []
    for b in sorted((r for r in extra if r["way"] < 0), key=lambda r: (not r["low"], r["pct"])):
        f = fwd.get((b["low"], b["pct"]))
        if not f or not b["low"] and not b["loaded"]:
            continue
        name, stall = f"{'газ' if b['low'] else 'ступінь'} {b['pct']} %", [WAY_UA[w] for w, r in ((1, f), (-1, b)) if r.get("stalled")]
        diff = None if stall else round(100 * (b[key] / f[key] - 1), 2)
        rows.append({"low": b["low"], "pct": b["pct"], "fwd": None if f.get("stalled") else f[key], "back": None if b["stalled"] else b[key], "diff": diff,
                     "i_fwd": f["i_motor"], "i_back": b["i_motor"]})
        if stall:
            notes.append(f"{name}: мотор не рушив {' і '.join(stall)}")
        elif abs(diff) > (LOW_TOL if b["low"] else BACK_TOL):
            notes.append(f"{name}: назад {'швидше' if diff > 0 else 'повільніше'} на {abs(diff):.1f} %".replace(".", ","))
    st = {}
    for w, name in ((1, "fwd"), (-1, "back")):
        g = [x for x in starts if x["way"] == w]
        t = [x["t"] for x in g if x["ok"]]
        if g:
            st[name] = {"n": len(g), "ok": len(t), "t": round(sum(t) / len(t), 2) if t else None, "i_max": round(max(x["i_max"] for x in g), 1), "kick": sum(x["kick"] for x in g)}
            if len(t) < len(g):
                notes.append(f"рушання {WAY_UA[w]}: {len(g) - len(t)} з {len(g)} разів не рушив")
            if st[name]["kick"]:
                notes.append(f"рушання {WAY_UA[w]}: ривок у протилежний бік, {st[name]['kick']} з {len(g)}")
    if len(st) == 2 and st["fwd"]["t"] and st["back"]["t"] and abs(st["fwd"]["t"] - st["back"]["t"]) > START_TOL:
        notes.append(f"розгін з місця: вперед {st['fwd']['t']} с, назад {st['back']['t']} с".replace(".", ","))
    return {"rows": rows, "starts": st, "notes": notes}


def back_board(units, extras):
    """Борт: різниця лівої та правої сторін окремо вперед і назад. extras: uuid -> прогін із рухом назад (зведений, як lev)."""
    miss = [p for p in PLACES if units[p] not in extras]
    motors = {p: back_motor(extras[u]["results"], extras[u]["extra"], extras[u]["starts"], side_of(p), "rpm_eq") for p, u in units.items() if p not in miss}
    rows = []
    if not miss:
        by = {p: {(r["low"], r["pct"]): r for r in m["rows"]} for p, m in motors.items()}
        for k in sorted(set.intersection(*(set(x) for x in by.values())), key=lambda k: (not k[0], k[1])):
            row = {"low": k[0], "pct": k[1]}
            for way in ("fwd", "back"):
                x = {p: by[p][k][way] for p in PLACES}
                if None in x.values():
                    row[way] = None
                    continue
                row[way] = round(100 * ((x["FL"] + x["RL"]) - (x["FR"] + x["RR"])) / 2 / (sum(x.values()) / 4), 2)
            row["change"] = None if None in (row["fwd"], row["back"]) else round(row["back"] - row["fwd"], 2)
            rows.append(row)
    return {"missing": miss, "motors": motors, "rows": rows, "tol": BACK_TOL, "low_tol": LOW_TOL}


def merged(runs):
    """Найновіші дані мотора для кожного положення дротів. Якщо в останньому прогоні чогось немає (лише своя сторона, без руху назад),
    береться з попереднього."""
    out = dict(runs[0], results=[], extra=[], starts=[])
    own = side_of(runs[0]["place"])  # перший етап першим: за ним level() зводить датчики напруги
    for side in (own, "R" if own == "L" else "L"):
        for keys, has in ((("results",), lambda r: r["loaded"]), (("extra", "starts"), lambda r: True)):
            src = next((run for run in runs if any(r.get("side") == side and has(r) for r in run[keys[0]])), None)
            for k in keys if src else ():
                out[k] += [r for r in src[k] if r.get("side") == side]
    return out


# ---------- підбір місць ----------
def by_side(run):
    """Усі виміри за положенням дротів: L - як на лівій стороні, R - як на правій. Ключ - (вид, напрямок, ступінь)."""
    out = {"L": {}, "R": {}}
    for r in run["results"]:
        if r["loaded"] and "side" in r:
            out[r["side"]]["step", 1, r["target"]] = r
    for r in run.get("extra") or []:
        if r["low"]:
            out[r["side"]]["low", r["way"], r["pct"]] = dict(r, fault=r["stalled"])
        elif r["loaded"]:
            out[r["side"]]["step", -1, r["target"]] = r
    for side in "LR":
        for way in (1, -1):
            g = [x for x in run.get("starts") or [] if x["side"] == side and x["way"] == way]
            if g:
                t = [x["t"] for x in g if x["ok"]]
                bad = sum(not x["ok"] or x["kick"] for x in g)  # один невдалий раз може бути випадковим
                out[side]["start", way, 0] = {"pct": 0, "t": sum(t) / len(t) if t else None, "fault": not t or bad * 2 > len(g)}
    return out


def measured(kind, rec):
    """(величина для порівняння, множник до спільної шкали). 1 на спільній шкалі - помітна різниця: 1 % обертів на ступені,
    5 % на малому газі, 0,15 с розгону з місця. Без цього неточні виміри на малому газі переважили б точні ступені."""
    return (rec["t"], 1 / START_TOL) if kind == "start" else (rec["rpm_eq"], BACK_TOL / LOW_TOL if kind == "low" else 1.0)


def level(runs):
    """runs: uuid -> прогін PASS. Копії прогонів із rpm_eq - обертами за однакового duty від однієї батареї.
    Датчики напруги різних ESC розходяться на 2-3 %, а duty під час тесту рахувався за датчиком самого ESC: rpm_ref тому
    порівнює датчики, а не мотори. На борту всі ESC живляться від однієї батареї, тому вважаємо, що й на стенді вона була однакова,
    а різницю показів на найменшій ступені списуємо на датчики."""
    first = {u: min((r for r in run["results"] if r["loaded"] and "side" in r), key=lambda r: r["target"], default=None) for u, run in runs.items()}
    low = min((r["target"] for r in first.values() if r), default=0)
    seen = [r["vin"] for r in first.values() if r and r["target"] == low]
    out = {}
    for u, run in runs.items():
        f = first[u]
        k = sum(seen) / len(seen) / f["vin"] if f and f["target"] == low else 1.0  # справжня напруга / показ датчика
        res = []
        for r in run["results"]:
            r = dict(r, rpm_eq=r.get("rpm_ref"))
            if r.get("target") and r.get("rpm_ref"):
                drop, v_ref = r["i_motor"] * run["r_ohm"], NOM_LAM * r["target"] * math.pi / 30 + NOM_I * NOM_R
                v = drop + r["rpm"] * (v_ref - drop) / r["rpm_ref"]  # фазна напруга за датчиком ESC, точніше за округлений duty
                if v * k - drop > 0.5:
                    r["rpm_eq"] = round(r["rpm"] * (v_ref - drop) / (v * k - drop), 1)
            r["p_in"] = round(r["p_in"] * k)
            r["eff"] = round(r["eff"] / k, 1) if r.get("eff") else r.get("eff")
            res.append(r)
        ext = []
        for r in run.get("extra") or []:
            r = dict(r, rpm_eq=r["rpm_ref"])
            drop = r["i_motor"] * run["r_ohm"]
            v = drop + r["rpm"] * (r["v_step"] - drop) / r["rpm_ref"] if r["rpm_ref"] else 0
            if v * k - drop > 0.2:
                r["rpm_eq"] = round(r["rpm"] * (r["v_step"] - drop) / (v * k - drop), 1)
            ext.append(r)
        out[u] = dict(run, results=res, extra=ext, sensor=round(100 * (1 / k - 1), 2))
    return out


KIND_ORDER = {("step", 1): 0, ("step", -1): 1, ("low", 1): 2, ("low", -1): 3, ("start", 1): 4, ("start", -1): 5}


def score(assign, data, keys=None):
    """assign: місце -> uuid. Різниця сторін і осей для кожного виміру; None, якщо даних немає.
    Чотири групи - ступені вперед, ступені назад, малий газ, рушання - мають однакову вагу. Вимір, де мотор не рушив або смикнув
    назад, різниці не має і рахується окремо: faults."""
    sets = {p: data[u][side_of(p)] for p, u in assign.items()}
    common = set.intersection(*(set(x) for x in sets.values()))
    if keys is None:
        keys = common
    elif not keys <= common:
        return None
    rows, groups, faults = [], {}, 0
    for k in sorted(keys, key=lambda k: (KIND_ORDER[k[:2]], k[2])):
        kind, way, _ = k
        rec = {p: sets[p][k] for p in PLACES}
        row = {"kind": kind, "way": way, "pct": rec["FL"]["pct"], "side": None, "axle": None, "side_i": None, "eq": None,
               "fault": [p for p in PLACES if rec[p].get("fault")]}
        rows.append(row)
        if row["fault"]:
            faults += len(row["fault"])
            continue
        x, scale = {p: measured(kind, rec[p])[0] for p in PLACES}, measured(kind, rec["FL"])[1]
        unit = 1.0 if kind == "start" else 400 / sum(x.values())  # оберти - у %, час розгону - у секундах
        s = unit * ((x["FL"] + x["RL"]) - (x["FR"] + x["RR"])) / 2
        a = unit * (abs(x["FL"] - x["FR"]) + abs(x["RL"] - x["RR"])) / 2
        if kind != "start":
            i = {p: rec[p]["i_motor"] for p in PLACES}
            row["side_i"] = round(200 * ((i["FL"] + i["RL"]) - (i["FR"] + i["RR"])) / max(0.1, sum(i.values())), 2)
        row.update(side=round(s, 3 if kind == "start" else 2), axle=round(a, 3 if kind == "start" else 2), eq=round(s * scale, 2))
        groups.setdefault((kind, way if kind == "step" else 0), []).append((scale * (abs(s) + W_AXLE * a)) ** 2)
    if ("step", 1) not in groups:
        return None
    return {"cost": math.sqrt(sum(sum(g) / len(g) for g in groups.values()) / len(groups)), "rows": rows, "faults": faults, "keys": keys}


def analyse(units, runs, min_gain, fixed=None):
    """units: місце -> uuid (зараз), runs: uuid -> прогони PASS, нові зверху."""
    lev = level({u: runs[u][0] for u in units.values()})
    data = {u: by_side(r) for u, r in lev.items()}
    now = score(units, data)
    if not now:
        return {"error": "Немає спільних ступенів під навантаженням для всіх чотирьох моторів. Повторіть тести з однаковими налаштуваннями."}
    noise = []  # повторюваність: той самий мотор, два останні прогони, на спільній шкалі
    for u, rr in runs.items():
        if u in data and len(rr) > 1:
            old = by_side(dict(rr[1], extra=[dict(r, rpm_eq=r["rpm_ref"]) for r in rr[1].get("extra") or []]))
            for s in "LR":
                for k, r in data[u][s].items():
                    o = old[s].get(k)
                    if not o or k not in now["keys"] or r.get("fault") or o.get("fault"):
                        continue
                    if k[0] == "start":
                        noise.append(abs(r["t"] - o["t"]) / START_TOL)
                    else:
                        noise.append(abs(100 * (r["rpm_ref"] / o["rpm_ref"] - 1)) * measured(k[0], r)[1])
    noise = [n for n in noise if n > 0]  # рівно 0 - ті самі дані, взяті з попереднього прогону
    spread = round(max(noise), 2) if noise else None
    tol = max(min_gain, spread or 0)
    cand = []
    for perm in itertools.permutations(units.values()):
        a = dict(zip(units, perm))
        s = score(a, data, now["keys"])
        if s:
            moves = sum(a[p] != units[p] for p in units)
            cross = sum(crosses(p, next(q for q in units if units[q] == a[p])) for p in units)
            cand.append((s["cost"], cross, moves, a, s))
    calm = min(c[4]["faults"] for c in cand)  # спершу - щоб мотори рушали, потім - найменша різниця
    good = [c for c in cand if c[4]["faults"] == calm]
    low = min(c[0] for c in good)
    # виграш, менший за похибку, не вартий переставляння: серед рівноцінних беремо найменше роботи
    pick = [c for c in cand if c[3] == fixed] or [c for c in good if c[0] <= low + tol]  # розпочату перестановку не міняємо
    _, cross, moves, best, bs = min(pick, key=lambda c: (c[1], c[2], c[0]))
    back = {u: p for p, u in units.items()}
    out = lambda s: {k: s[k] for k in ("cost", "rows", "faults")}
    return {"now": out(now), "best": out(bs), "assign": best, "spread": spread, "tol": round(tol, 2), "both_ways": len(cand) == 24, "variants": len(cand),
            "moves": [{"uuid": best[p], "from": back[best[p]], "to": p, "cross": crosses(p, back[best[p]])} for p in PLACES if best[p] != units[p]]}


class LoadStand:
    """Стан розділу «Навантажувальний стенд». Порт COM спільний із прошивкою, тому одночасно працює лише щось одне."""

    def __init__(self, station, resolve, tool_for, conf_path):
        self.st, self.resolve, self.tool_for, self.conf_path = station, resolve, tool_for, conf_path
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.phase, self.vehicle, self.device, self.place, self.known = "idle", "", None, "", False
        self.stage = self.message = self.note = self.target = ""
        self.runner, self.last, self.log = None, None, []
        self.run_uuid = self.gate = ""
        self.demo_runs = []  # демо: калібрування під час розставлення
        self.cfg = dict(DEFAULTS)
        try:
            with open(conf_path, encoding="utf-8") as f:
                self.cfg = clean_config(json.load(f), DEFAULTS)
        except (OSError, ValueError):
            pass

    @property
    def root(self):
        return os.path.join(os.path.dirname(self.resolve(self.st.cfg["out"]).rstrip("\\/")), "reports_load_demo" if self.st.demo else "reports_load")

    def busy(self):
        return self.phase in ("checking", "running", "writing")

    def say(self, text):
        with self.lock:
            self.log = (self.log + [f"{datetime.now():%H:%M:%S} {x}" for x in str(text).splitlines() if x])[-200:]

    def commission(self):
        return list(self.demo_runs) if self.st.demo else esc_logs.list_runs(self.resolve(self.st.cfg["out"]))

    def demo_done(self, vehicle, place, uuid):
        self.demo_runs.append({"time": now_iso(), "uuid": uuid, "unit": place, "vehicle": vehicle, "mode": "full", "overall": "PASS", "vesc_id": VESC_IDS[place]})

    # --- пам'ять про борт: план перестановки та записані VESC ID ---
    def meta(self, vehicle):
        try:
            with open(os.path.join(self.root, vehicle, "board.json"), encoding="utf-8") as f:
                return {"plan": None, "ids": {}, "unsafe": {}, **json.load(f)}
        except (OSError, ValueError):
            return {"plan": None, "ids": {}, "unsafe": {}}

    def save_meta(self, vehicle, m):
        path = os.path.join(self.root, vehicle, "board.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=2)
        os.replace(path + ".tmp", path)

    def where(self, vehicle, runs, com, m):
        """placement(), але рекомендація, яку ще не почали виконувати, ні на що не впливає."""
        w = placement(com, runs, vehicle, m["plan"], m["ids"])
        if m["plan"] and not w[2] and not m["plan"].get("started"):
            w = placement(com, runs, vehicle, None, m["ids"])
        return w

    def replan(self, vehicle):
        """Запам'ятати рекомендацію. Перестановку, яку вже почали виконувати, не чіпаємо."""
        b, m = self.board(vehicle), self.meta(vehicle)
        a = b["analysis"]
        if b["partial"] and not b["active"]:
            m["plan"] = None  # підбір лише за частиною вимірів ще не рекомендація
            self.save_meta(vehicle, m)
        elif a and not a.get("error") and not b["active"]:
            a = analyse(b["raw_units"], b["good"], self.cfg["min_gain"])
            m["plan"] = {"time": now_iso(), "from": b["raw_units"], "assign": a["assign"]} if a["moves"] else None
            self.save_meta(vehicle, m)

    def locate(self, vehicle, uuid):
        """(де ESC стоїть зараз, куди його рекомендовано)"""
        m = self.meta(vehicle)
        one = placement(self.commission(), list_load(self.root, vehicle), vehicle, m["plan"], m["ids"])
        place = one[1].get(uuid, "")
        target = next((p for p, u in m["plan"]["assign"].items() if u == uuid), "") if one[3] else ""
        return place, target or place

    def remember_id(self, uuid, vesc_id, written):
        m = self.meta(self.vehicle)
        if written or not m["ids"].get(uuid, {}).get("written") or m["ids"][uuid]["id"] != vesc_id:
            m["ids"][uuid] = {"id": vesc_id, "time": now_iso(), "written": written}
            self.save_meta(self.vehicle, m)

    # --- ESC, на якому не перевірено повернення дротів ---
    def mark_unsafe(self, uuid, flag):
        m = self.meta(self.vehicle)
        m["unsafe"].pop(uuid, None)
        if flag:
            m["unsafe"][uuid] = now_iso()
        self.save_meta(self.vehicle, m)

    # --- перервані тести: reports_load/<борт>/active/<uuid>.json ---
    # stage: first - перший етап не завершено (дроти на місці, PPM міг лишитися вимкненим); swap - лишився другий етап; back - лишилось повернути дроти
    def journals(self, vehicle):
        """Перервані тести борта. Після повного налаштування ESC журнал уже не потрібен."""
        com, out = self.commission(), []
        for path in glob.glob(os.path.join(self.root, vehicle, "active", "*.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    j = json.load(f)
                j["path"] = path
                if self.phase == "running" and self.vehicle == vehicle and self.run_uuid == j["uuid"]:
                    continue
                if any(r["uuid"] == j["uuid"] and r["mode"] == "full" and r["overall"] == "PASS" and r["time"] >= j["time"] for r in com):
                    os.remove(path)
                    continue
                out.append(j)
            except (OSError, ValueError, KeyError) as e:
                self.say(f"Журнал перерваного тесту не читається: {path}: {e!r}")
        return sorted(out, key=lambda j: j["time"], reverse=True)

    def journal(self, vehicle, uuid):
        return next((j for j in self.journals(vehicle) if j["uuid"] == uuid), None)

    def save_journal(self, j):
        path = os.path.join(self.root, j["vehicle"], "active", j["uuid"] + ".json")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(dict(j, time=now_iso()), f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path + ".tmp", path)
        except OSError as e:
            self.say(f"Не вдалося записати журнал тесту, після збою його не вийде продовжити: {e!r}")

    def saved_app(self, j):
        """app-конфіг ESC до перерваного тесту."""
        if not j:
            return ""
        own = glob.glob(os.path.join(self.root, j["vehicle"], j["id"], "app_backup_*.xml"))
        return next((p for p in [j.get("app_saved")] + own if p and os.path.isfile(p)), "")

    def calibrated(self, vehicle):
        """uuid -> (сторона, час) для ESC, останнє повне налаштування яких на цьому борту пройдене. На іншій стороні воно недійсне."""
        out = {}
        for r in sorted(self.commission(), key=lambda r: r["time"]):
            if r.get("vehicle") == vehicle and r["mode"] == "full" and r["uuid"]:
                out[r["uuid"]] = (side_of(r["unit"]), r["time"]) if r["overall"] == "PASS" and r["unit"] else None
        return {u: x for u, x in out.items() if x}

    def not_ready(self, vehicle, uuid, place):
        x = self.calibrated(vehicle).get(uuid)
        return "" if x and x[0] == side_of(place) else "Цей ESC ще не відкалібровано для його місця на цьому борту. Спочатку пройдіть прошивку та калібрування"

    def unfinished(self):
        """Що пропонувати на початку роботи: перервані тести, розпочаті розставлення, борт із неповним набором тестів."""
        out, newest = [], ("", "")
        for v in self.vehicles():
            js = self.journals(v)
            for j in js:
                out.append({"kind": "load", "vehicle": v, "uuid": j["uuid"], "place": j["place"], "stage": j["stage"], "time": j["time"]})
            m, runs = self.meta(v), list_load(self.root, v)
            b = self.board(v) if m["plan"] and m["plan"].get("started") else None
            if b and b["active"]:
                out.append({"kind": "plan", "vehicle": v, "done": len(b["done"]), "total": len(b["analysis"]["moves"]) if b["analysis"] and not b["analysis"].get("error") else 0, "time": m["plan"]["started"]})
            last = max((r["time"] for r in runs if r["time"] >= m.get("since", "")), default="")
            newest = max(newest, (last, v))
        if newest[0] and not any(x["vehicle"] == newest[1] for x in out):
            b = self.board(newest[1])
            if b["missing"]:
                out.append({"kind": "board", "vehicle": newest[1], "missing": b["missing"], "time": newest[0]})
        return sorted(out, key=lambda x: x["time"], reverse=True)

    def restart(self, vehicle):
        """Випробувати борт заново: попередні тести лишаються в історії, але в порівнянні участі не беруть."""
        with self.lock:
            if not vehicle or self.busy() or self.phase == "setup":
                return "Стенд зайнятий"
            m = self.meta(vehicle)
            if m["plan"] and m["plan"].get("started") or self.journals(vehicle):
                return "Спочатку завершіть перерваний тест або розставлення моторів цього борту"
            m["since"], m["plan"] = now_iso(), None
            self.save_meta(vehicle, m)
        return ""

    def proceed(self, vehicle, uuid, fresh):
        """Продовжити перерваний тест із дротами або (fresh) лише повернути ESC у початковий стан."""
        with self.lock:
            if self.phase not in ("idle", "ready"):
                return "Стенд зайнятий"
            if self.st.phase not in ("idle", "finished"):
                return "Триває серія прошивки: спочатку завершіть її"
            j = self.journal(vehicle, uuid)
            if not j or j["stage"] == "first":
                return "Немає що продовжувати: повторіть тест цього мотора"
            if not self.st.demo and not os.path.isfile(j["state"].get("app_backup") or ""):
                return "Не знайдено збережені налаштування PPM цього ESC. Підключіть дроти за схемою і пройдіть повну прошивку та калібрування"
            self.vehicle = vehicle
            return self._launch(j["state"]["dev"], j["place"], j["swap"], j, "drop" if fresh else "go")

    def blocked(self, uuid):
        j = self.journal(self.vehicle, uuid)
        if j and j["stage"] != "first":
            return f"Тест цього ESC ({NAMES[j['place']].lower()}) перервано з переставленими дротами: спочатку завершіть його"
        t = self.meta(self.vehicle)["unsafe"].get(uuid)
        if not t or self.st.demo or any(r["uuid"] == uuid and r["mode"] == "full" and r["overall"] == "PASS" and r["time"] >= t for r in self.commission()):
            return ""
        return ("Попередній тест цього ESC перервано з переставленими дротами, PPM вимкнено. Підключіть дроти за схемою для його місця "
                "і пройдіть повну прошивку та налаштування")

    def resume(self):
        with self.lock:
            r = self.runner if self.phase == "running" else None
            if not r or not r.wait:
                return "Зараз немає паузи"
            r.go.set()
        return ""

    def write_id(self, place):
        with self.lock:
            if self.phase != "ready":
                return "Спочатку підключіть ESC"
            if self.st.phase not in ("idle", "finished"):
                return "Триває серія прошивки: спочатку завершіть її"
            if place not in PLACES:
                return "Вкажіть, де цей мотор стоїть на борту"
            if self.known and place not in (self.place, self.target):
                return f"Для цього ESC розраховано місце «{NAMES[self.target]}»"
            if self.known and crosses(place, self.place):
                return "Сторона змінюється: потрібні перестановка двох фаз і повне налаштування, VESC ID запишеться там"
            if self.blocked(self.device["uuid"]):
                return self.blocked(self.device["uuid"])
            self.phase, self.message, self.note = "writing", "", ""
        threading.Thread(target=self._write_id, args=(place, dict(self.device)), daemon=True).start()
        return ""

    # --- розставлення моторів за рекомендацією ---
    def rearrange(self, vehicle, on):
        with self.lock:
            if not vehicle:
                return "Введіть номер борту"
            if self.phase not in ("idle", "ready") or self.st.phase not in ("idle", "finished"):
                return "Стенд або станція зайняті"
            b = self.board(vehicle)
            if on:
                if b["active"]:
                    return ""
                self.replan(vehicle)
            elif b["active"] and (b["done"] or self.meta(vehicle)["plan"].get("bad")):
                return "Частину моторів уже перекалібровано для нових місць: завершіть розставлення, інакше два ESC опиняться на одному місці"
            m = self.meta(vehicle)
            if on and b["partial"]:
                return "Місця підбираються за всіма вимірами. Спочатку випробуйте рух назад, малий газ і рушання: " + ", ".join(NAMES[p].lower() for p in b["partial"])
            if not m["plan"]:
                return "Переставляти нічого не потрібно" if on else ""
            m["plan"].pop("started", None)
            if on:
                m["plan"]["started"] = now_iso()
            self.save_meta(vehicle, m)
            self.phase, self.device, self.vehicle, self.message, self.note, self.last = "idle", None, vehicle, "", "", None
        return ""

    def setup(self, ack):
        """Повна прошивка й калібрування підключеного ESC для його нового місця."""
        with self.lock:
            if self.phase != "ready":
                return "Спочатку підключіть ESC"
            if self.st.phase not in ("idle", "finished"):
                return "Триває серія прошивки: спочатку завершіть її"
            uuid, place = self.device["uuid"], self.target
            b = self.board(self.vehicle)
            if not (b["active"] and self.known and place and crosses(place, self.place)) or uuid in b["done"]:
                return "Цей ESC зараз не потребує калібрування"
            if not ack:
                return "Підтвердіть, що ланцюг знято й дроти переставлено"
            self.cancel.clear()
            err = self.st.start([place], False, self.vehicle, expect=uuid)
            if err:
                return err
            self.phase, self.message, self.note, self.log = "setup", "", "", []
        threading.Thread(target=self._setup, args=(uuid, place), daemon=True).start()
        return ""

    def _setup(self, uuid, place):
        """Веде звичайну серію станції з одного комплекту: підтвердження оператор уже дав на сторінці стенда."""
        st, sent, ok, err, table = self.st, None, False, "", None
        while True:
            time.sleep(0.15)
            with st.lock:
                phase, msg, warn = st.phase, st.message, st.warn
                u = next(x for x in st.units if x["code"] == place)
                if phase == "unit_done":
                    ok, err, table = u["status"] == "PASS", u["error"], (st.runner.dev or {}).get("hall_table")
            if phase == "finished":
                break
            if phase == "unit_done":
                st.post_action("next" if ok else "skip")
            elif phase == "await_connect" and (msg or self.cancel.is_set()):
                err = msg or "Зупинено оператором"
                st.post_action("abort")
            elif phase == "await_connect" and sent != warn:  # warn: цей UUID раніше був на іншому місці, саме це ми й робимо
                sent = warn
                st.post_action("start", {"ack": True})
        try:
            if ok:
                run = next((r for r in list_load(self.root, self.vehicle) if r["uuid"] == uuid and r["overall"] == "PASS" and r["hall_swapped"]), None)
                bad = wires_wrong(table, run["hall_swapped"]) if table and run else ""
                if bad:
                    m = self.meta(self.vehicle)
                    m["plan"].setdefault("bad", {})[uuid] = now_iso()
                    self.save_meta(self.vehicle, m)
                    ok, err = False, f"За Холлами {bad}: мотор крутитиметься в інший бік. Вимкніть живлення, перевірте дроти за схемою і повторіть калібрування"
                elif st.demo:
                    self.demo_done(self.vehicle, place, uuid)
            if ok:
                self.replan(self.vehicle)  # якщо це був останній мотор, план завершено
        except Exception as e:
            ok, err = False, repr(e)
        self.say(f"Калібрування для місця «{NAMES[place]}»: " + ("пройдено" if ok else err or "помилка"))
        with self.lock:
            self.phase, self.device = "idle", None
            self.message, self.note = ("", f"{NAMES[place]}: відкалібровано, VESC ID {VESC_IDS[place]} записано") if ok else (f"{NAMES[place]}: {err or st.message or 'помилка'}", "")

    def _write_id(self, place, info):
        n, err, step = VESC_IDS[place], "", False
        try:
            step = self.board(self.vehicle)["active"]
            if self.st.demo:
                time.sleep(0.5)
            else:
                err = self._write_id_hw(n, info)
            if not err:
                self.remember_id(info["uuid"], n, True)
                self.replan(self.vehicle)
        except Exception as e:
            err = repr(e)
        self.say(f"VESC ID {n} ({NAMES[place]}): " + (err or "записано й перевірено"))
        where = self.locate(self.vehicle, info["uuid"])
        with self.lock:
            self.phase = "ready"
            self.message, self.note = (f"VESC ID не записано: {err}", "") if err else ("", f"VESC ID {n} записано й перевірено")
            if not err:
                self.device = dict(info, vesc_id=n)
                self.place, self.target, self.known = where[0] or place, where[1] or place, True
                if step:  # крок розставлення виконано: чекаємо наступний мотор
                    self.phase, self.device, self.note = "idle", None, f"{NAMES[place]}: {self.note}"

    def _write_id_hw(self, n, info):
        """Повний app-конфіг читається з ESC, змінюється лише controller_id, результат звіряється. Повертає текст помилки."""
        now, err = self.st.probe(0)
        if err:
            return err
        if now["uuid"] != info["uuid"]:
            return "підключено інший ESC, ніж під час перевірки"
        out = os.path.join(self.root, self.vehicle, "ids", f"{datetime.now():%Y%m%d_%H%M%S}_{info['uuid'][-8:]}")
        os.makedirs(out, exist_ok=True)
        ec.LOG_DIR = out
        tool = self.resolve(self.tool_for(f"{now['major']}.{now['minor']:02d}", self.st.cfg["vesc_tool"]))
        before, new, after = (os.path.join(out, f"app_{x}.xml") for x in ("before", "new", "after"))
        ok, log = ec.vesc_tool(tool, now["port"], "--getAppConf", before)
        if not (ok and os.path.exists(before)):
            return f"не вдалося прочитати app-конфіг: {log[-200:]}"
        with open(before, encoding="utf-8") as f:
            text = f.read()
        with open(new, "w", encoding="utf-8") as f:
            f.write(ec.app_text_with_id(text, n))
        ok, log = ec.vesc_tool(tool, now["port"], "--setAppConf", new)
        if not ok:
            return f"запис не вдався: {log[-200:]}"
        ok, log = ec.vesc_tool(tool, now["port"], "--getAppConf", after)
        if not (ok and os.path.exists(after)):
            return f"записано, але не вдалося прочитати назад: {log[-200:]}"
        return "; ".join(ec.compare(ec.read_flat_xml(new), ec.read_flat_xml(after)))[:400]

    def save_config(self, new):
        if self.busy():
            return "Налаштування не можна змінювати під час тесту"
        try:
            self.cfg = clean_config(new, self.cfg)
        except ValueError as e:
            return str(e)
        os.makedirs(os.path.dirname(self.conf_path), exist_ok=True)
        with open(self.conf_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=2)
        if self.vehicle:
            self.replan(self.vehicle)
        return ""

    # --- дії оператора ---
    def identify(self, vehicle):
        with self.lock:
            if not vehicle:
                return "Введіть номер борту: S і 4 цифри, наприклад S0123"
            if self.busy():
                return "Стенд зайнятий"
            if self.st.phase not in ("idle", "finished"):
                return "Триває серія прошивки: спочатку завершіть її"
            self.vehicle, self.phase, self.message, self.note, self.device, self.last = vehicle, "checking", "", "", None, None
        threading.Thread(target=self._identify, daemon=True).start()
        return ""

    def _identify(self):
        info, err, place, target = None, "", "", ""
        try:
            load = list_load(self.root, self.vehicle)
            self.replan(self.vehicle)
            if self.st.demo:
                done = {r["place"] for r in load if r["overall"] == "PASS"}
                ids = self.meta(self.vehicle)["ids"]
                turn = [x for x in PLACES if x not in done] or [x for x in PLACES if not ids.get(demo_uuid(x), {}).get("written")] or ["FL"]
                b = self.board(self.vehicle)
                left = [x["uuid"] for x in b["analysis"]["moves"] if x["uuid"] not in b["done"]] if b["active"] else []
                info = {"hw": "75_300_R2", "major": 7, "minor": 0, "uuid": left[0] if left else demo_uuid(turn[0])}
                info["vesc_id"] = ids.get(info["uuid"], {}).get("id", 48)
                place, target = self.locate(self.vehicle, info["uuid"])
                place, target = place or turn[0], target or turn[0]
            else:
                info, err = self.st.probe(0)
                if info:
                    v = ec.Vesc(info["port"])
                    try:
                        info["vesc_id"] = v.controller_id()
                    finally:
                        v.close()
                    time.sleep(0.7)
                    place, target = self.locate(self.vehicle, info["uuid"])
                    if place and info["vesc_id"] is not None:
                        self.remember_id(info["uuid"], info["vesc_id"], False)
                    err = self.blocked(info["uuid"])
                    if err and self.journal(self.vehicle, info["uuid"]):
                        info = None  # сторінка запропонує продовжити перерваний тест
        except Exception as e:
            err = repr(e)
        gate = self.not_ready(self.vehicle, info["uuid"], place) if info else ""
        with self.lock:
            self.gate = gate
            self.device, self.message, self.place, self.target, self.known = info, err, place, target, bool(place)
            self.phase = "ready" if info else "idle"

    def start(self, place, swap, acks):
        with self.lock:
            if self.phase != "ready":
                return "Спочатку підключіть ESC"
            if self.st.phase not in ("idle", "finished"):
                return "Триває серія прошивки: спочатку завершіть її"
            if place not in PLACES:
                return "Вкажіть, де цей мотор стоїть на борту"
            if self.known and place != self.place:
                return f"За звітами цей ESC стоїть на місці «{NAMES[self.place]}»"
            if self.blocked(self.device["uuid"]):
                return self.blocked(self.device["uuid"])
            if not acks:
                return "Підтвердіть готовність стенда"
            err = self.not_ready(self.vehicle, self.device["uuid"], place)
            if err:
                return err
            return self._launch(self.device, place, bool(swap))

    def _launch(self, info, place, swap, j=None, mode=None):
        """Новий прогін або (j, mode) продовження перерваного. Викликати під self.lock."""
        c, uuid = self.st.cfg, info["uuid"]
        t = datetime.now()
        while True:  # папка завжди нова: у старій можуть лежати збережені налаштування PPM перерваного тесту
            rid = j["id"] if j else f"{t:%Y%m%d_%H%M%S}_{place}_{uuid[-8:]}"
            out = os.path.join(self.root, self.vehicle, rid)
            if j or not os.path.exists(out):
                break
            t += timedelta(seconds=1)
        tool = self.tool_for(f"{info['major']}.{info['minor']:02d}", c["vesc_tool"])
        if not self.st.demo and not os.path.isfile(self.resolve(tool)):
            return f"Не знайдено VESC Tool: {self.resolve(tool)}"
        argv = ["--vesc-tool", self.resolve(tool), "--mc-xml", self.resolve(c["mc_xml"]), "--app-xml", self.resolve(c["app_xml"]), "--out", out,
                "--yes", "--quick", "--vehicle", self.vehicle, "--hw-name", c["hw_name"]] + (["--port", c["port"]] if c["port"] else [])
        r = (DemoLoadRunner if self.st.demo else LoadRunner)(
            ec.build_parser().parse_args(argv), dict(j["cfg"] if j else self.cfg), place, swap, on_log=self.say, on_stage=self._stage, cancel=self.cancel)
        r.stamp = rid[:15]
        r.on_unsafe = lambda flag: self.mark_unsafe(uuid, flag)
        saved = self.saved_app(None if j else self.journal(self.vehicle, uuid))  # перший етап перервано: на ESC міг лишитися NoApp
        head = {"vehicle": self.vehicle, "uuid": uuid, "place": place, "swap": swap, "id": rid, "cfg": r.c, "app_saved": saved}
        r.on_save = lambda stage: self.save_journal(dict(head, stage=stage, state=r.state()))
        if j:
            r.load_state(j["state"], mode)
            r.resume_stage = j["stage"]
        else:
            r.app_saved = saved
            self.save_journal(dict(head, stage="first"))
        self.cancel.clear()
        self.log, self.runner, self.run_uuid = [], r, uuid
        self.phase, self.place, self.device, self.message, self.note, self.last = "running", place, info, "", "", None
        threading.Thread(target=self._run, args=(uuid, out), daemon=True).start()
        return ""

    def _stage(self, text):
        with self.lock:
            self.stage = text

    def _run(self, uuid, out):
        r = self.runner
        ident = r.s1_identify

        def same():  # між перевіркою і стартом ESC могли переключити
            return ident() and (r.dev["uuid"] == uuid or r.step("Ідентифікація", "FAIL", "підключено інший ESC, ніж під час перевірки"))
        r.s1_identify = same
        try:
            r.run()
        except Exception as e:
            self.say(f"Помилка: {e!r}")
            with self.lock:
                self.message = f"Помилка: {e!r}"
        try:
            if not r.app_overridden and not r.unsafe and (not r.app_saved or r.app_backup):  # ESC у початковому стані: продовжувати нічого
                path = os.path.join(self.root, self.vehicle, "active", uuid + ".json")
                if os.path.exists(path):
                    os.remove(path)
            if r.overall:
                self.replan(self.vehicle)
        except Exception as e:
            self.say(f"Рекомендацію не збережено: {e!r}")
        with self.lock:
            self.phase, self.stage, self.device, self.last = "idle", "", None, os.path.basename(out)

    def stop(self):
        self.cancel.set()
        if self.phase == "setup":
            return self.st.post_action("stop")
        with self.lock:
            if self.phase == "ready":
                self.phase, self.device = "idle", None

    # --- дані для сторінки ---
    def state(self):
        with self.lock:
            r = self.runner if self.phase == "running" else None
            poles = r.quick_poles if r and r.quick_poles else 16
            s = r.sample if r else None
            u = next((x for x in self.st.units if x["status"] == "running"), None) if self.phase == "setup" else None
            return {"setup": {"stage": self.st.stage, "progress": self.st.progress, "steps": [[x["step"], x["status"]] for x in u["steps"]] if u else []} if self.phase == "setup" else None,
                    "fw": self.st.cfg["fw_version"] if self.st.cfg["fw_mode"] != "skip" else "", "fw_force": self.st.cfg["fw_mode"] == "force",
                    "version": "", "demo": self.st.demo, "phase": self.phase, "vehicle": self.vehicle, "device": self.device, "place": self.place, "target": self.target, "known": self.known,
                    "note": self.note, "ids": VESC_IDS, "wait": r.wait if r else None,
                    "stage": self.stage, "message": self.message, "cfg": self.cfg, "last": self.last, "root": self.root, "log": self.log[-60:],
                    "other_busy": self.st.phase not in ("idle", "finished"), "poles": poles, "sample": s,
                    "energy_kj": round(r.energy / 1000, 1) if r else 0, "not_ready": self.gate if self.phase == "ready" else "", "live": thin(list(r.telemetry), 300) if r else []}

    def vehicles(self):
        names = {r["vehicle"] for r in self.commission() if r.get("vehicle")}
        if os.path.isdir(self.root):
            names |= {n for n in os.listdir(self.root) if VEH_RE.match(n)}
        return sorted(names)

    def board(self, vehicle):
        runs = list_load(self.root, vehicle)
        com, m = self.commission(), self.meta(vehicle)
        where, _, done, active = self.where(vehicle, runs, com, m)
        seen = {}  # останній відомий VESC ID кожного ESC
        for t, u, n in sorted([(r["time"], r["uuid"], r["vesc_id"]) for r in com if r.get("vesc_id") is not None]
                              + [(x["time"], u, x["id"]) for u, x in m["ids"].items()]):
            seen[u] = n
        good = {}
        for r in runs:
            if r["overall"] == "PASS" and r["time"] >= m.get("since", ""):
                good.setdefault(r["uuid"], []).append(r)
        units = {p: next((u for u, q in where.items() if q == p), "") for p in PLACES}
        good = {u: [merged(rr)] + rr[1:] for u, rr in good.items()}
        missing = [p for p in PLACES if units[p] not in good]
        lev = level({u: good[u][0] for u in units.values() if u in good})
        cal = self.calibrated(vehicle)
        out = {"vehicle": vehicle, "ids": VESC_IDS, "units": {p: {"uuid": u, "run": lev.get(u), "setup": cal[u][1] if u in cal and cal[u][0] == side_of(p) else "", "count": len(good.get(u, [])), "vesc_id": seen.get(u)} for p, u in units.items()},
               "runs": runs, "missing": missing, "analysis": None, "done": sorted(done), "active": active, "raw_units": units, "good": good}
        out["uncal"] = [p for p in PLACES if not out["units"][p]["setup"]]
        out["unfinished"] = [{"uuid": j["uuid"], "place": j["place"], "stage": j["stage"], "time": j["time"],
                              "results": j.get("state", {}).get("results", [])} for j in self.journals(vehicle)]
        backs = {u: lev[u] for p, u in units.items() if u in lev and any(x["side"] == side_of(p) for x in lev[u]["extra"])}
        out["back"] = back_board(units, backs)
        # мотори, у яких не вистачає частини вимірів: доки їх немає, підбір попередній і розставлення не починаємо
        out["partial"] = [p for p in PLACES if units[p] in lev and units[p] not in backs] if self.cfg["back"] and not active else []
        if not missing:
            out["analysis"] = analyse(units, good, self.cfg["min_gain"], m["plan"]["assign"] if active else None)
        return out

    def csv(self, vehicle):
        f = io.StringIO()
        w = csv.writer(f, delimiter=";")
        w.writerow(["Борт", "Місце", "UUID", "Час", "Результат", "Дроти", "Ступінь, %", "duty", "об/хв", "об/хв зведені", "I мотора, А",
                    "I батареї, А", "Батарея, В", "P батареї, Вт", "Момент (оцінка), Нм", "ККД (оцінка), %", "Під навантаженням", "Вимір", "Напрямок", "Розгін з місця, с", "Ривок"])
        dec = lambda v: "" if v is None else str(v).replace(".", ",")
        for r in list_load(self.root, vehicle):
            for x in r["results"] + r["extra"]:
                w.writerow([vehicle, NAMES[r["place"]], r["uuid"], r["time"], r["overall"], {"L": "ліва", "R": "права"}.get(x.get("side"), ""),
                            *(dec(x.get(k)) for k in ("pct", "duty", "rpm", "rpm_ref", "i_motor", "i_in", "vin", "p_in", "torque", "eff")), "так" if x["loaded"] else "ні",
                            "малий газ" if x.get("low") else "ступінь", WAY_UA[x.get("way", 1)], "", ""])
            for x in r["starts"]:
                w.writerow([vehicle, NAMES[r["place"]], r["uuid"], r["time"], r["overall"], {"L": "ліва", "R": "права"}[x["side"]], START_GAS, "", dec(x["rpm"]), "",
                            dec(x["i_max"]), *[""] * 6, "рушання", WAY_UA[x["way"]], dec(x["t"]) if x["ok"] else "не рушив", "так" if x["kick"] else "ні"])
        return "\ufeff" + f.getvalue()
