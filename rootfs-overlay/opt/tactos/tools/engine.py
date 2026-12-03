#!/usr/bin/env python3
"""TactOS window engine (GTK3 + WebKit2GTK 4.1).

Shows the built-in TactOS shell fullscreen and provides:
  * a JS bridge (window.pywebview.api) to Python helpers,
  * an HTTP proxy on 127.0.0.1:8766 -> root service on 127.0.0.1:8765,
  * a file-picker endpoint (/pick) powered by kdialog,
  * automatic Wine prefix bootstrap on first boot.

Runs as the desktop user (whoever logged in) inside the X session on :0.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# keep WebKit stable on VMs / old GPUs
os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")

BACKEND = "http://127.0.0.1:8765"
PORT = 8766
# Дом берётся из окружения сеанса: имя учётки выбирается при входе,
# поэтому пути «по умолчанию» здесь были бы неправдой.
HOME = os.path.expanduser("~") or "/tmp"
RECV_DIR = os.path.join(HOME, "Downloads")
WINEPREFIX = os.path.join(HOME, ".wine")

APP_TITLE = "TactOS"


# ----------------------------------------------------------------- helpers

def run_as_user(cmd, timeout=600):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def kdialog_open(patterns, title):
    args = ["kdialog", "--title", title, "--getopenfilename", HOME]
    if patterns:
        args.append(patterns)
    path = run_as_user(args, timeout=900)
    if not path and shutil.which("zenity"):
        path = run_as_user(["zenity", "--file-selection", "--title=" + title,
                            "--filename=" + HOME + "/"], timeout=900)
    return path


def kdialog_folder(title):
    path = run_as_user(["kdialog", "--title", title, "--getexistingdirectory", HOME])
    if not path and shutil.which("zenity"):
        path = run_as_user(["zenity", "--file-selection", "--directory",
                            "--title=" + title], timeout=900)
    return path


# ----------------------------------------------------------------- JS api

class JsApi:
    def pick_exe(self):
        path = kdialog_open("*.exe *.msi | Установщики Windows (*.exe, *.msi)", "Выберите установщик")
        return {"path": path} if path else {"error": "cancelled"}

    def pick_file(self):
        path = kdialog_open("", "Выберите файл")
        return {"path": path} if path else {"error": "cancelled"}

    def pick_folder(self):
        path = kdialog_folder("Выберите папку")
        return {"path": path} if path else {"error": "cancelled"}

    def save_file(self, name, content_b64):
        try:
            import base64
            os.makedirs(RECV_DIR, exist_ok=True)
            path = os.path.join(RECV_DIR, os.path.basename(name))
            with open(path, "wb") as f:
                f.write(base64.b64decode(content_b64))
            return {"path": path}
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    def open_path(self, path):
        try:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    def notify(self, title, message):
        if shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", "TactOS", title, message])
        return {"ok": True}


def handle_bridge_message(msg):
    mid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}
    api = JsApi()
    fn = getattr(api, method, None)
    if fn is None:
        result = {"ok": False, "__error": "unknown method " + method}
    else:
        try:
            result = fn(**params) if isinstance(params, dict) else fn(*params)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "__error": str(exc)}
    return mid, json.dumps(result, ensure_ascii=True)


# ----------------------------------------------------------------- upload

def save_multipart_stream(rfile, length, content_type):
    """Streaming multipart/form-data parser: writes files without buffering whole body."""
    m = re.search(r"boundary=([^;]+)", content_type)
    if not m:
        return {"ok": False, "error": "no boundary"}
    boundary = m.group(1).strip().strip('"').encode()
    delim = b"--" + boundary
    hold = len(delim) + 4

    buf = b""
    state = "preamble"   # preamble -> headers -> data
    target = None
    target_path = None
    saved = []
    remaining = length

    def flush_upto(idx):
        nonlocal buf
        head, buf2 = buf[:idx], buf[idx:]
        buf = buf2
        return head

    while remaining > 0:
        chunk = rfile.read(min(1 << 18, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        buf += chunk
        while True:
            if state in ("preamble", "boundary"):
                i = buf.find(delim)
                if i < 0:
                    if len(buf) > hold:
                        buf = buf[-hold:]
                    break
                buf = buf[i + len(delim):]
                state = "headers"
                continue
            if state == "headers":
                j = buf.find(b"\r\n\r\n")
                if j < 0:
                    if len(buf) > 65536:
                        buf = b""
                        state = "skip"
                    break
                head = buf[:j]
                buf = buf[j + 4:]
                fm = re.search(rb'filename="([^"]*)"', head)
                if not fm:
                    state = "skipdata"
                    continue
                name = os.path.basename(fm.group(1).decode("utf-8", "replace"))
                if not name:
                    state = "skipdata"
                    continue
                os.makedirs(RECV_DIR, exist_ok=True)
                target_path = os.path.join(RECV_DIR, name)
                try:
                    target = open(target_path, "wb")
                except OSError:
                    target = None
                    state = "skipdata"
                    continue
                state = "data"
                continue
            if state in ("data", "skipdata"):
                i = buf.find(delim)
                if i < 0:
                    if len(buf) > hold:
                        out = buf[:-hold]
                        buf = buf[-hold:]
                        if state == "data" and target:
                            target.write(out)
                    break
                out = buf[:i]
                if state == "data" and target:
                    # strip trailing CRLF before boundary
                    if out.endswith(b"\r\n"):
                        out = out[:-2]
                    target.write(out)
                    target.close()
                    target = None
                    os.chmod(target_path, 0o755)
                    saved.append(target_path)
                buf = buf[i + len(delim):]
                state = "headers_after"
                continue
            if state == "headers_after":
                # after boundary: either "--" (end) or CRLF then next headers
                if buf.startswith(b"--"):
                    state = "done"
                    buf = b""
                    break
                if len(buf) < 2:
                    break
                buf = buf[2:]
                state = "headers"
                continue
            if state == "skip":
                k = buf.find(delim)
                if k < 0:
                    if len(buf) > hold:
                        buf = buf[-hold:]
                    break
                buf = buf[k + len(delim):]
                state = "headers_after"
                continue
            if state == "done":
                buf = b""
                remaining = 0
                break
        if state == "done":
            break

    if target:
        try:
            target.close()
        except OSError:
            pass
    if not saved:
        return {"ok": False, "error": "nothing saved"}
    return {"ok": True, "path": saved[0]}


# ----------------------------------------------------------------- http/ws

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TactOS-engine/1.0"

    def log_message(self, *args):
        pass

    # ---- picker (used by install.html)
    def _pick(self):
        path = kdialog_open("*.exe *.msi | Установщики Windows (*.exe, *.msi)",
                            "Выберите установщик (.exe / .msi)")
        data = json.dumps({"path": path} if path else {"error": "cancelled"},
                          ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _serve_bytes(self, data, ctype="application/json; charset=utf-8"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self._ws()
            return
        if self.path.split("?")[0] == "/pick":
            self._pick()
            return
        self._proxy("GET")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?")[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if path == "/api/upload" and "multipart/form-data" in self.headers.get("Content-Type", ""):
            if length > 8 * 1024 * 1024 * 1024:
                self._serve_bytes(b'{"ok": false, "error": "too large"}')
                return
            res = save_multipart_stream(self.rfile, length,
                                        self.headers.get("Content-Type", ""))
            data = json.dumps(res, ensure_ascii=False).encode()
            # Владелец принятых файлов — тот, кто сейчас в сеансе, иначе
            # файлы достанутся root и оболочка не сможет их открыть.
            if os.geteuid() == 0:
                who = os.environ.get("TACTOS_USER") or ""
                if not who:
                    try:
                        with open("/run/tactos/session-user") as _f:
                            who = _f.read().strip()
                    except OSError:
                        who = ""
                if who:
                    subprocess.run(["chown", "-R", "%s:%s" % (who, who), RECV_DIR],
                                   timeout=30)
            self._serve_bytes(data)
            return
        body = self.rfile.read(length) if length else b""
        if path == "/pick":
            self._pick()
            return
        if path == "/api/upload" and "multipart/form-data" in self.headers.get("Content-Type", ""):
            # body already partially read: re-parse from the raw stream is impossible,
            # so multipart uploads are handled in do_POST before reading the body.
            res = {"ok": False, "error": "internal"}
            self._serve_bytes(json.dumps(res).encode())
            return
        self._forward("POST", body)

    # ---- proxy
    def _proxy(self, method):
        self._forward(method, b"")

    def _forward(self, method, body):
        req = urllib.request.Request(BACKEND + self.path,
                                     data=body if body else None, method=method)
        for h in ("Content-Type", "Accept"):
            if h in self.headers:
                req.add_header(h, self.headers[h])
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type",
                                 resp.headers.get("Content-Type", "application/octet-stream"))
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as exc:
            data = exc.read()
            self.send_response(exc.code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception:  # noqa: BLE001
            data = b"backend unavailable"
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    # ---- websocket bridge (optional; harmless)
    def _ws(self):
        import mini_ws
        conn = mini_ws.handshake(self.rfile, self.wfile)
        if conn is None:
            return
        try:
            while True:
                opcode, payload = conn.recv()
                if opcode == 8:
                    break
                if opcode not in (1, 2):
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8", "replace") or "{}")
                except json.JSONDecodeError:
                    continue
                mid, payload_out = handle_bridge_message(msg)
                conn.send(json.dumps({"id": mid, "result": json.loads(payload_out)},
                                     ensure_ascii=False))
        finally:
            conn.close()


def serve():
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.serve_forever()


def wait_backend(timeout=90):
    for _ in range(timeout * 2):
        try:
            urllib.request.urlopen(BACKEND + "/api/status", timeout=2)
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    return False


# ----------------------------------------------------------------- wine

def ensure_wine():
    wine = shutil.which("wine") or shutil.which("wine64")
    if not wine:
        return
    if os.path.exists(os.path.join(WINEPREFIX, "system.reg")):
        return
    env = dict(os.environ)
    env["WINEPREFIX"] = WINEPREFIX
    env["WINEDLLOVERRIDES"] = "mscoree,mshtml="
    env["DISPLAY"] = env.get("DISPLAY", ":0")
    try:
        subprocess.run([wine, "wineboot", "-u"], env=env, timeout=420,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------- gtk app

BRIDGE_JS = r"""
(function(){
  if (window.pywebview) { return; }
  var pending = {}; var seq = 0;
  window.__tactResolve = function(id, payload){
    var p = pending[id]; if (!p) { return; }
    delete pending[id];
    try {
      var r = JSON.parse(payload);
      if (r && r.__error) { p.reject(new Error(r.__error)); } else { p.resolve(r); }
    } catch(e) { p.reject(e); }
  };
  function call(method, params){
    return new Promise(function(resolve, reject){
      var id = ++seq; pending[id] = {resolve: resolve, reject: reject};
      try {
        window.webkit.messageHandlers.tactapi.postMessage(
          JSON.stringify({id: id, method: method, params: params || {}}));
      } catch(e) { delete pending[id]; reject(e); }
    });
  }
  var api = new Proxy({}, { get: function(t, name){
    return function(params){ return call(name, params); };
  }});
  window.pywebview = { api: api, platform: 'gtk' };
  setTimeout(function(){ window.dispatchEvent(new Event('pywebviewready')); }, 0);
})();
"""


def main():
    if not os.environ.get("DISPLAY"):
        sys.exit("TactOS engine needs an X display (DISPLAY is empty)")

    threading.Thread(target=serve, daemon=True).start()
    # Wine нужен только для установщиков .exe. Раньше он стартовал
    # одновременно с оболочкой и занимал диск и CPU именно в те секунды,
    # когда человек ждал рабочий стол. Теперь — с задержкой и в фоне.
    threading.Timer(20.0, ensure_wine).start()
    wait_backend(25)

    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gtk, WebKit2, GLib, Gdk  # noqa: E402

    # Проверяем, что дисплей действительно доступен. Без этого Gtk падал
    # с «cannot open display», а человек видел чёрный экран и ничего больше.
    try:
        disp = Gdk.Display.get_default()
        if disp is None:
            sys.exit("Flow: дисплей недоступен (нет прав на X). "
                     "Проверьте XAUTHORITY и xhost.")
    except Exception as exc:  # noqa: BLE001
        sys.exit("Flow: ошибка доступа к дисплею: %s" % exc)

    win = Gtk.Window(title=APP_TITLE)
    win.set_wmclass("tactos-shell", "TactOS")
    win.set_decorated(False)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)

    ucm = WebKit2.UserContentManager()
    script = WebKit2.UserScript.new(
        BRIDGE_JS,
        WebKit2.UserContentInjectedFrames.TOP_FRAME,
        WebKit2.UserScriptInjectionTime.START,
        None, None)
    ucm.add_script(script)

    view = WebKit2.WebView.new_with_user_content_manager(ucm)
    # The installer owns the screen: pure black behind it, no desktop showing
    # through. Detected from the kernel cmdline by tactos-session.
    installer_mode = os.environ.get("TACTOS_INSTALLER") == "1"
    greeter_mode = os.environ.get("TACTOS_GREETER") == "1"
    if installer_mode or greeter_mode:
        view.set_background_color(Gdk.RGBA(red=0.0, green=0.0, blue=0.0, alpha=1))
    else:
        view.set_background_color(Gdk.RGBA(red=0.027, green=0.043, blue=0.078, alpha=1))

    settings = view.get_settings()
    for prop, val in (
        ("enable-javascript", True),
        ("enable-smooth-scrolling", True),
        ("enable-write-console-messages-to-stdout", False),
        ("enable-developer-extras", False),
        ("allow-modal-dialogs", True),
        ("enable-accelerated-2d-canvas", True),
        ("enable-webgl", True),
        ("javascript-can-open-windows-automatically", False),
        ("enable-hyperlink-auditing", False),
        ("media-playback-requires-user-gesture", False),
    ):
        try:
            settings.set_property(prop, val)
        except Exception:  # noqa: BLE001
            pass

    def on_script_message(manager, js_value):
        try:
            msg = json.loads(js_value.to_string())
        except Exception:  # noqa: BLE001
            return
        threading.Thread(target=_reply_thread, args=(view, msg), daemon=True).start()

    def _reply_thread(view, msg):
        mid, payload_json = handle_bridge_message(msg)
        # payload_json is JSON text; wrap once more so JS gets a string literal
        script_txt = "window.__tactResolve(%s, %s);" % (
            json.dumps(mid), json.dumps(payload_json))
        GLib.idle_add(lambda: view.run_javascript(script_txt, None, None, None) and False)

    ucm.connect("script-message-received::tactapi", on_script_message)
    ucm.register_script_message_handler("tactapi")

    view.connect("context-menu", lambda *_a: True)
    view.connect("web-process-terminated",
                 lambda v, reason: GLib.timeout_add(800, lambda: (v.reload(), False)[1]))

    def selftest(view, event, uri=None):
        try:
            if event != WebKit2.LoadEvent.FINISHED:
                return
            js = ("JSON.stringify({bridge: typeof window.pywebview, "
                  "api: typeof (window.pywebview && window.pywebview.api), "
                  "pick: typeof (window.pywebview && window.pywebview.api && window.pywebview.api.pick_file), "
                  "title: document.title})")
            def done(v, res):
                try:
                    print("SELFTEST:", v.run_javascript_finish(res).get_js_value().to_string(), flush=True)
                except Exception as exc:  # noqa: BLE001
                    print("SELFTEST-ERR:", exc, flush=True)
            view.run_javascript(js, None, done)
            if os.environ.get("TACTOS_SELFTEST") == "call":
                def done2(v, res):
                    try:
                        print("SELFTEST-CALL:", v.run_javascript_finish(res).get_js_value().to_string(), flush=True)
                    except Exception as exc:  # noqa: BLE001
                        print("SELFTEST-CALL-ERR:", exc, flush=True)
                view.run_javascript("window.pywebview.api.notify('t', 'm').then(r => JSON.stringify(r))", None, done2)
        except Exception as exc:  # noqa: BLE001
            print("SELFTEST EXC:", exc, flush=True)

    # Сигнал для экрана запуска (tactos-splash): файл появляется только
    # тогда, когда страница ДЕЙСТВИТЕЛЬНО отрисована. Раньше окно показывали
    # сразу, а между этим и первым кадром висел чёрный экран.
    def mark_ready():
        try:
            with open("/tmp/tactos-ui-ready", "w") as f:
                f.write(str(int(time.time())))
        except OSError:
            pass
        # на всякий случай гасим экран запуска
        try:
            subprocess.Popen(["pkill", "-f", "tactos-splash"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            pass
        return False

    def on_load_changed(view_, event):
        try:
            if event == WebKit2.LoadEvent.FINISHED:
                # дать WebKit дорисовать первый кадр
                GLib.timeout_add(600, mark_ready)
        except Exception:  # noqa: BLE001
            pass
        selftest(view_, event)

    view.connect("load-changed", on_load_changed)

    def on_delete(*_a):
        # The greeter window is a step in the boot, not the desktop: once the
        # login landed, the window closes itself and the session takes over.
        if greeter_mode:
            return False
        return True  # never close the desktop window (works for the installer too)

    win.connect("delete-event", on_delete)
    win.add(view)
    try:
        screen = Gdk.Screen.get_default()
        win.set_default_size(screen.get_width(), screen.get_height())
    except Exception:  # noqa: BLE001
        win.set_default_size(1280, 800)
    win.show_all()
    win.fullscreen()

    if greeter_mode:
        # The backend writes /run/tactos/session-user once the password checks
        # out. Watching the file keeps the greeter out of the login decision:
        # it only reports "done", the backend does the verifying.
        def watch_login():
            if os.path.exists("/run/tactos/session-user"):
                Gtk.main_quit()
                return False
            return True
        GLib.timeout_add(400, watch_login)

    start = os.environ.get("TACTOS_URL", "/install" if installer_mode else "/")

    def debug_console(console, level, message, line, col):
        if os.environ.get("TACTOS_DEBUG"):
            print("CONSOLE[%d] %s (line %s)" % (level, message, line), flush=True)

    try:
        view.connect("console-write", debug_console)
    except Exception:  # noqa: BLE001
        pass

    def load():
        view.load_uri("http://127.0.0.1:{}{}".format(PORT, start))
        return False
    GLib.timeout_add(300, load)

    Gtk.main()


if __name__ == "__main__":
    main()
