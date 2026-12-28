"""Перевірка та встановлення оновлень станції з GitHub Releases (репозиторій godzyki/esc-station).

Релізи створює GitHub Actions при пуші тега vX.Y.Z; до релізу додаються esc_station.exe та esc_station.exe.sha256.
Самооновлення працює лише для зібраного exe: старий exe перейменовується в *.old, новий стає на його місце,
станція перезапускається. Перед заміною перевіряється SHA-256."""
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request

try:
    from _version import VERSION  # генерується під час збірки (див. build.py / workflow)
except Exception:
    VERSION = "dev"

REPO = "godzyki/esc-station"
API = os.environ.get("ESC_UPDATE_API") or f"https://api.github.com/repos/{REPO}/releases/latest"  # змінна — лише для тестів
EXE_NAME = "esc_station.exe"
SHA_NAME = "esc_station.exe.sha256"
FROZEN = getattr(sys, "frozen", False)


def _parse(v):
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(v or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def _get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "esc-station-updater", "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)


def check():
    """Повертає dict: ok, latest, available, url, notes, error."""
    out = {"ok": False, "latest": "", "available": False, "url": "", "sha_url": "", "notes": "", "error": ""}
    try:
        with _get(API) as r:
            rel = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        out["error"] = f"не вдалося зв'язатися з GitHub: {e}"
        return out
    tag = rel.get("tag_name", "")
    latest, cur = _parse(tag), _parse(VERSION)
    assets = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets", [])}
    out.update(ok=True, latest=tag, notes=(rel.get("body") or "")[:600], url=assets.get(EXE_NAME, ""),
               sha_url=assets.get(SHA_NAME, ""))
    if latest is None:
        out.update(ok=False, error=f"нерозпізнаний тег релізу: {tag!r}")
    elif cur is None:  # dev-збірка: порівнювати нічого
        out["available"] = False
    else:
        out["available"] = latest > cur and bool(out["url"])
    return out


def cleanup_old():
    """Після оновлення прибираємо залишки попереднього exe."""
    if not FROZEN:
        return
    exe = sys.executable
    for p in (exe + ".old", os.path.splitext(exe)[0] + ".new.exe"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def download_and_swap(info):
    """Завантажує новий exe, перевіряє SHA-256 і ставить на місце поточного. Повертає (ok, повідомлення)."""
    if not FROZEN:
        return False, "самооновлення працює лише в зібраному exe (запуск зі скрипта: git pull)"
    if not info.get("url") or not info.get("sha_url"):
        return False, "у релізі немає esc_station.exe або esc_station.exe.sha256"
    exe = sys.executable
    new = os.path.splitext(exe)[0] + ".new.exe"
    try:
        with _get(info["sha_url"]) as r:
            want = r.read().decode("utf-8", "replace").split()[0].strip().lower()
        h = hashlib.sha256()
        with _get(info["url"], timeout=60) as r, open(new, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest().lower() != want:
            os.remove(new)
            return False, "контрольна сума не збіглася, оновлення скасовано"
        old = exe + ".old"
        if os.path.exists(old):
            os.remove(old)
        os.replace(exe, old)   # запущений exe на Windows можна перейменувати, але не перезаписати
        os.replace(new, exe)
        return True, "оновлено"
    except Exception as e:
        try:
            if os.path.exists(new):
                os.remove(new)
        except OSError:
            pass
        return False, f"помилка оновлення: {e}"


def relaunch(extra_args=()):
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # новий процес розпаковується заново, а не користується папкою старого
    args = [a for a in sys.argv[1:] if a != "--no-browser"] + list(extra_args)
    subprocess.Popen([sys.executable] + args, env=env, close_fds=True)
