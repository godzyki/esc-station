#!/usr/bin/env python3
"""
Інсталятор станції для власних ПК: esc_station.exe разом із VESC Tool в одному файлі, інтернет не потрібен.
Збирає build_setup.py. У публічний реліз не входить: політика торгової марки VESC не дозволяє викладати VESC Tool на інших ресурсах.

Наявні Conf, звіти, прошивки, пресети та VESC Tool у папці не змінюються. Новіша станція не замінюється старішою.
Без вікна: esc_station_setup.exe --silent --dir <папка> [--no-shortcut] [--no-run]
"""
import argparse
import os
import re
import shutil
import subprocess
import sys

DATA = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "payload")
DEFAULT_DIR = r"C:\ESC Station"
EXE, TOOLS = "esc_station.exe", "VESC Tool"
ENV = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")  # станція - окрема програма, а не частина інсталятора


def payload_version():
    with open(os.path.join(DATA, "version.txt"), encoding="utf-8") as f:
        return f.read().strip()


def number(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(map(int, m.groups())) if m else (0, 0, 0)


def installed_version(exe):
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60, env=ENV, stdin=subprocess.DEVNULL, creationflags=0x08000000)
        return number(r.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return (0, 0, 0)


def put(src, dst):
    """Спершу поруч, потім заміна: обірване копіювання не лишить пошкодженого файлу."""
    tmp = dst + ".part"
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def install(folder, say=lambda t: None):
    """Повертає (помилка або "", що зроблено)."""
    folder, done = os.path.abspath(folder), []
    try:
        os.makedirs(os.path.join(folder, TOOLS), exist_ok=True)
        exe = os.path.join(folder, EXE)
        say("Копіюю станцію…")
        if os.path.exists(exe) and installed_version(exe) >= number(payload_version()):
            done.append("станція вже така сама або новіша, залишено")
        else:
            try:
                put(os.path.join(DATA, EXE), exe)
            except PermissionError:
                return "Не вдалося записати esc_station.exe. Закрийте станцію, якщо вона запущена, або оберіть іншу папку", done
            done.append("станція " + payload_version())
        for n in sorted(os.listdir(os.path.join(DATA, TOOLS))):
            dst = os.path.join(folder, TOOLS, n)
            if os.path.exists(dst):
                done.append(f"{n} вже є, залишено")
                continue
            say(f"Копіюю {n}…")
            put(os.path.join(DATA, TOOLS, n), dst)
            done.append(n)
        return "", done
    except PermissionError:
        return "Немає права запису в цю папку. Оберіть іншу", done
    except OSError as e:
        return f"Не вдалося встановити: {e.strerror or e}", done


def shortcut(folder):
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) ($env:ESC_LNK+'.lnk')));"
              "$s.TargetPath=Join-Path $env:ESC_DIR 'esc_station.exe';$s.WorkingDirectory=$env:ESC_DIR;$s.Save()")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env=dict(os.environ, ESC_DIR=folder, ESC_LNK="Станція ESC"),
                       capture_output=True, stdin=subprocess.DEVNULL, creationflags=0x08000000)
    return r.returncode == 0


def launch(folder):
    subprocess.Popen([os.path.join(folder, EXE)], cwd=folder, env=ENV, close_fds=True, creationflags=subprocess.CREATE_NEW_CONSOLE)


def window(start):
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, ttk
    root = tk.Tk()
    root.title("Встановлення станції ESC")
    root.resizable(False, False)
    f = ttk.Frame(root, padding=18)
    f.grid()
    path, lnk, run, q = tk.StringVar(value=start), tk.BooleanVar(value=True), tk.BooleanVar(value=True), queue.Queue()
    ttk.Label(f, text=f"Станція ESC {payload_version()} разом із VESC Tool", font=("Segoe UI", 13, "bold")).grid(columnspan=2, sticky="w")
    ttk.Label(f, text="Папка встановлення. Якщо станція там уже є, налаштування та звіти збережуться.").grid(columnspan=2, sticky="w", pady=(10, 4))
    ttk.Entry(f, textvariable=path, width=58).grid(row=2, column=0, sticky="we")

    def pick():
        d = filedialog.askdirectory(parent=root, title="Папка встановлення", mustexist=False)
        if d:
            path.set(os.path.normpath(d))
    browse = ttk.Button(f, text="Вибрати…", command=pick)
    browse.grid(row=2, column=1, padx=(8, 0))
    ttk.Checkbutton(f, text="Створити ярлик на робочому столі", variable=lnk).grid(columnspan=2, sticky="w", pady=(10, 0))
    ttk.Checkbutton(f, text="Запустити станцію після встановлення", variable=run).grid(columnspan=2, sticky="w")
    msg = ttk.Label(f, text="", wraplength=520)
    msg.grid(columnspan=2, sticky="w", pady=(12, 0))
    bar = ttk.Progressbar(f, mode="indeterminate", length=520)
    go = ttk.Button(f, text="Встановити")
    go.grid(row=8, column=0, columnspan=2, sticky="e", pady=(12, 0))

    def work(folder, make, start_it):
        err, done = install(folder, lambda t: q.put(("say", t)))
        if not err and make and not shortcut(folder):
            done.append("ярлик створити не вдалося")
        if not err and start_it:
            launch(folder)
        q.put(("end", err, done))

    def poll():
        while not q.empty():
            m = q.get()
            if m[0] == "say":
                msg.config(text=m[1], foreground="")
                continue
            bar.stop()
            bar.grid_remove()
            if m[1]:
                msg.config(text=m[1], foreground="#b00020")
                go.config(state="normal")
                browse.config(state="normal")
            else:
                msg.config(text="Готово: " + "; ".join(m[2]) + ".", foreground="")
                go.config(text="Закрити", command=root.destroy, state="normal")
            return
        root.after(100, poll)

    def begin():
        if not os.path.isabs(path.get().strip()):
            msg.config(text="Вкажіть повний шлях до папки, наприклад " + DEFAULT_DIR, foreground="#b00020")
            return
        go.config(state="disabled")
        browse.config(state="disabled")
        bar.grid(row=7, columnspan=2, pady=(8, 0))
        bar.start()
        threading.Thread(target=work, args=(os.path.abspath(path.get().strip()), lnk.get(), run.get()), daemon=True).start()
        poll()
    go.config(command=begin)
    root.mainloop()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default=DEFAULT_DIR)
    p.add_argument("--silent", action="store_true")
    p.add_argument("--no-shortcut", action="store_true")
    p.add_argument("--no-run", action="store_true")
    a = p.parse_args()
    if not a.silent:
        return window(a.dir)
    err, _ = install(a.dir)
    if err:
        return 1
    if not a.no_shortcut:
        shortcut(os.path.abspath(a.dir))
    if not a.no_run:
        launch(os.path.abspath(a.dir))


if __name__ == "__main__":
    sys.exit(main())
