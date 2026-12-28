#!/usr/bin/env python3
"""
Диагностика: подаёт на ESC малый ток и малую скважность напрямую и печатает отклик.
Мотор должен быть закреплён и свободен. ESC подключён по USB и питается от аккумулятора.
Запуск:  python diag_spin.py [--port COM4] [--currents 3,6,10] [--yes]
"""
import argparse
import struct
import time

import esc_commission as e

COMM_SET_DUTY = 5
COMM_TERMINAL_CMD = 20
COMM_PRINT = 21


def terminal(v, cmd, wait=1.5):
    v.send(bytes([COMM_TERMINAL_CMD]) + cmd.encode())
    out, t0 = [], time.time()
    while time.time() - t0 < wait:
        p = v.recv(0.2)
        if p and p[0] == COMM_PRINT:
            out.append(p[1:].decode(errors="replace").rstrip())
    return out


def hold(v, label, send, secs):
    mx = {"i_motor": 0.0, "i_in": 0.0, "duty": 0.0, "erpm": 0, "t_fet": 0.0}
    last, t0 = None, time.time()
    try:
        while time.time() - t0 < secs:
            send()
            s = v.values()
            if s:
                last = s
                for k in mx:
                    mx[k] = max(mx[k], abs(s[k]))
            time.sleep(0.05)
    finally:
        v.set_current(0)
    print(f"{label:>16}: |I_мотор|={mx['i_motor']:.2f} А  |I_вх|={mx['i_in']:.2f} А  "
          f"|duty|={mx['duty']:.3f}  |ERPM|={mx['erpm']}  Vin={last['vin'] if last else '?'}  "
          f"fault={last['fault'] if last else '?'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--currents", default="3,6,10")
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    if not a.yes and input("Мотор закреплён и свободен? Enter - продолжить, q - отмена: ").lower() == "q":
        return
    v = e.Vesc(e.find_port(a.port, 10))
    try:
        print("fw:", v.fw_version())
        s = v.values()
        print("покой:", s)
        for line in terminal(v, "faults"):
            print("  terminal:", line)
        for c in [float(x) for x in a.currents.split(",")]:
            hold(v, f"ток +{c:g} А", lambda c=c: v.set_current(c), 1.5)
            time.sleep(1.0)
            hold(v, f"ток -{c:g} А", lambda c=c: v.set_current(-c), 1.5)
            time.sleep(1.0)
        hold(v, "duty +0.05", lambda: v.send(bytes([COMM_SET_DUTY]) + struct.pack(">i", 5000)), 1.5)
    finally:
        try:
            v.set_current(0)
        finally:
            v.close()


if __name__ == "__main__":
    main()
