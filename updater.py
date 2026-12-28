"""Перевірка та встановлення оновлень станції з GitHub Releases.

Реліз vX.Y.Z збирає GitHub Actions (.github/workflows/build.yml) і додає до нього esc_station.exe та esc_station.exe.sha256.
Оновлюється лише зібраний exe: новий файл завантажується поруч, звіряється SHA-256, старий перейменовується в *.old,
станція перезапускається. Firmware, Presets, Conf і звіти поруч з exe оновлення не чіпає."""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

REPO = "godzyki/esc-station"
API = os.environ.get("ESC_UPDATE_API") or f"https://api.github.com/repos/{REPO}/releases/latest"  # змінна - лише для перевірки оновлень
EXE_NAME = "esc_station.exe"
FROZEN = getattr(sys, "frozen", False)


def parse(v):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(v or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def _get(url, timeout=10):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "esc-station-updater"}), timeout=timeout)


def check(current):
    out = {"latest": "", "available": False, "error": "", "notes": "", "url": "", "sha_url": ""}
    try:
        with _get(API) as r:
            rel = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        out["error"] = "релізів ще немає" if e.code == 404 else f"GitHub відповів {e.code}"
        return out
    except Exception as e:
        out["error"] = f"немає зв'язку з GitHub ({getattr(e, 'reason', e)})"
        return out
    files = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets", [])}
    tag = parse(rel.get("tag_name"))
    if not tag:
        out["error"] = f"незрозумілий номер релізу: {rel.get('tag_name')!r}"
        return out
    out.update(latest=".".join(map(str, tag)), notes=(rel.get("body") or "")[:600], url=files.get(EXE_NAME) or "", sha_url=files.get(EXE_NAME + ".sha256") or "")
    out["available"] = tag > parse(current) and bool(out["url"] and out["sha_url"])  # без файлів реліз ще збирається
    return out


def _remove(path):
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def cleanup():
    """Прибирає старий exe після оновлення: він звільняється за кілька секунд після перезапуску."""
    if FROZEN:
        def work():
            for _ in range(30):
                if _remove(sys.executable + ".old") and _remove(sys.executable + ".new"):
                    return
                time.sleep(1)
        threading.Thread(target=work, daemon=True).start()


def install(info, progress=lambda pct: None):
    """Завантажує новий exe і ставить на місце поточного. Повертає текст помилки або ""."""
    if not FROZEN:
        return "самооновлення працює лише в зібраному exe"
    exe = sys.executable
    new, old = exe + ".new", exe + ".old"
    try:
        with _get(info["sha_url"]) as r:
            want = r.read(200).decode("ascii", "replace").split()[0].lower()
        h = hashlib.sha256()
        with _get(info["url"], 60) as r, open(new, "wb") as f:
            size, got = int(r.headers.get("Content-Length") or 0), 0
            while chunk := r.read(1 << 18):
                h.update(chunk)
                f.write(chunk)
                got += len(chunk)
                progress(100 * got // size if size else 0)
        if h.hexdigest() != want:
            _remove(new)
            return "контрольна сума не збіглася, оновлення скасовано"
        if not _remove(old):
            return f"не вдалося прибрати {os.path.basename(old)}: перезапустіть станцію й повторіть"
        os.rename(exe, old)  # запущений exe на Windows можна перейменувати, але не перезаписати
        try:
            os.rename(new, exe)
        except OSError:
            os.rename(old, exe)
            raise
        return ""
    except Exception as e:
        _remove(new)
        return f"не вдалося оновити: {e}"


def relaunch():
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")  # новий exe розпаковується заново
    args = [a for a in sys.argv[1:] if a not in ("--no-browser", "--after-update")]
    subprocess.Popen([sys.executable] + args + ["--no-browser", "--after-update"], env=env, close_fds=True,
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
