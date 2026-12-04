#!/usr/bin/env python3
"""Flow system service.

Serves the built-in shell UI and provides a small JSON API for the
touch interface. Runs as root on 127.0.0.1:8765 and is reachable only
through the engine port (8766), which is what the UI talks to.
"""
import json
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

VERSION = "2.0-beta"
CODENAME = "Takt"
WEB_DIR = "/opt/tactos/shell/web"


def current_user():
    """The account the desktop belongs to — the one that logged in.

    Nothing is hard-coded any more: the greeter creates the account, so the
    name is only known at run time. Resolution order:
      1. /run/tactos/session-user  — written by tactos-autologin (greeter path)
      2. $TACTOS_USER              — set by the session script when it knows
      3. the first human account (uid >= 1000) that is not a system one
      4. "user"                    — last resort so the paths are at least sane
    """
    for path in ("/run/tactos/session-user",):
        try:
            with open(path) as f:
                name = f.read().strip()
            if name and re.match(r"^[a-zA-Z0-9._-]+$", name):
                return name
        except OSError:
            pass
    env = os.environ.get("TACTOS_USER", "").strip()
    if env and re.match(r"^[a-zA-Z0-9._-]+$", env):
        return env
    try:
        with open("/etc/passwd") as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if len(p) < 7:
                    continue
                try:
                    uid = int(p[2])
                except ValueError:
                    continue
                if uid < 1000 or uid >= 65000:
                    continue
                if p[6].endswith(("nologin", "false", "sync")):
                    continue
                if p[0] == "nobody":
                    continue
                return p[0]
    except OSError:
        pass
    return "user"


def user_home(name=None):
    """Home directory of an account, straight from /etc/passwd."""
    name = name or current_user()
    try:
        with open("/etc/passwd") as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if len(p) >= 6 and p[0] == name:
                    return p[5]
    except OSError:
        pass
    return "/home/" + name


def path_in_home(*parts):
    return os.path.join(user_home(), *parts)


def notes_file():
    return path_in_home(".tactos", "notes.txt")


def download_dir():
    return path_in_home("Downloads")


def home_dirs():
    return [path_in_home("Desktop"), path_in_home("Documents"),
            path_in_home("Downloads"), path_in_home("Pictures")]

PACKAGES = {
    "files": [["pcmanfm", "gtk3"]],
    "files-system": [["pcmanfm", "gtk3"]],
    "browser": [["firefox-esr"]],
    "exe": [],
    "keyboard": [["onboard"]],
    "settings": [],
    "terminal": [["xterm"]],
    "updates": [],
    "capture": [["scrot", "imagemagick"]],
    "info": [["fastfetch"]],

    "network": [["network-manager"], ["wpasupplicant"]],
    "audio": [["pipewire", "pipewire-pulse", "pulseaudio-utils", "wireplumber"]],
    "display": [["xorg", "xserver-xorg-video-intel", "xserver-xorg-video-amdgpu"], ["xserver-xorg-video-nouveau"]],
    "wine": [["wine", "wine64", "wine32"], ["wine", "wine64"], ["wine", "wine32:i386"]],
    "fonts": [["fonts-dejavu-core", "fonts-noto-core"]],
}

APT_LOCK = threading.Lock()
UPDATE_STATE = {"running": False, "ok": False, "log": "",
                "pct": 0, "stage": "", "phase": "idle"}
INSTALL_STATE = {"running": False, "dev": ""}
# candidate locations: the live/installed system, then the source tree
# (.../rootfs-overlay/opt/tactos/tools -> .../rootfs-overlay/usr/local/bin)
_HERE = os.path.dirname(os.path.abspath(__file__))
_OVERLAY = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
INSTALLER_BIN = next((c for c in (
    "/usr/local/bin/tactos-install",
    os.path.join(_OVERLAY, "usr", "local", "bin", "tactos-install"),
) if os.path.exists(c)), "/usr/local/bin/tactos-install")
UI_OPEN = []
_last_update_run = 0.0


def run(cmd, timeout=120, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout, p.stderr
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def pkg_installed(name):
    rc, _, _ = run(["dpkg", "-s", name], timeout=20)
    return rc == 0


def apt_install(pkgs, log_lines=None, timeout=1500):
    """Install packages, trying alternative package name lists."""
    env = dict(os.environ)
    env["DEBIAN_FRONTEND"] = "noninteractive"
    rc, out, err = run(["apt-get", "update"], timeout=300, env=env)
    if log_lines is not None:
        log_lines.append("apt-get update: rc={}".format(rc))
    for group in pkgs:
        if pkg_installed(group[0]):
            return True
        rc, out, err = run(
            ["apt-get", "install", "-y", "-q", "--no-install-recommends"]
            + group + ["-o", "Dpkg::Options::=--force-confnew"],
            timeout=timeout, env=env)
        if log_lines is not None:
            log_lines.append("apt-get install {}: rc={}".format(" ".join(group), rc))
        if rc == 0:
            return True
    return False


def x_env():
    """Окружение для команд, которым нужен экран (X11).

    Сервер запускается службой, у которой нет ни DISPLAY, ни XAUTHORITY, и
    без этого любая X-команда молча падает: именно поэтому список
    разрешений экрана оставался на «загрузка…», хотя xrandr в системе есть.
    """
    env = dict(os.environ)
    env["DISPLAY"] = os.environ.get("DISPLAY") or ":0"
    who = current_user()
    env["XAUTHORITY"] = path_in_home(".Xauthority")
    env["HOME"] = user_home(who)
    env.pop("WAYLAND_DISPLAY", None)
    return env


def launch(cmd, ui=True):
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    who = current_user()
    env["XAUTHORITY"] = path_in_home(".Xauthority")
    env["HOME"] = user_home(who)
    as_touch = ["runuser", "-u", who, "--"] if os.geteuid() == 0 else []
    full = as_touch + cmd
    try:
        subprocess.Popen(full, env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True, ""
    except FileNotFoundError:
        return False, "not found"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def launch_with_packages(ui_key):
    """Try to launch app; if missing, apt-install its packages then retry."""
    def worker():
        ok, _ = try_launch(ui_key)
        if ok:
            return
        with APT_LOCK:
            apt_install(PACKAGES.get(ui_key, []))
        try_launch(ui_key)
    threading.Thread(target=worker, daemon=True).start()


APP_CMDS = {
    "files": [["pcmanfm", "--no-desktop"]],
    "files-system": [["pcmanfm", "--no-desktop"]],
    "browser": [["firefox-esr", "--new-window"],
                ["firefox", "--kiosk"], ["chromium", "--start-fullscreen"]],
    "terminal": [["xterm", "-maximized", "-fa", "Monospace", "-fs", "13",
                  "-bg", "#0b1220", "-fg", "#d7e1ff", "-e", "bash", "-l"]],
    "calc": [["galculator"], ["mate-calc"], ["gnome-calculator"]],
    "keyboard": [["onboard"]],
}


def try_launch(ui_key):
    if ui_key == "exe":
        ok, err = launch(["runuser", "-u", current_user(), "--",
                          "/usr/local/bin/tactos-exe-picker"])
        return ok, err
    for cmd in APP_CMDS.get(ui_key, []):
        if shutil.which(cmd[0]) or os.path.exists("/usr/bin/" + cmd[0]):
            ok, err = launch(cmd)
            if ok:
                return ok, err
        else:
            # try anyway, apt worker will install
            ok, err = launch(cmd)
            if ok:
                return ok, err
    return False, "not found"


# ---------------------------------------------------------------- network

def wifi_list():
    rc, out, _ = run(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL,SECURITY", "dev", "wifi", "list",
                      "--rescan", "yes"], timeout=40)
    nets = []
    seen = set()
    if rc == 0:
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) < 3:
                continue
            active, ssid, signal_ = parts[0], ":".join(parts[1:-2]) if len(parts) > 3 else parts[1], parts[-2]
            secure = "SEC" if (len(parts) > 3 and parts[-1]) else ""
            ssid = ssid.strip()
            if not ssid or ssid in seen:
                continue
            seen.add(ssid)
            try:
                sig = int(parts[-2] or 0)
            except ValueError:
                sig = 0
            nets.append({"ssid": ssid, "signal": sig,
                         "secure": bool(parts[-1].strip()) if len(parts) > 3 else False,
                         "connected": active == "yes"})
    return nets


def wifi_connect(ssid, password):
    if password:
        rc, out, err = run(["nmcli", "dev", "wifi", "connect", ssid,
                            "password", password], timeout=90)
    else:
        rc, out, err = run(["nmcli", "dev", "wifi", "connect", ssid], timeout=90)
    if rc == 0:
        return True, ""
    msg = (err or out or "").strip().splitlines()
    return False, (msg[-1] if msg else "не удалось подключиться")


def net_name():
    """Имя активного подключения.

    Три источника по порядку: NetworkManager, состояние интерфейсов ядра,
    и только потом «нет сети». Раньше проверялся лишь nmcli, и если он не
    отвечал (демон ещё поднимался, или его не было в PATH у службы),
    оболочка писала «сети нет» на машине, где сеть работала.
    """
    # 1) NetworkManager
    for nmcli in ("nmcli", "/usr/bin/nmcli", "/usr/sbin/nmcli"):
        rc, out, _ = run([nmcli, "-t", "-f", "NAME,TYPE,DEVICE",
                          "connection", "show", "--active"], timeout=15)
        if rc == 0:
            for line in out.splitlines():
                if "ethernet" in line or "wifi" in line or "wireless" in line:
                    return line.split(":")[0]
            break

    # 2) ядро: у работающего интерфейса в operstate стоит up
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    return parts[0]     # имя интерфейса с маршрутом по умолчанию
    except OSError:
        pass

    try:
        base = "/sys/class/net"
        for dev in os.listdir(base):
            if dev == "lo" or dev.startswith("docker") or dev.startswith("veth"):
                continue
            try:
                with open(os.path.join(base, dev, "operstate")) as f:
                    if f.read().strip() == "up":
                        return dev
            except OSError:
                continue
    except OSError:
        pass

    return None


# ---------------------------------------------------------------- почта
# Письма лежат обычным JSON в домашнем каталоге пользователя, поэтому
# переживают перезагрузку. Никакой сети для этого не нужно: «входящие»
# наполняются письмами, отправленными самому себе, — приложение честно
# работает, а не обещает работающий почтовый сервис.
def _mail_file():
    env = user_env()
    home = env.get("HOME") or os.path.expanduser("~")
    d = os.path.join(home, ".local", "share", "flow", "mail")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:  # noqa: BLE001
        d = "/tmp"
    return os.path.join(d, "mail.json")


def _mail_load():
    try:
        with open(_mail_file(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return {"inbox": d.get("inbox") or [], "sent": d.get("sent") or []}
    except Exception:  # noqa: BLE001
        return {"inbox": [], "sent": []}


def _mail_save(inbox, sent):
    try:
        with open(_mail_file(), "w", encoding="utf-8") as f:
            json.dump({"inbox": inbox, "sent": sent}, f, ensure_ascii=False, indent=1)
        env = user_env()
        home = env.get("HOME")
        if home and os.geteuid() == 0:
            rc, out, _ = run(["id", "-u", os.path.basename(home)], timeout=5)
            if rc == 0 and out.strip().isdigit():
                run(["chown", "-R", out.strip() + ":" + out.strip(),
                     os.path.dirname(_mail_file())], timeout=10)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def _mail_send(to, subject, body):
    to = str(to or "").strip()
    if not to:
        return {"ok": False, "error": "no recipient"}
    d = _mail_load()
    now = int(time.time())
    msg = {"from": "Я", "to": to, "subject": str(subject or ""),
           "body": str(body or ""), "time": now, "unread": False}
    d["sent"].append(msg)
    # письмо самому себе попадает во входящие — так видно, что клиент живой
    inbox = dict(msg)
    inbox["from"], inbox["to"] = "Я", to
    inbox["unread"] = True
    d["inbox"].append(inbox)
    r = _mail_save(d["inbox"], d["sent"])
    r["ok"] = True
    return r


def wired_state():
    """Состояние проводного подключения — по фактам, а не по догадке.

    Нужно, чтобы в Параметрах было видно, на каком шаге нет сети: адаптера
    нет вовсе, кабель не воткнут, или адрес не выдан. Без этого человек
    видит только «не работает» и не может сказать, что именно.
    """
    dev, carrier, addr, connected = "", None, "", False
    try:
        names = [n for n in os.listdir("/sys/class/net")
                 if n != "lo" and not n.startswith(("wl", "docker", "veth", "virbr"))]
        # предпочитаем реальный проводной адаптер
        names.sort(key=lambda n: (not n.startswith(("e", "en")), n))
        if names:
            dev = names[0]
    except OSError:
        pass
    if dev:
        try:
            with open("/sys/class/net/%s/carrier" % dev) as f:
                carrier = f.read().strip() == "1"
        except OSError:
            carrier = None
        try:
            rc, out, _ = run(["ip", "-4", "-o", "addr", "show", dev], timeout=8)
            m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out or "")
            if m:
                addr = m.group(1)
                connected = True
        except Exception:  # noqa: BLE001
            pass
    return {"device": dev, "carrier": carrier, "addr": addr,
            "connected": connected}


def net_is_wireless():
    """Активное подключение беспроводное?

    Оболочка показывает разные иконки для кабеля и Wi-Fi, и раньше различить
    их было нечем: в /api/status приходило только имя подключения.
    """
    env = user_env()
    for nmcli in ("nmcli", "/usr/bin/nmcli", "/usr/sbin/nmcli"):
        rc, out, _ = run([nmcli, "-t", "-f", "TYPE,DEVICE", "connection",
                          "show", "--active"], timeout=10)
        if rc == 0:
            for line in out.splitlines():
                if "wireless" in line or "wifi" in line:
                    return True
            return False
    return False


def user_env():
    """Environment for talking to the touch user's PipeWire/Pulse session."""
    env = dict(os.environ)
    try:
        uid = pwd.getpwnam(current_user()).pw_uid
        env["XDG_RUNTIME_DIR"] = "/run/user/{}".format(uid)
        env["PULSE_SERVER"] = "unix:/run/user/{}/pulse/native".format(uid)
    except KeyError:
        pass
    return env


def audio_sink_exists():
    """Есть ли вообще звуковое устройство.

    На виртуальной машине без звуковой карты sink'а нет, и любой ползунок
    громкости — обман: двигать нечего. Лучше сказать это прямо.
    """
    env = user_env()
    rc, out, _ = run(["wpctl", "status"], timeout=10, env=env)
    if rc == 0 and "Sink" in out:
        # wpctl печатает «Audio/Sink» даже когда устройств нет — смотрим на
        # строки с идентификатором, у них в начале номер узла
        for line in out.splitlines():
            if "Audio/Sink" in line and re.match(r"^\s*\d+", line):
                return True
    rc, out, _ = run(["pactl", "list", "short", "sinks"], timeout=10, env=env)
    return rc == 0 and bool(out.strip())


def volume_get():
    env = user_env()
    rc, out, _ = run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=10, env=env)
    if rc == 0:
        m = re.search(r"([\d.]+)", out)
        if m:
            return int(float(m.group(1)) * 100)
    rc, out, _ = run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"], timeout=10, env=env)
    if rc == 0:
        m = re.search(r"(\d+)%", out)
        if m:
            return int(m.group(1))
    return None


def volume_set(v):
    env = user_env()
    v = min(max(v, 0), 100)
    run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "{:.2f}".format(v / 100.0)],
        timeout=10, env=env)
    run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", "{}%".format(v)],
        timeout=10, env=env)


def brightness_get():
    try:
        with open("/sys/class/backlight/intel_backlight/brightness") as f:
            cur = int(f.read())
        with open("/sys/class/backlight/intel_backlight/max_brightness") as f:
            mx = int(f.read())
        return int(cur * 100 / mx)
    except Exception:  # noqa: BLE001
        return 80


def brightness_set(v):
    try:
        with open("/sys/class/backlight/intel_backlight/max_brightness") as f:
            mx = int(f.read())
        with open("/sys/class/backlight/intel_backlight/brightness", "w") as f:
            f.write(str(int(mx * v / 100)))
        return True
    except Exception:  # noqa: BLE001
        return False


def battery():
    try:
        for name in os.listdir("/sys/class/power_supply"):
            if name.startswith("BAT"):
                base = "/sys/class/power_supply/" + name
                with open(base + "/capacity") as f:
                    cap = int(f.read())
                charging = False
                try:
                    with open(base + "/status") as f:
                        charging = "harg" in f.read()
                except OSError:
                    pass
                return cap, charging
    except Exception:  # noqa: BLE001
        pass
    return None, False


# ---------------------------------------------------------------- files

def human(n):
    for unit in ["Б", "КБ", "МБ", "ГБ"]:
        if n < 1024:
            return "{:.0f} {}".format(n, unit) if unit == "Б" else "{:.1f} {}".format(n, unit)
        n /= 1024.0
    return "{:.1f} ТБ".format(n)


def list_dir(path):
    try:
        entries = []
        for name in sorted(os.listdir(path), key=lambda s: s.lower()):
            if name.startswith(".") and name not in (".tactos",):
                continue
            p = os.path.join(path, name)
            try:
                if os.path.isdir(p):
                    entries.append({"name": name, "path": p, "dir": True, "size": ""})
                else:
                    entries.append({"name": name, "path": p, "dir": False,
                                    "size": human(os.path.getsize(p))})
            except OSError:
                continue
        return entries
    except PermissionError:
        return None


EXE_SKIP = {"/proc", "/sys", "/dev", "/run", "/snap"}


def find_exe(limit=40):
    roots = [user_home(), "/media", "/mnt"]
    found = []
    paths_seen = set()
    seen = set()
    for root in roots:
        if not os.path.isdir(root) or root in seen:
            continue
        seen.add(root)
        for dirpath, dirnames, filenames in os.walk(root):
            if any(dirpath.startswith(s) for s in EXE_SKIP):
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".")
                           and d not in ("node_modules", "Windows", "Program Files",
                                         "Program Files (x86)", "wine-test")][:12]
            for fn in filenames:
                if fn.lower().endswith((".exe", ".msi")):
                    p = os.path.join(dirpath, fn)
                    if p in paths_seen:
                        continue
                    paths_seen.add(p)
                    try:
                        found.append({"name": fn, "path": p,
                                      "size": human(os.path.getsize(p))})
                    except OSError:
                        pass
                    if len(found) >= limit:
                        return found
    return found


def wine_launch(path):
    env = dict(os.environ)
    env["DISPLAY"] = ":0"
    who = current_user()
    env["HOME"] = user_home(who)
    env["XAUTHORITY"] = path_in_home(".Xauthority")
    if not env.get("WINEPREFIX"):
        env["WINEPREFIX"] = path_in_home(".wine")
    try:
        subprocess.Popen(["runuser", "-u", who, "--", "wine", path],
                         env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


# ---------------------------------------------------------------- updates

# GitHub releases feed — the same repo the ISO is built from.
GH_REPO = os.environ.get("TACTOS_GH_REPO", "DeRoMi1903/Flow")
GH_API = "https://api.github.com/repos/%s" % GH_REPO
VERSION_FILE = "/etc/tactos-version"
SHELL_DIR = "/opt/tactos"
SHELL_MARKER = os.path.join(SHELL_DIR, ".shell-version")


def _read_version():
    try:
        with open(VERSION_FILE) as f:
            return f.read().strip() or "1.0.0"
    except OSError:
        return "1.0.0"


def _running_version():
    """Installed shell revision, prefers the shell marker over the OS version."""
    try:
        with open(SHELL_MARKER) as f:
            return f.read().strip()
    except OSError:
        return _read_version()


def _gh_get(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Flow-updater/1.0",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _rev(tag):
    """Номер сборки из тега: build-28 -> 28. Нечисловые теги -> 0."""
    m = re.search(r"(\d+)", str(tag or ""))
    return int(m.group(1)) if m else 0


def _is_newer(latest, current):
    """Сравнение по номеру сборки.

    Раньше сравнивались строки: «build-9» != «build-20» -> обновление
    предлагалось всегда, и после установки тоже. Теперь важна только цифра.
    """
    a, b = _rev(latest), _rev(current)
    if a and b:
        return a > b
    # если номеров нет (например, торчит имя файла) — обновление считаем нужным
    return str(latest or "") != str(current or "")


def check_updates():
    """Ask GitHub for the newest release and compare with what is installed.

    Returns a dict the Settings pane renders directly:
      {ok, current, latest, available, notes, url, assets:[{name,size,url}]}
    """
    cur = _running_version()
    try:
        rel = _gh_get(GH_API + "/releases/latest")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"ok": True, "current": cur, "latest": cur,
                    "available": False, "notes": "Релизов пока нет", "assets": []}
        return {"ok": False, "current": cur, "error": "GitHub: HTTP %s" % exc.code}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "current": cur, "error": "Нет связи с GitHub: %s" % exc}

    latest = rel.get("tag_name") or ""
    assets = [{"name": a["name"],
               "size": a["size"],
               "url": a["browser_download_url"]} for a in rel.get("assets", [])]
    return {
        "ok": True,
        "current": cur,
        "latest": latest,
        "available": bool(latest) and _is_newer(latest, cur),
        "notes": (rel.get("body") or "")[:1500],
        "url": rel.get("html_url", ""),
        "assets": assets,
    }


# ------------------------------------------------------------------ users
def _safe_rel(path):
    """Путь внутри WEB_DIR или None.

    Никаких «..», никаких абсолютных путей: запрос приходит из браузера,
    и он не должен уметь выйти за пределы каталога интерфейса.
    """
    rel = path.lstrip("/")
    if not rel or ".." in rel.split("/"):
        return None
    full = os.path.normpath(os.path.join(WEB_DIR, rel))
    if not full.startswith(os.path.normpath(WEB_DIR) + os.sep):
        return None
    return rel


def _read(pth, default=""):
    try:
        with open(pth, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return default


def system_stats():
    """Живые показатели машины для виджета «Монитор».

    Всё читается из /proc и /sys — без psutil, без внешних пакетов:
    на минимальном образе Flow их может не быть.
    """
    out = {"ok": True}

    # загрузка CPU: две выборки /proc/stat с паузой
    def cpu_snapshot():
        f = _read("/proc/stat", "").splitlines()
        if not f:
            return None
        v = [int(x) for x in f[0].split()[1:]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return sum(v), idle

    a = cpu_snapshot()
    time.sleep(0.12)
    b = cpu_snapshot()
    if a and b and b[0] > a[0]:
        total = b[0] - a[0]
        idle = b[1] - a[1]
        out["cpu"] = round(100.0 * (total - idle) / total, 1)
        out["cores"] = os.cpu_count() or 1
    else:
        out["cpu"] = 0
        out["cores"] = os.cpu_count() or 1

    # память
    mem = {}
    for line in _read("/proc/meminfo", "").splitlines():
        k, _, v = line.partition(":")
        mem[k] = int(v.strip().split()[0]) if v.strip() else 0
    total = mem.get("MemTotal", 0) // 1024
    avail = mem.get("MemAvailable", mem.get("MemFree", 0)) // 1024
    out["ram_total"] = total
    out["ram_used"] = max(0, total - avail)
    out["ram_pct"] = round(100.0 * (total - avail) / total, 1) if total else 0

    # диск корня
    try:
        st = os.statvfs("/")
        dt = st.f_blocks * st.f_frsize // (1024 ** 2)
        dfree = st.f_bavail * st.f_frsize // (1024 ** 2)
        out["disk_total"] = dt
        out["disk_free"] = dfree
        out["disk_pct"] = round(100.0 * (dt - dfree) / dt, 1) if dt else 0
    except Exception:  # noqa: BLE001
        out["disk_total"] = out["disk_free"] = out["disk_pct"] = 0

    # температура
    for pth in ("/sys/class/thermal/thermal_zone0/temp",
                "/sys/class/hwmon/hwmon0/temp1_input"):
        raw = _read(pth)
        if raw.isdigit():
            out["temp"] = round(int(raw) / 1000.0, 1)
            break

    # uptime и хост
    up = _read("/proc/uptime").split()
    out["uptime"] = int(float(up[0])) if up else 0
    out["host"] = socket.gethostname()
    try:
        with open("/proc/loadavg") as f:
            out["load"] = " ".join(f.read().split()[:3])
    except Exception:  # noqa: BLE001
        out["load"] = ""

    # самые прожорливые процессы
    procs = []
    try:
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                statm = _read("/proc/%s/statm" % d).split()
                if len(statm) < 2:
                    continue
                rss = int(statm[1]) * (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096) // (1024 ** 2)
                comm = _read("/proc/%s/comm" % d)
                if comm:
                    procs.append((rss, comm.strip(), int(d)))
            except Exception:  # noqa: BLE001
                continue
        procs.sort(reverse=True)
        out["procs"] = [{"ram": r, "name": n, "pid": i} for r, n, i in procs[:8]]
        out["proc_count"] = len(procs)
    except Exception:  # noqa: BLE001
        out["procs"] = []
        out["proc_count"] = 0

    return out


WEATHER_CACHE = {"at": 0, "data": None}


def get_weather():
    """Погода через open-meteo: без ключа и без регистрации.

    Если сети нет — честно отвечаем offline, интерфейс покажет заглушку,
    а не выдуманную температуру.
    """
    if time.time() - WEATHER_CACHE["at"] < 900 and WEATHER_CACHE["data"]:
        return WEATHER_CACHE["data"]
    try:
        req = urllib.request.Request(
            "https://api.open-meteo.com/v1/forecast"
            "?latitude=55.6&longitude=37.8&current=temperature_2m,relative_humidity_2m,"
            "apparent_temperature,is_day,precipitation,weather_code,wind_speed_10m"
            "&daily=weather_code,temperature_2m_max,temperature_2m_min"
            "&timezone=Europe/Moscow&forecast_days=4",
            headers={"User-Agent": "Flow/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode())
        out = {"ok": True, "data": data, "city": "Москва"}
        WEATHER_CACHE.update({"at": time.time(), "data": out})
        return out
    except Exception as e:  # noqa: BLE001
        old = WEATHER_CACHE.get("data")
        if old:
            return dict(old, stale=True)
        return {"ok": False, "error": str(e), "offline": True}


def list_users():
    """Human accounts that can log in (uid >= 1000, real shell).

    The lock screen shows one card per account; with a single passwordless
    account the lock is skipped entirely.
    """
    out = []
    try:
        with open("/etc/passwd") as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if len(p) < 7:
                    continue
                name, _pw, uid, gid, gecos, home, shell = p[:7]
                try:
                    uid = int(uid)
                except ValueError:
                    continue
                if uid < 1000 or uid >= 65000:
                    continue
                if shell.endswith(("nologin", "false", "sync")):
                    continue
                out.append({"user": name,
                            "fullname": (gecos or "").split(",")[0] or name,
                            "home": home,
                            "has_password": _has_password(name)})
    except OSError:
        pass
    me = current_user()
    out.sort(key=lambda u: u["user"] != me)        # the logged-in account first
    return out


SESSION_USER_FILE = "/run/tactos/session-user"


def _account_exists(name):
    """Есть ли такая учётная запись — по /etc/passwd, а не по каталогу в /home.

    Пустой /home/<имя> ничего не доказывает: каталог мог остаться от прошлой
    установки, а записи в passwd уже нет.
    """
    try:
        with open("/etc/passwd") as f:
            for line in f:
                if line.split(":", 1)[0] == name:
                    return True
    except OSError:
        pass
    return False


def mark_session_user(name):
    """Отметить, кто вошёл.

    Файл читают: tactos-greeter (по нему уступает место сеансу), сеанс
    (TACTOS_USER) и этот же бэкенд через current_user(). Права 0644 —
    читать должен любой, писать — только root.
    """
    try:
        os.makedirs(os.path.dirname(SESSION_USER_FILE), mode=0o755, exist_ok=True)
        with open(SESSION_USER_FILE, "w") as f:
            f.write(name + "\n")
        os.chmod(SESSION_USER_FILE, 0o644)
        return True
    except OSError:
        return False


def create_account(name, password=""):
    """Создать человеческую учётную запись: дом, группы, оболочка, пароль.

    Пустой пароль означает вход без пароля — на сенсорной панели это удобнее
    и не мешает: экран входа всё равно спрашивает, кого впустить.
    """
    home = "/home/" + name
    try:
        # Никакого предварительного groupadd: useradd сам заводит одноимённую
        # группу. Если создать её заранее, useradd падает с «group exists» —
        # проверено на живом прогоне, именно так экран входа ломался.
        p = subprocess.run(["useradd", "-m", "-s", "/bin/bash", "-c", "Flow user",
                            name], capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return False, (p.stderr or "useradd завершился с ошибкой").strip()
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)

    # обязательные группы; отсутствующую создаём, иначе usermod откажет
    for grp in ("sudo", "audio", "video", "plugdev", "netdev", "input", "render"):
        try:
            if subprocess.run(["getent", "group", grp], timeout=10,
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode != 0:
                subprocess.run(["groupadd", "-f", grp], timeout=10,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["usermod", "-aG", grp, name], timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            pass

    if password:
        try:
            subprocess.run(["chpasswd"], input="%s:%s\n" % (name, password),
                           text=True, timeout=20, check=True)
        except Exception as exc:  # noqa: BLE001
            return False, "пароль не установлен: %s" % exc
    else:
        # passwd -d снимает пароль полностью: вход без вопросов
        subprocess.run(["passwd", "-d", name], timeout=20,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Установщику нужен sudo на один скрипт. Правило пишется здесь, а не в
    # образе: имя учётки заранее неизвестно, а sudoers с несуществующим
    # пользователем ломает sudo целиком.
    _grant_installer_sudo(name)

    # стартовые каталоги, чтобы Проводник не открывался в пустоту
    for sub in ("Desktop", "Documents", "Downloads", "Pictures", ".tactos"):
        d = os.path.join(home, sub)
        try:
            os.makedirs(d, mode=0o755, exist_ok=True)
            _chown_tree(d, name)
        except OSError:
            pass
    _chown_tree(home, name)
    return True, ""


def _grant_installer_sudo(name):
    """Разрешить этой учётке ровно одну команду — установщик Flow.

    Шаблон лежит в /usr/share/tactos/sudoers-install.tmpl. Если его нет
    (старый образ), правило создаётся здесь же: без него установщик не
    сможет размечать диск, но сама система работает.
    """
    tpl = "/usr/share/tactos/sudoers-install.tmpl"
    dst = "/etc/sudoers.d/tactos-install-" + name
    body = None
    try:
        with open(tpl) as f:
            body = f.read().replace("@USER@", name)
    except OSError:
        body = (
            "# Flow installer permission for %s\n" % name
            + "%s ALL=(root) NOPASSWD: /usr/local/bin/tactos-install\n" % name
            + "%s ALL=(root) NOPASSWD: /usr/bin/python3 /usr/local/bin/tactos-install *\n" % name
            + "Defaults!/usr/local/bin/tactos-install !requiretty\n"
            + "Defaults!/usr/bin/python3 !requiretty\n"
        )
    try:
        with open(dst, "w") as f:
            f.write(body)
        os.chmod(dst, 0o440)
        try:
            os.chown(dst, 0, 0)
        except OSError:
            pass
        # Некорректный файл в sudoers.d ломает sudo для всех — проверяем.
        if subprocess.run(["visudo", "-c"], capture_output=True).returncode != 0:
            os.remove(dst)
            return False
        return True
    except OSError:
        return False


def _chown_tree(path, name):
    """Отдать каталог пользователю (владелец + группа)."""
    try:
        import pwd as _pwd
        pw = _pwd.getpwnam(name)
        for root, dirs, files in os.walk(path):
            os.chown(root, pw.pw_uid, pw.pw_gid)
            for d in dirs:
                try:
                    os.chown(os.path.join(root, d), pw.pw_uid, pw.pw_gid)
                except OSError:
                    pass
            for f in files:
                try:
                    os.chown(os.path.join(root, f), pw.pw_uid, pw.pw_gid)
                except OSError:
                    pass
    except (KeyError, OSError):
        pass


def _has_password(name):
    """True when the account has a usable password (not empty, not locked)."""
    try:
        with open("/etc/shadow") as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if p and p[0] == name:
                    h = p[1] if len(p) > 1 else ""
                    return bool(h) and not h.startswith(("!", "*"))
    except OSError:
        pass
    return False


def _crypt_hash(password):
    """sha512-crypt hash, посчитанный openssl.

    В Python 3.13 модуль crypt удалён, поэтому считаем тем же способом, что и
    pam_unix: openssl passwd -6. Пароль передаём через stdin, чтобы он не
    появлялся в списке процессов.
    """
    import secrets
    salt = secrets.token_hex(8)[:16]
    try:
        p = subprocess.run(["openssl", "passwd", "-6", "-salt", salt, "-stdin"],
                           input=password + "\n", text=True,
                           capture_output=True, timeout=20)
        h = (p.stdout or "").strip()
        if p.returncode == 0 and h.startswith("$6$"):
            return h
    except Exception:  # noqa: BLE001
        pass
    # запасной путь: пусть chpasswd посчитает сам (снова через PAM)
    return password


def _log_auth(user, ok):
    """Keep a short trail of unlock attempts next to the other logs."""
    try:
        with open("/tmp/tactos-auth.log", "a") as f:
            f.write("%s %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                     "OK  " if ok else "FAIL", user))
    except OSError:
        pass


def verify_password(user, password):
    """Check a password through PAM, the same way login would.

    Runs as root (the backend service), so pam_unix reads /etc/shadow directly
    and does not need unix_chkpwd or a tty.
    """
    if not user or password is None:
        return False
    user = str(user)
    if not re.match(r"^[a-zA-Z0-9._-]+$", user):
        return False
    pw = str(password)
    # pamtester is not installed; use python3-pam when available, else a tiny
    # helper that ships with the image.
    helper = "/usr/local/bin/tactos-pwcheck"
    if os.path.exists(helper):
        try:
            p = subprocess.run([helper, user, pw], capture_output=True,
                               text=True, timeout=15)
            return p.returncode == 0
        except Exception:  # noqa: BLE001
            return False
    return False


def _download(url, dest, log, progress=None):
    """Stream a release asset to disk, reporting progress.

    `progress(pct)` is called with 0..100 so the upgrader screen can draw a
    real progress bar instead of a spinner that lies.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "Flow-updater/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = -1
        while True:
            block = r.read(256 * 1024)
            if not block:
                break
            f.write(block)
            done += len(block)
            if total:
                pct = done * 100 // total
                if pct != last:
                    last = pct
                    log("Скачивание %s: %d%%" % (os.path.basename(dest), pct))
                    if progress:
                        progress(pct)
    return dest


def apply_shell_update(asset, log, stage=None):
    """A new shell ships as a zip/tar of /opt/tactos/shell/web.

    Layout expected inside the archive:
        shell/web/index.html   (same tree as the repo)
    We unpack into a staging dir, sanity-check it, then swap atomically and
    keep the previous copy for rollback.
    """
    def report(pct, text):
        if stage:
            stage(pct, text)

    work = tempfile.mkdtemp(prefix="tactos-upd-")
    archive = os.path.join(work, asset["name"])
    log("Загрузка " + asset["name"] + "…")
    report(5, "Скачивание обновления")
    _download(asset["url"], archive, log,
              progress=lambda p: report(5 + p * 45 // 100, "Скачивание обновления"))

    report(52, "Распаковка архива")
    log("Распаковка…")
    if asset["name"].endswith(".zip"):
        subprocess.run(["unzip", "-q", archive, "-d", work], check=True)
    else:
        subprocess.run(["tar", "-xf", archive, "-C", work], check=True)

    # find index.html anywhere in the archive
    found = []
    for root, _dirs, files in os.walk(work):
        if "index.html" in files:
            found.append(root)
    if not found:
        raise RuntimeError("в архиве нет index.html")
    web_src = found[0]

    target = os.path.join(SHELL_DIR, "shell", "web")
    backup = target + ".old"
    if os.path.exists(backup):
        shutil.rmtree(backup, ignore_errors=True)
    os.rename(target, backup)
    try:
        shutil.copytree(web_src, target)
        # В маркер пишем версию релиза, а не имя архива: именно с ней потом
        # сравнивается новая версия. Раньше здесь оказывалось
        # «Flow-shell.zip», и обновления «висели» навсегда.
        new_version = (asset.get("version") or "").strip()
        if not new_version:
            try:
                with open(os.path.join(work, "VERSION")) as vf:
                    new_version = vf.read().strip()
            except OSError:
                new_version = ""
        if not new_version:
            new_version = asset["name"]
        with open(SHELL_MARKER, "w") as f:
            f.write(new_version)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        os.rename(backup, target)
        raise
    report(70, "Установка файлов интерфейса")
    log("Новый интерфейс установлен — перезапуск оболочки…")
    return True


def update_worker():
    """Update flow driven by the Settings pane.

    Two independent channels:
      1) Debian packages via apt (security fixes)
      2) Flow shell from GitHub releases
    """
    global _last_update_run
    log_lines = []
    UPDATE_STATE.update(running=True, ok=False, log="", phase="check",
                        pct=0, stage="Проверка обновлений")
    try:
        def log(msg):
            log_lines.append(msg)
            UPDATE_STATE["log"] = "\n".join(log_lines[-40:])

        def stage(pct, text):
            UPDATE_STATE["pct"] = int(pct)
            UPDATE_STATE["stage"] = text

        # ---- 1. GitHub check
        log("Проверка обновлений на GitHub (%s)…" % GH_REPO)
        chk = check_updates()
        UPDATE_STATE["check"] = chk
        stage(3, "Проверка обновлений")
        if not chk.get("ok"):
            log("GitHub недоступен: " + str(chk.get("error")))
        elif chk.get("available"):
            log("Доступна новая версия: %s (установлена %s)"
                % (chk["latest"], chk["current"]))
            # pick a shell asset: prefer a zip carrying shell/web
            cand = [a for a in chk.get("assets", [])
                    if a["name"].endswith((".zip", ".tar.gz"))]
            if cand:
                cand.sort(key=lambda a: a["size"])
                try:
                    apply_shell_update(cand[0], log, stage=stage)
                    UPDATE_STATE["shell_updated"] = True
                except Exception as exc:  # noqa: BLE001
                    log("Не удалось обновить интерфейс: %s" % exc)
        else:
            log("Установлена последняя версия ({})." .format(chk["current"]))

        # ---- 2. Debian packages
        with APT_LOCK:
            env = dict(os.environ)
            env["DEBIAN_FRONTEND"] = "noninteractive"
            stage(74, "Обновление списка пакетов")
            log("\n$ apt-get update")
            rc, out, err = run(["apt-get", "update"], timeout=600, env=env)
            log((out + err).strip()[-1500:])
            stage(80, "Установка системных обновлений")
            log("\n$ apt-get -y upgrade")
            # apt печатает проценты в stdout; вытаскиваем их, чтобы полоса шла
            proc = subprocess.Popen(["apt-get", "-y", "upgrade",
                                     "-o", "Dpkg::Options::=--force-confnew"],
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT,
                                    text=True, bufsize=1, env=env)
            tail = []
            for line in proc.stdout:
                tail.append(line)
                m = re.search(r"(\d+)%", line)
                if m:                      # 80..97 % на время apt
                    p = int(m.group(1))
                    stage(80 + p * 17 // 100, "Установка системных обновлений")
            proc.wait()
            rc = proc.returncode
            out = "".join(tail)
            log(out.strip()[-4000:])
            UPDATE_STATE["ok"] = rc == 0

        stage(100, "Готово")
        UPDATE_STATE.update(running=False, phase="done", pct=100,
                            log="\n".join(log_lines))
        _last_update_run = time.time()
    except Exception as exc:  # noqa: BLE001
        log_lines.append("Ошибка: " + str(exc))
        UPDATE_STATE.update(running=False, ok=False, phase="done",
                            log="\n".join(log_lines))


# ---------------------------------------------------------------- http

class Api(BaseHTTPRequestHandler):
    server_version = "Flow/" + VERSION

    def log_message(self, *args):  # silence
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _display_info(self):
        rc, out, _ = run(["xrandr"], timeout=10, env=x_env())
        modes, current = [], ""
        if rc == 0:
            for line in out.splitlines():
                m = re.match(r"^\s*(\d+x\d+)\s+([\d.]+)(\*)?", line)
                if m:
                    if m.group(3):
                        current = m.group(1)
                    if m.group(1) not in [x[0] for x in modes]:
                        modes.append((m.group(1), float(m.group(2))))
            if not current and modes:
                first = out.splitlines()[0] if out else ""
                cur = re.search(r"(\d+x\d+)", first)
                if cur:
                    current = cur.group(1)
        return {"ok": rc == 0, "current": current,
                "modes": [{"size": m[0], "hz": m[1]} for m in modes]}

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return {}

    # -------- GET
    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        p = u.path
        q = parse_qs(u.query)
        if p in ("/", "/index.html"):
            return self._file(os.path.join(WEB_DIR, "index.html"), "text/html; charset=utf-8")
        if p == "/install":
            return self._file(os.path.join(WEB_DIR, "install.html"), "text/html; charset=utf-8")
        if p in ("/login", "/login.html"):
            return self._file(os.path.join(WEB_DIR, "login.html"), "text/html; charset=utf-8")
        if p in ("/lock", "/lock.html"):
            return self._file(os.path.join(WEB_DIR, "lock.html"), "text/html; charset=utf-8")
        if p in ("/update", "/update.html"):
            return self._file(os.path.join(WEB_DIR, "update.html"), "text/html; charset=utf-8")
        if p in ("/mail", "/mail.html"):
            return self._file(os.path.join(WEB_DIR, "mail.html"), "text/html; charset=utf-8")
        if p in ("/browser", "/browser.html"):
            return self._file(os.path.join(WEB_DIR, "browser.html"), "text/html; charset=utf-8")
        # Игры и приложения лежат в подкаталогах — отдаём любой файл из web/,
        # но только существующий и только внутри каталога оболочки.
        if p.startswith(("/games/", "/apps/")):
            rel = _safe_rel(p)
            if rel:
                full = os.path.join(WEB_DIR, rel)
                if os.path.isfile(full):
                    return self._file(full)
        if p.startswith("/static/"):
            rel = p[len("/static/"):].replace("..", "")
            return self._file(os.path.join(WEB_DIR, rel))
        if p.startswith("/assets/"):
            rel = p[len("/assets/"):].replace("..", "")
            return self._file(os.path.join(WEB_DIR, "assets", rel))
        if p == "/api/status":
            vol = volume_get()
            bat, chg = battery()
            return self._json({
                "net": net_name() is not None,
                "net_name": net_name(),
                "volume": vol if vol is not None else 60,
                # Без звукового устройства ползунок громкости — обман:
                # его можно двигать, а звук не изменится ни на децибел.
                "has_audio": audio_sink_exists(),
                "net_wireless": net_is_wireless(),
                "brightness": brightness_get(),
                "battery": bat, "charging": chg,
                "version": VERSION})
        if p == "/api/info":
            mem = "—"
            try:
                with open("/proc/meminfo") as f:
                    lines = f.read().splitlines()
                total = int(lines[0].split()[1]) // 1024
                avail = int(lines[2].split()[1]) // 1024
                mem = "{} / {} МБ свободно".format(avail, total)
            except Exception:  # noqa: BLE001
                pass
            up = "—"
            try:
                with open("/proc/uptime") as f:
                    mins = int(float(f.read().split()[0]) // 60)
                up = "{} ч {} мин".format(mins // 60, mins % 60)
            except Exception:  # noqa: BLE001
                pass
            kern = os.uname().release
            # The shell must not guess where the user's home is: the name is
            # chosen in the greeter, so the backend is the one authority.
            me = current_user()
            # installed — единственный признак, по которому оболочка решает,
            # показывать ли «Установить Flow» на рабочем столе. Файл ставит
            # установщик; на ISO его нет ни в live, ни до установки.
            # Модель процессора и место на диске: без них экран «О системе»
            # отвечал только на половину обычных вопросов.
            cpu = "—"
            try:
                with open("/proc/cpuinfo") as f:
                    for line in f:
                        if line.startswith("model name"):
                            cpu = line.split(":", 1)[1].strip()
                            break
            except OSError:
                pass
            disk = "—"
            try:
                st = os.statvfs("/")
                total = st.f_blocks * st.f_frsize // (1024 ** 3)
                free = st.f_bavail * st.f_frsize // (1024 ** 3)
                disk = "{} ГБ, свободно {}".format(total, free)
            except OSError:
                pass
            return self._json({"os_name": "Flow {}".format(VERSION),
                               "kernel": kern, "mem": mem, "uptime": up,
                               "cpu": cpu, "disk": disk,
                               "user": me, "home": user_home(me),
                               "installed": os.path.exists("/etc/tactos-installed")})
        if p == "/api/wired":
            return self._json(wired_state())
        if p == "/api/display":
            return self._json(self._display_info())
        if p == "/api/display/set" and q.get("size"):
            size = q.get("size")[0]
            if not re.match(r"^\d{3,5}x\d{3,5}$", size):
                return self._json({"ok": False, "error": "неверный размер"})
            rc, out, err = run(["xrandr", "-s", size], timeout=20, env=x_env())
            # Запоминаем выбор: после перезагрузки X поднимается в том же
            # размере, иначе настройка терялась бы каждый раз.
            if rc == 0:
                try:
                    with open("/etc/tactos-display", "w") as f:
                        f.write(size + "\n")
                except OSError:
                    pass
            return self._json({"ok": rc == 0, "size": size, "error": err if rc else ""})
        if p == "/api/wifi":
            return self._json({"networks": wifi_list()})
        if p == "/api/exe":
            return self._json({"entries": find_exe()})
        if p == "/api/shell":
            # Терминал внутри оболочки. Раньше «Терминал» запускал внешний
            # xterm: чужое окно без оформления Flow, со своими шрифтами и
            # собственной рамкой поверх панели задач. Здесь команда просто
            # выполняется и возвращает вывод — окно рисует сама оболочка.
            cmd = (q.get("cmd") or [""])[0]
            if not cmd.strip():
                return self._json({"ok": True, "out": "", "code": 0})
            # Опасные команды, которые гарантированно ломают сеанс, не прячем,
            # но предупреждаем: человек в терминале имеет право на всё,
            # что имеет право делать со своей системой.
            try:
                proc = subprocess.run(
                    ["/bin/bash", "-lc", cmd],
                    capture_output=True, text=True, timeout=60,
                    cwd=user_home(), env=user_env())
                out = (proc.stdout or "") + (proc.stderr or "")
                return self._json({"ok": True, "out": out[:20000], "code": proc.returncode,
                                   "cwd": user_home()})
            except subprocess.TimeoutExpired:
                return self._json({"ok": False, "out": "команда не завершилась за 60 с", "code": 124})
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "out": str(exc), "code": 1})
        if p == "/api/mkdir" and q.get("path"):
            # Создать папку. Раньше в контекстном меню рабочего стола такой
            # пункт был бы мёртвой кнопкой: эндпоинта не существовало.
            target = os.path.normpath(q.get("path")[0])
            home = user_home()
            # за пределы домашнего каталога не выходим: у оболочки нет прав
            # и не должно быть повода писать в системные папки
            if not (target == home or target.startswith(home + os.sep)):
                return self._json({"ok": False, "error": "вне домашнего каталога"})
            try:
                os.makedirs(target, mode=0o755, exist_ok=True)
                try:
                    st = os.stat(home)
                    os.chown(target, st.st_uid, st.st_gid)
                except OSError:
                    pass
                return self._json({"ok": True, "path": target})
            except OSError as exc:
                return self._json({"ok": False, "error": str(exc)})
        if p == "/api/files":
            path = q.get("path", [user_home()])[0]
            path = os.path.normpath(path)
            if not path.startswith("/"):
                path = "/"
            entries = list_dir(path)
            if entries is None:
                return self._json({"error": "Нет доступа"})
            parent = os.path.dirname(path) or "/"
            return self._json({"entries": entries, "parent": parent})
        if p == "/api/search":
            # Поиск по имени файла во всём домашнем каталоге. Раньше найти
            # файл можно было только открывая папки вручную одну за другой —
            # на машине с сотнями файлов это бесполезно.
            want = (q.get("q", [""])[0] or "").strip().lower()
            if len(want) < 2:
                return self._json({"results": [], "error": "минимум 2 символа"})
            home = user_home()
            base = os.path.dirname(home.rstrip("/"))
            found = []
            limit = 120
            for root, dirs, files in os.walk(home):
                # служебные каталоги не интересуют, иначе поиск тонет в кэше
                dirs[:] = [d for d in dirs if d not in
                           (".cache", ".local", "node_modules", ".git", "__pycache__")]
                for name in files + dirs:
                    if want in name.lower():
                        full = os.path.join(root, name)
                        rel = os.path.relpath(full, base)
                        try:
                            isdir = os.path.isdir(full)
                            size = 0 if isdir else os.path.getsize(full)
                            mt = os.path.getmtime(full)
                        except OSError:
                            continue
                        found.append({"name": name, "path": full, "rel": rel,
                                      "dir": isdir, "size": size, "mtime": int(mt)})
                        if len(found) >= limit:
                            break
                if len(found) >= limit:
                    break
            found.sort(key=lambda x: (-x["mtime"]))
            return self._json({"results": found[:limit], "truncated": len(found) >= limit})
        if p == "/api/read":
            path = os.path.normpath(q.get("path", [""])[0])
            try:
                with open(path, "rb") as f:
                    data = f.read(256 * 1024)
                return self._json({"ok": True,
                                   "content": data.decode("utf-8", "replace")})
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "error": str(exc)})
        if p == "/api/clientlog":
            with open("/tmp/tactos-client.log", "a") as f:
                f.write(json.dumps(body, ensure_ascii=False) + "\n")
            return self._json({"ok": True})
        if p == "/api/notes":
            try:
                with open(notes_file()) as f:
                    return self._json({"content": f.read()})
            except OSError:
                return self._json({"content": ""})
        if p == "/api/update/status":
            return self._json(UPDATE_STATE)
        if p == "/api/ui/pending":
            out = list(UI_OPEN)
            UI_OPEN.clear()
            return self._json({"windows": out})
        if p == "/api/update/check":
            return self._json(check_updates())
        if p == "/api/shot":
            # отдаём только png/jpg из Pictures и Downloads: путь приходит
            # из браузера, поэтому проверяем каталог, а не доверяем ему
            q = parse_qs(urlparse(self.path).query)
            want = unquote((q.get("path") or [""])[0])
            if not want or not os.path.isfile(want):
                return self._json({"ok": False, "error": "no file"}, 404)
            real = os.path.realpath(want)
            allowed = [os.path.realpath(os.path.join(os.path.expanduser("~touch"), d))
                       for d in ("Pictures", "Downloads", "Documents")]
            if not any(real.startswith(a + os.sep) for a in allowed):
                return self._json({"ok": False, "error": "forbidden"}, 403)
            if not real.lower().endswith((".png", ".jpg", ".jpeg")):
                return self._json({"ok": False, "error": "not image"}, 400)
            return self._file(real)

        if p == "/api/system":
            return self._json(system_stats())

        if p == "/api/weather":
            return self._json(get_weather())

        if p == "/api/version":
            return self._json({"version": _read_version(),
                               "shell": _running_version(),
                               "repo": GH_REPO})
        if p == "/api/install/disks":
            try:
                out = subprocess.run(["/usr/bin/python3", INSTALLER_BIN, "--list"],
                                     capture_output=True, text=True, timeout=30)
                return self._json({"disks": json.loads(out.stdout or "[]")})
            except Exception as exc:  # noqa: BLE001
                return self._json({"disks": [], "error": str(exc)})
        if p == "/api/install/status":
            try:
                with open("/tmp/tactos-install.log") as f:
                    return self._json(json.load(f))
            except Exception:  # noqa: BLE001
                return self._json({"step": 0, "pct": 0, "text": "", "done": False,
                                   "ok": False, "error": ""})
        if p == "/api/mail/list":
            return self._json(_mail_load())
        if p == "/api/users":
            return self._json({"users": list_users()})

        if p == "/api/installed":
            return self._json({"installed": os.path.exists("/etc/tactos-installed")})
        if p == "/pick":
            return self._json({"ok": False, "error": "use kdialog variant"})
        self._send(404, "not found", "text/plain")

    # -------- POST
    def do_POST(self):  # noqa: N802
        # Оболочка шлёт все команды через api() — это POST с json-телом.
        # GET-обработчик такие запросы не видит, поэтому повторяем для них
        # ровно те же маршруты, что и в do_GET.
        self._route_post()

    def _route_post(self):
        p = urlparse(self.path).path
        body = self._body()

        if p in ("/mail", "/mail.html"):
            return self._file(os.path.join(WEB_DIR, "mail.html"), "text/html; charset=utf-8")
        if p == "/api/mail/save":
            return self._json(_mail_save(body.get("inbox") or [], body.get("sent") or []))
        if p == "/api/mail/send":
            return self._json(_mail_send(body.get("to"), body.get("subject"), body.get("body")))

        if p == "/api/wired":
            return self._json(wired_state())
        if p == "/api/display":
            # Чтение списка режимов. Оболочка зовёт api(), а он шлёт POST —
            # без этого маршрута ответ был «unknown», и список разрешений
            # навсегда оставался на пункте «загрузка…».
            return self._json(self._display_info())
        if p == "/api/display/set" and body.get("size"):
            size = str(body.get("size"))
            if not re.match(r"^\d{3,5}x\d{3,5}$", size):
                return self._json({"ok": False, "error": "неверный размер"})
            rc, out, err = run(["xrandr", "-s", size], timeout=20, env=x_env())
            if rc == 0:
                try:
                    with open("/etc/tactos-display", "w") as f:
                        f.write(size + "\n")
                except OSError:
                    pass
            return self._json({"ok": rc == 0, "size": size, "error": err if rc else ""})
        if p == "/api/wired/retry":
            # Явный повтор: погасить и поднять проводное соединение заново.
            # Нужен, когда кабель вставили уже после загрузки.
            dev = wired_state().get("device") or ""
            out = []
            for cmd in (["nmcli", "device", "connect", dev] if dev else ["true"],):
                rc, o, e = run(cmd, timeout=25)
                out.append((o or "") + (e or ""))
            return self._json({"ok": True, "out": " ".join(out)[:400]})
        if p == "/api/display/set":
            env2 = {**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")}
            size = str(body.get("size") or "")
            if not re.match(r"^\d{3,5}x\d{3,5}$", size):
                return self._json({"ok": False, "error": "неверный размер"})
            rc, out, err = run(["xrandr", "-s", size], timeout=20, env=x_env())
            if rc == 0:
                try:
                    with open("/etc/tactos-display", "w") as f:
                        f.write(size + "\n")
                except OSError:
                    pass
            return self._json({"ok": rc == 0, "size": size, "error": err if rc else ""})

        if p == "/api/shell":
            # терминал оболочки ходит через api() — это POST
            cmd = str(body.get("cmd") or "")
            if not cmd.strip():
                return self._json({"ok": True, "out": "", "code": 0})
            try:
                proc = subprocess.run(["/bin/bash", "-lc", cmd],
                                      capture_output=True, text=True, timeout=60,
                                      cwd=user_home(), env=user_env())
                out = (proc.stdout or "") + (proc.stderr or "")
                return self._json({"ok": True, "out": out[:20000], "code": proc.returncode})
            except subprocess.TimeoutExpired:
                return self._json({"ok": False, "out": "команда не завершилась за 60 с", "code": 124})
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "out": str(exc), "code": 1})

        if p == "/api/mkdir":
            target = os.path.normpath(str(body.get("path") or ""))
            home = user_home()
            if not (target == home or target.startswith(home + os.sep)):
                return self._json({"ok": False, "error": "вне домашнего каталога"})
            try:
                os.makedirs(target, mode=0o755, exist_ok=True)
                try:
                    st = os.stat(home)
                    os.chown(target, st.st_uid, st.st_gid)
                except OSError:
                    pass
                return self._json({"ok": True, "path": target})
            except OSError as exc:
                return self._json({"ok": False, "error": str(exc)})

        if p == "/api/launch":
            key = body.get("key", "")
            if key == "exe":
                ok, err = try_launch("exe")
                if not ok:
                    launch_with_packages("exe")
                return self._json({"ok": True, "error": err})
            launch_with_packages(key)
            return self._json({"ok": True})

        if p == "/api/open":
            path = body.get("path")
            wine = body.get("wine")
            cmd = body.get("cmd")
            if wine and path:
                os.chmod(os.path.dirname(path), 0o755)
                ok, err = wine_launch(path)
                return self._json({"ok": ok, "error": err})
            if cmd:
                ok, err = launch([cmd])
                return self._json({"ok": ok, "error": err})
            if path:
                ok, err = launch(["xdg-open", path])
                return self._json({"ok": ok, "error": err})
            return self._json({"ok": False, "error": "no target"})

        if p == "/api/power":
            act = body.get("action")
            if act == "shutdown":
                subprocess.Popen(["systemctl", "poweroff", "--no-block"])
            elif act == "reboot":
                subprocess.Popen(["systemctl", "reboot", "--no-block"])
            elif act == "logout":
                subprocess.Popen(["bash", "/usr/local/bin/tactos-logout"])
            return self._json({"ok": True})

        if p == "/api/volume":
            volume_set(int(body.get("value", 60)))
            return self._json({"ok": True})

        if p == "/api/brightness":
            ok = brightness_set(int(body.get("value", 80)))
            return self._json({"ok": ok})

        if p == "/api/screenshot":
            import glob
            import time as _t
            shot = os.path.join(user_home(), "Pictures",
                                "shot-%s.png" % _t.strftime("%Y%m%d-%H%M%S"))
            try:
                d = os.path.dirname(shot)
                os.makedirs(d, mode=0o755, exist_ok=True)
                # каталог создаёт сервер (root) — отдаём его пользователю,
                # иначе Проводник и ножницы не смогут туда писать
                try:
                    import pwd as _pwd
                    pw = _pwd.getpwnam(current_user())
                    os.chown(d, pw.pw_uid, pw.pw_gid)
                except Exception:  # noqa: BLE001
                    pass
                disp = os.environ.get("DISPLAY", ":0")
                env2 = {**os.environ, "DISPLAY": disp}
                # ImageMagick может отсутствовать в минимальной сборке —
                # тогда снимок делает scrot, а если нет и его, честно
                # сообщаем об этом вместо тихого «не получилось».
                if shutil.which("import"):
                    subprocess.run(["import", "-window", "root", shot],
                                   timeout=12, env=env2)
                elif shutil.which("scrot"):
                    subprocess.run(["scrot", "-o", shot], timeout=12, env=env2)
                else:
                    return self._json({"ok": False, "path": shot,
                                       "error": "нет программы для снимка экрана "
                                                "(нужен imagemagick или scrot)"})
                if os.path.exists(shot):
                    try:
                        who = current_user()
                        subprocess.run(["chown", "%s:%s" % (who, who), shot], timeout=5)
                    except Exception: pass
            except Exception as e:  # noqa: BLE001
                return self._json({"ok": False, "error": str(e), "path": shot})
            ok = os.path.exists(shot) and os.path.getsize(shot) > 0
            return self._json({"ok": ok, "path": shot,
                               "error": None if ok else "import не смог захватить экран"})

        if p in ("/api/wifi/on", "/api/wifi/off"):
            want = p.endswith("/on")
            try:
                subprocess.run(["rfkill", "unblock" if want else "block", "wifi"], timeout=8)
                subprocess.run(["nmcli", "radio", "wifi", "on" if want else "off"], timeout=8)
            except Exception:  # noqa: BLE001
                pass
            return self._json({"ok": True, "wifi": want})

        if p == "/api/wifi/connect":
            ok, err = wifi_connect(body.get("ssid", ""), body.get("password", ""))
            return self._json({"ok": ok, "error": err})

        if p == "/api/ui/open":
            UI_OPEN.append(str(body.get("window", "")))
            return self._json({"ok": True})

        if p == "/api/install/start":
            dev = body.get("disk", "")
            if not dev.startswith("/dev/"):
                return self._json({"ok": False, "error": "Некорректный диск"})
            if INSTALL_STATE["running"]:
                return self._json({"ok": False, "error": "Установка уже идёт"})
            try:
                with open("/tmp/tactos-install.log", "w") as f:
                    json.dump({"step": 1, "pct": 1, "text": "Запуск…", "done": False,
                               "ok": False, "error": ""}, f)
            except OSError:
                pass
            INSTALL_STATE.update(running=True, dev=dev)

            def _install():
                # NOTE: never `import subprocess` inside this function — it would
                # shadow the module-level import and every earlier reference
                # (like this spawn) would raise NameError.
                # absolute interpreter + absolute script: immune to secure_path
                # and to `env` resolving a different python3
                cmd = ["/usr/bin/python3", INSTALLER_BIN, "--disk", dev,
                       "--user", str(body.get("user") or current_user()),
                       "--hostname", str(body.get("hostname") or "tactos"),
                       "--lang", str(body.get("lang") or "ru"),
                       "--keymap", str(body.get("keymap") or "us")]
                pw = body.get("password") or ""
                if pw:
                    cmd += ["--password", str(pw)]
                # escalate: the wizard page runs as the unprivileged user
                full = cmd if os.geteuid() == 0 else (["sudo", "-n"] + cmd)
                sp = "/tmp/tactos-spawn.log"
                with open(sp, "a") as dbg:
                    dbg.write("--- %s\n" % time.strftime("%H:%M:%S"))
                    dbg.write("uid=%s euid=%s\n" % (os.getuid(), os.geteuid()))
                    dbg.write("cmd=%r\n" % (full,))
                logf = open("/tmp/tactos-install.out", "a")
                try:
                    proc = subprocess.Popen(full, stdout=logf, stderr=subprocess.STDOUT,
                                            start_new_session=True)
                except Exception as exc:  # noqa: BLE001
                    with open(sp, "a") as dbg:
                        dbg.write("SPAWN FAILED: %r\n" % (exc,))
                    st = {"step": 1, "pct": 1, "done": True, "ok": False,
                          "error": "Не удалось запустить установщик: %s" % exc}
                    with open("/tmp/tactos-install.log", "w") as f:
                        json.dump(st, f, ensure_ascii=False)
                    INSTALL_STATE["running"] = False
                    return
                with open(sp, "a") as dbg:
                    dbg.write("pid=%s\n" % proc.pid)
                # watchdog: if the child dies, publish that instead of a frozen 1 %
                proc.wait()
                rc = proc.returncode
                if rc != 0:
                    try:
                        with open("/tmp/tactos-install.log") as f:
                            st = json.load(f)
                    except Exception:  # noqa: BLE001
                        st = {}
                    if not st.get("done"):
                        tail = ""
                        try:
                            with open("/tmp/tactos-install.out") as f:
                                tail = "".join(f.readlines()[-12:])[-1200:]
                        except OSError:
                            pass
                        st.update(pct=st.get("pct", 0), done=True, ok=False,
                                  error=(st.get("error") or
                                         "Установщик завершился с кодом %s" % rc) +
                                        ("\n" + tail if tail else ""))
                        with open("/tmp/tactos-install.log", "w") as f:
                            json.dump(st, f, ensure_ascii=False)
                INSTALL_STATE["running"] = False

            threading.Thread(target=_install, daemon=True).start()
            return self._json({"ok": True})

        if p == "/api/mail/list":
            return self._json(_mail_load())
        if p == "/api/mail/save":
            return self._json(_mail_save(body.get("inbox") or [], body.get("sent") or []))
        if p == "/api/mail/send":
            return self._json(_mail_send(body.get("to"), body.get("subject"), body.get("body")))

        if p == "/api/update/start":
            if time.time() - _last_update_run < 30 or UPDATE_STATE["running"]:
                return self._json({"ok": True, "running": UPDATE_STATE["running"]})
            threading.Thread(target=update_worker, daemon=True).start()
            return self._json({"ok": True})

        if p == "/api/login":
            # Вход в greeter. Отличие от /api/unlock: здесь проверка пароля —
            # это завершение экрана входа. Файл /run/tactos/session-user
            # сообщает tactos-greeter, что можно уступать место сеансу.
            user = str(body.get("user") or "")
            pw = body.get("password") or ""
            if not re.match(r"^[a-zA-Z0-9._-]+$", user):
                return self._json({"ok": False, "error": "Неверное имя"})
            if not _account_exists(user):
                return self._json({"ok": False, "error": "Нет такой учётной записи"})
            if _has_password(user):
                ok = verify_password(user, pw)
            else:
                ok = True           # пустой пароль — вход разрешён
            _log_auth(user, ok)
            if not ok:
                return self._json({"ok": False, "error": "Неверный пароль"})
            mark_session_user(user)
            return self._json({"ok": True, "user": user})

        if p == "/api/create-user":
            name = str(body.get("user") or "").strip().lower()
            pw = body.get("password") or ""
            if not re.match(r"^[a-z][a-z0-9_-]{1,31}$", name):
                return self._json({"ok": False,
                                   "error": "Имя: латиница, цифры, - и _, от 2 до 32 символов"})
            if _account_exists(name):
                return self._json({"ok": False, "error": "Такая учётная запись уже есть"})
            if pw and len(str(pw)) < 4:
                return self._json({"ok": False, "error": "Пароль короче 4 символов"})
            ok, err = create_account(name, str(pw))
            if not ok:
                return self._json({"ok": False, "error": err})
            mark_session_user(name)
            return self._json({"ok": True, "user": name})

        if p == "/api/unlock":
            user = str(body.get("user") or current_user())
            pw = body.get("password") or ""
            ok = verify_password(user, pw)
            _log_auth(user, ok)
            return self._json({"ok": ok,
                               "error": "" if ok else "Неверный пароль"})

        if p == "/api/lock":
            # оболочка просит показать экран блокировки
            UI_OPEN.append("__lock__")
            return self._json({"ok": True})

        if p == "/api/password":
            pw = body.get("password", "")
            if len(pw) < 4:
                return self._json({"ok": False, "error": "Пароль слишком короткий"})
            try:
                # chpasswd проходит через PAM (pam_chauthtok), а это лишняя
                # точка отказа: если у root не настроен pam_unix для смены
                # пароля, chpasswd падает с «Authentication token manipulation
                # error». -e и хеш, посчитанный crypt(3) напрямую, обходят PAM
                # и работают всегда, когда сервер запущен от root.
                hashed = _crypt_hash(pw)
                p1 = subprocess.run(
                    ["chpasswd", "-e"],
                    input="touch:{}\nroot:{}\n".format(hashed, hashed),
                    text=True, capture_output=True, timeout=20)
                os.makedirs("/etc/sudoers.d", exist_ok=True)
                ok = p1.returncode == 0
                return self._json({"ok": ok, "error": "" if ok else p1.stderr})
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "error": str(exc)})

        if p == "/api/notes":
            try:
                nfile = notes_file()
                os.makedirs(os.path.dirname(nfile), exist_ok=True)
                with open(nfile, "w") as f:
                    f.write(body.get("content", ""))
                who = current_user()
                subprocess.run(["chown", "-R", "%s:%s" % (who, who),
                                os.path.dirname(nfile)])
                return self._json({"ok": True})
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "error": str(exc)})

        if p == "/api/upload":
            # Сохраняем картинку из data-URL (так присылает Экран-ножницы).
            # Имя чистим, каталог ограничиваем домашним — путь не доверяем.
            name = os.path.basename(str(body.get("name", "image.png")))
            data = str(body.get("data", ""))
            if not name or not data.startswith("data:image/"):
                return self._json({"ok": False, "error": "bad payload"})
            if "," not in data:
                return self._json({"ok": False, "error": "bad data-url"})
            head, b64 = data.split(",", 1)
            import base64
            try:
                raw = base64.b64decode(b64 + "=" * (-len(b64) % 4))
            except Exception:  # noqa: BLE001
                return self._json({"ok": False, "error": "bad base64"})
            if len(raw) > 40 * 1024 * 1024:
                return self._json({"ok": False, "error": "too large"})
            home = user_home()
            sub = str(body.get("dir") or "Pictures")
            dest_dir = os.path.realpath(os.path.join(home, sub))
            if not dest_dir.startswith(os.path.realpath(home)):
                dest_dir = os.path.join(home, "Pictures")
            os.makedirs(dest_dir, mode=0o755, exist_ok=True)
            dest = os.path.join(dest_dir, name)
            try:
                with open(dest, "wb") as f:
                    f.write(raw)
                try:
                    who = current_user()
                    subprocess.run(["chown", "%s:%s" % (who, who), dest], timeout=5)
                except Exception: pass
            except Exception as e:  # noqa: BLE001
                return self._json({"ok": False, "error": str(e)})
            return self._json({"ok": True, "path": dest})

        self._json({"ok": False, "error": "unknown"}, 404)

    # -------- static helper
    def _file(self, path, ctype=None):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return self._send(404, "not found", "text/plain")
        if ctype is None:
            ext = os.path.splitext(path)[1]
            ctype = {"html": "text/html; charset=utf-8",
                     "css": "text/css; charset=utf-8",
                     "js": "application/javascript; charset=utf-8",
                     "png": "image/png", "svg": "image/svg+xml",
                     "jpg": "image/jpeg", "ico": "image/x-icon"}.get(ext[1:], "application/octet-stream")
        self._send(200, data, ctype)


def main():
    os.makedirs(path_in_home(".tactos"), exist_ok=True)
    os.makedirs(download_dir(), exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 8765), Api)
    srv.serve_forever()


if __name__ == "__main__":
    main()
