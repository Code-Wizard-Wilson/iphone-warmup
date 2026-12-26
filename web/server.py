#!/usr/bin/env python3
"""Local phone desk. Talks to the iPhone over USB. Does not open Instagram."""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.dirname(ROOT)
WARMUP = os.path.join(HOME, "warmup")
SOURCE = os.path.join(HOME, "warmup.swift")


def find_pmd():
    given = os.environ.get("PMD")
    if given:
        return given
    usual = "/Library/Frameworks/Python.framework/Versions/3.12/bin/pymobiledevice3"
    places = [
        usual,
        shutil.which("pymobiledevice3"),
        os.path.join(os.path.dirname(sys.executable), "pymobiledevice3"),
        os.path.expanduser("~/.local/bin/pymobiledevice3"),
        "/opt/homebrew/bin/pymobiledevice3",
        "/usr/local/bin/pymobiledevice3",
    ]
    for place in places:
        if place and os.access(place, os.X_OK):
            return place
    return usual


PMD = find_pmd()
LOG = "/tmp/warmup-ui.log"
STATE = "/tmp/warmup-panel.json"
SHOT = "/tmp/phone-screen.png"
FRAMES = "/tmp/warmup-frames"
DIAG = "/tmp/warmup-diagnostics.json"
PORT = 8765

# Never roll a personalization nonce and never toggle Developer Mode.
# Both can reboot the phone. Mounting an image is allowed only from
# the explicit "Подключить управление" action, and only if it is absent.

MODELS = {
    "iPhone13,2": "iPhone 12",
    "iPhone13,3": "iPhone 12 Pro",
    "iPhone14,2": "iPhone 13 Pro",
    "iPhone14,5": "iPhone 13",
    "iPhone14,7": "iPhone 14",
}
phone_lock = threading.Lock()
proc = None
stopped = None
start_lock = threading.Lock()
state_lock = threading.Lock()


def load_state():
    if not os.path.exists(STATE):
        return {"control": False, "service": None, "ip": "", "runs": [], "screenAt": ""}
    try:
        with open(STATE, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        data = {}
    if not os.path.exists(SHOT):
        data["screenAt"] = ""
    data.setdefault("control", False)
    data.setdefault("service", None)
    data.setdefault("ip", "")
    data.setdefault("runs", [])
    data.setdefault("screenAt", "")
    return data


def save_state(data):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.replace(tmp, STATE)


def patch_state(**kwargs):
    with state_lock:
        data = load_state()
        data.update(kwargs)
        save_state(data)
        return data


def tail_line(text, fallback):
    # Errors come in a box, its last line is only a border.
    for line in reversed(text.splitlines()):
        if any(ch.isalpha() for ch in line):
            return line.strip(" │|\t")
    return fallback


def running():
    return proc is not None and proc.poll() is None


def clock():
    return time.strftime("%H:%M:%S")


def list_frames():
    index = os.path.join(FRAMES, "index.tsv")
    frames = []
    if not os.path.exists(index):
        return frames
    with open(index, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t", 1)
            if len(parts) != 2:
                continue
            name, label = parts
            if not name.endswith(".jpg") or "/" in name or ".." in name:
                continue
            if not os.path.exists(os.path.join(FRAMES, name)):
                continue
            frames.append({"file": name, "label": label})
    return frames


def build_label():
    try:
        stamp = time.strftime("%d.%m %H:%M", time.localtime(os.path.getmtime(WARMUP)))
    except OSError:
        stamp = "нет файла"
    return stamp


def pmd(args, timeout=25, udid=None):
    env = os.environ.copy()
    if udid:
        env["PYMOBILEDEVICE3_UDID"] = udid
    try:
        child = subprocess.Popen(
            [PMD, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
    except OSError:
        return 127, "", f"Не нашёл pymobiledevice3: {PMD}. Поставь его или укажи путь в переменной PMD."
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.communicate()
        return 124, "", f"Телефон не ответил за {timeout} с"
    return child.returncode, out or "", err or ""


def parse_json(text):
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def list_devices():
    code, out, err = pmd(["usbmux", "list"], timeout=15)
    rows = parse_json(out)
    if not isinstance(rows, list):
        return [], tail_line(err, "usbmux не ответил")
    devices = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        product = row.get("ProductType") or ""
        devices.append({
            "udid": row.get("UniqueDeviceID") or row.get("Identifier") or "",
            "name": row.get("DeviceName") or "iPhone",
            "model": MODELS.get(product, product or "iPhone"),
            "version": row.get("ProductVersion") or "",
            "connection": row.get("ConnectionType") or "",
            "index": index,
        })
    return devices, ""


def lockdown_info(udid):
    code, out, err = pmd(["lockdown", "info"], timeout=20, udid=udid)
    data = parse_json(out)
    if not isinstance(data, dict):
        return None, tail_line(err, "lockdown не ответил")
    keep = (
        "DeviceName", "ProductType", "ProductVersion", "PasswordProtected",
        "TrustedHostAttached", "HostAttached", "UniqueDeviceID", "DeviceClass",
    )
    return {key: data.get(key) for key in keep}, ""


def mounted_image(udid):
    code, out, err = pmd(["mounter", "list"], timeout=20, udid=udid)
    rows = parse_json(out)
    if not isinstance(rows, list):
        return None, tail_line(err, "образ не прочитался")
    for row in rows:
        if isinstance(row, dict) and row.get("IsMounted"):
            return row, ""
    return None, ""


def developer_mode(udid):
    code, out, err = pmd(["mounter", "query-developer-mode-status"], timeout=20, udid=udid)
    text = (out or "").strip().lower()
    if text in ("true", "false"):
        return text == "true", ""
    return None, tail_line(err, "режим разработчика не прочитался")


def wifi_facts(udid):
    code, out, err = pmd(["lockdown", "get", "com.apple.mobile.wireless_lockdown"], timeout=20, udid=udid)
    data = parse_json(out)
    if not isinstance(data, dict):
        data = {}
    code2, out2, err2 = pmd(["diagnostics", "battery", "wifi"], timeout=20, udid=udid)
    wifi = parse_json(out2)
    iface = ""
    if isinstance(wifi, dict):
        iface = str(wifi.get("IOInterfaceName") or "")
    return {
        "wifiConnections": bool(data.get("EnableWifiConnections")),
        "wifiDebug": bool(data.get("EnableWifiDebugging")),
        "interface": iface or "en0",
        "error": "" if code == 0 or code2 == 0 else (err2 or err).strip(),
    }


def signature_text(image):
    if not image:
        return "Образа нет. Подпись не трогаю."
    version = image.get("PersonalizedImageVersion") or "?"
    info = image.get("PersonalizedImageVersionInfo") or {}
    build = info.get("ProductBuildVersion") or "?"
    return f"Подпись не менял. Образ DeveloperDiskImage {version}, сборка {build}."


def row(key, title, state, label):
    return {"id": key, "title": title, "state": state, "label": label}


def status_for(udid):
    devices, err = list_devices()
    picked = None
    for device in devices:
        if not udid or device["udid"] == udid:
            picked = device
            break
    panel = load_state()
    if picked is None:
        return {
            "ok": True,
            "offline": True,
            "running": running(),
            "control": False,
            "checkedAt": clock(),
            "device": None,
            "devices": devices,
            "rows": [
                row("usb", "USB и доверие Mac", "bad", "Нет кабеля"),
                row("dev", "Режим разработчика", "unknown", "Не проверено"),
                row("unlock", "Экран разблокирован", "unknown", "Не проверено"),
                row("control", "Управление iPhone", "unknown", "Не проверено"),
                row("service", "Служба управления", "unknown", "Не проверено"),
                row("apps", "Доверие приложениям (через помощника)", "unknown", "Не проверено"),
            ],
            "signature": "Телефона на кабеле нет.",
            "note": "Телефона на кабеле нет. Серия прогрева не запускается.",
            "detail": err,
            "ip": panel.get("ip") or "",
            "screenAt": panel.get("screenAt") or "",
            "build": build_label(),
            "runs": panel.get("runs") or [],
        }

    with ThreadPoolExecutor(3) as pool:
        checks = [pool.submit(check, picked["udid"]) for check in (lockdown_info, developer_mode, mounted_image)]
        (info, info_err), (dev, dev_err), (image, image_err) = [check.result() for check in checks]
    trusted = bool(info and (info.get("TrustedHostAttached") or info.get("HostAttached")))
    locked = None
    if info is not None and "PasswordProtected" in info and info["PasswordProtected"] is not None:
        locked = bool(info["PasswordProtected"])
    mounted = image is not None
    service = panel.get("service")

    rows = [
        row("usb", "USB и доверие Mac", "ok" if trusted else "bad", "Есть" if trusted else "Нет доверия"),
        row("dev", "Режим разработчика",
            "ok" if dev else "bad" if dev is False else "unknown",
            "Включён" if dev else "Выключен" if dev is False else "Не проверено"),
        row("unlock", "Экран разблокирован",
            "ok" if locked is False else "bad" if locked else "unknown",
            "Да" if locked is False else "Закрыт" if locked else "Не проверено"),
        row("control", "Управление iPhone",
            "ok" if mounted and dev else "bad",
            "Готово" if mounted and dev else "Нет образа"),
        row("service", "Служба управления",
            "ok" if service else "bad" if service is False else "unknown",
            "Отвечает" if service else "Не отвечает" if service is False else "Не подключено"),
        row("apps", "Доверие приложениям (через помощника)",
            "ok" if dev and mounted else "bad",
            "Есть" if dev and mounted else "Ждёт телефон"),
    ]
    if panel.get("control"):
        note = "Управление включено. Проверка серию не запускает."
    else:
        note = "Управление выключено. Образ на телефоне не снимаю."
    if running():
        note = "Идёт прогрев. Экран и Home подождут, пока он кончится."
    return {
        "ok": True,
        "offline": False,
        "running": running(),
        "control": bool(panel.get("control")),
        "checkedAt": clock(),
        "device": picked,
        "devices": devices,
        "rows": rows,
        "signature": signature_text(image),
        "note": note,
        "detail": " ".join(part for part in (info_err, dev_err, image_err) if part),
        "ip": panel.get("ip") or "",
        "screenAt": panel.get("screenAt") or "",
        "build": build_label(),
        "runs": panel.get("runs") or [],
    }


def acquire():
    return phone_lock.acquire(timeout=90)


def shoot(udid):
    if running():
        return {"ok": False, "error": "Идёт прогрев. Экран сниму, когда он кончится."}
    if not acquire():
        return {"ok": False, "error": "Телефон занят другой проверкой."}
    try:
        code, out, err = pmd(["developer", "dvt", "screenshot", SHOT], timeout=50, udid=udid)
    finally:
        phone_lock.release()
    if code != 0 or not os.path.exists(SHOT):
        patch_state(service=False)
        return {"ok": False, "error": tail_line(err or out, "Снимок не вышел")}
    stamp = clock()
    patch_state(service=True, control=True, screenAt=stamp)
    return {"ok": True, "screenAt": stamp}


def press_home(udid):
    if running():
        return {"ok": False, "error": "Идёт прогрев. Home нажму, когда он кончится."}
    if not acquire():
        return {"ok": False, "error": "Телефон занят другой проверкой."}
    try:
        code, out, err = pmd(["developer", "core-device", "hid", "button", "home"], timeout=45, udid=udid)
    finally:
        phone_lock.release()
    if code != 0:
        return {"ok": False, "error": tail_line(err or out, "Home не нажался")}
    patch_state(service=True, control=True)
    return {"ok": True, "message": "Home нажат"}


def connect(udid):
    if running():
        return {"ok": False, "error": "Идёт прогрев. Подключу управление, когда он кончится."}
    if not acquire():
        return {"ok": False, "error": "Телефон занят другой проверкой."}
    try:
        dev, _ = developer_mode(udid)
        if dev is False:
            return {"ok": False, "error": "Режим разработчика выключен. Сам его не включаю: телефон перезагрузится."}
        image, _ = mounted_image(udid)
        if image is None:
            code, out, err = pmd(["mounter", "auto-mount"], timeout=120, udid=udid)
            if code != 0:
                return {"ok": False, "error": tail_line(err or out, "Образ не встал")}
        code, out, err = pmd(["developer", "dvt", "screenshot", SHOT], timeout=50, udid=udid)
    finally:
        phone_lock.release()
    if code != 0 or not os.path.exists(SHOT):
        patch_state(control=False, service=False)
        return {"ok": False, "error": tail_line(err or out, "Служба не ответила")}
    stamp = clock()
    patch_state(control=True, service=True, screenAt=stamp)
    return {"ok": True, "message": "Управление подключено", "screenAt": stamp}


def disconnect():
    patch_state(control=False)
    return {"ok": True, "message": "Управление выключено. Образ на телефоне оставил."}


def check_ip(udid):
    if not acquire():
        return {"ok": False, "error": "Телефон занят другой проверкой."}
    try:
        facts = wifi_facts(udid)
        devices, _ = list_devices()
    finally:
        phone_lock.release()
    here = any((not udid or device["udid"] == udid) for device in devices)
    parts = []
    parts.append("Кабель USB есть." if here else "По USB телефона нет.")
    parts.append(f"Интерфейс {facts['interface']}.")
    parts.append("Wi-Fi к этому Mac разрешён." if facts["wifiConnections"] else "Wi-Fi к этому Mac выключен.")
    parts.append("Отладка по Wi-Fi включена." if facts["wifiDebug"] else "Отладка по Wi-Fi выключена.")
    parts.append("Адрес IP телефон в эту проверку не отдал.")
    text = " ".join(parts)
    patch_state(ip=text)
    return {"ok": True, "ip": text}


def refresh_signature(udid):
    if not acquire():
        return {"ok": False, "error": "Телефон занят другой проверкой."}
    try:
        image, err = mounted_image(udid)
    finally:
        phone_lock.release()
    text = signature_text(image)
    if err:
        text = err
    return {"ok": True, "signature": text}


def save_diagnostics(udid):
    report = status_for(udid or "")
    report["savedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(DIAG, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    return {"ok": True, "path": DIAG, "message": "Диагностика сохранена"}


def remember_run(args, query):
    rec = {
        "id": str(time.time()),
        "at": clock(),
        "query": query,
        "args": " ".join(args[1:]),
        "state": "идёт",
        "result": "",
    }
    with state_lock:
        data = load_state()
        data["runs"] = [rec] + (data.get("runs") or [])
        data["runs"] = data["runs"][:12]
        save_state(data)
    return rec["id"]


def close_old_runs():
    """A run left as "идёт" by a previous server has nobody to finish it."""
    with state_lock:
        data = load_state()
        for rec in data["runs"]:
            if rec.get("state") == "идёт":
                rec["state"] = "прервано"
        save_state(data)


def build():
    """Compile warmup.swift when the binary is missing or older. Returns an error or ""."""
    if os.path.exists(WARMUP) and os.path.getmtime(WARMUP) >= os.path.getmtime(SOURCE):
        return ""
    cmd = ["swiftc", "-O", "-o", WARMUP, SOURCE]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        return "Нет swiftc. Поставь Xcode Command Line Tools: xcode-select --install"
    except subprocess.TimeoutExpired:
        return "warmup.swift собирался дольше пяти минут"
    if done.returncode != 0:
        errors = [line for line in done.stderr.splitlines() if "error:" in line]
        return "warmup.swift не собрался: " + (errors[0] if errors else tail_line(done.stderr, "нет причины"))
    return ""


def stop_warmup():
    global stopped
    if not running():
        return {"ok": False, "error": "Сейчас ничего не идёт"}
    stopped = proc
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    return {"ok": True, "message": "Прогрев остановлен"}


def whole(value, default):
    try:
        return min(200, max(0, int(value)))
    except (TypeError, ValueError):
        return default


def finish_run(rec_id, state, result):
    with state_lock:
        data = load_state()
        for rec in data.get("runs") or []:
            if rec.get("id") == rec_id:
                rec["state"] = state
                rec["result"] = result
                break
        save_state(data)


def watch_run(child, rec_id):
    child.wait()
    text = ""
    if os.path.exists(LOG):
        with open(LOG, encoding="utf-8", errors="replace") as handle:
            text = handle.read()[-800:]
    lines = [line for line in text.splitlines() if line.strip()]
    if stopped is child:
        finish_run(rec_id, "остановлено", "")
        return
    finish_run(rec_id, "готово" if child.returncode == 0 else "ошибка", lines[-1] if lines else "")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, code, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_file(self, path, content_type, download=None):
        if not os.path.exists(path):
            self.send_error(404)
            return
        with open(path, "rb") as handle:
            raw = handle.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        self.wfile.write(raw)

    def read_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            data = {}
        return data if isinstance(data, dict) else {}

    def udid_of(self, body=None):
        if body and body.get("udid"):
            return str(body["udid"])
        query = parse_qs(urlparse(self.path).query)
        values = query.get("udid") or []
        return values[0] if values else ""

    def from_this_page(self):
        """Other sites open in the browser must not reach the phone."""
        hosts = (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
        origin = self.headers.get("Origin")
        if self.headers.get("Host") in hosts and (origin is None or origin in [f"http://{h}" for h in hosts]):
            return True
        self.send_error(403)
        return False

    def do_GET(self):
        if not self.from_this_page():
            return
        path = urlparse(self.path).path
        if path == "/api/devices":
            devices, err = list_devices()
            self.send_json(200, {"devices": devices, "error": err, "running": running()})
            return
        if path == "/api/status":
            self.send_json(200, status_for(self.udid_of()))
            return
        if path == "/log":
            text = ""
            if os.path.exists(LOG):
                with open(LOG, encoding="utf-8", errors="replace") as handle:
                    text = handle.read()[-8000:]
            self.send_json(200, {"running": running(), "text": text})
            return
        if path == "/screen.png":
            self.send_file(SHOT, "image/png")
            return
        if path == "/api/frames":
            self.send_json(200, {"frames": list_frames(), "running": running()})
            return
        if path.startswith("/frames/"):
            name = path[len("/frames/"):]
            if name.endswith(".jpg") and "/" not in name and ".." not in name:
                self.send_file(os.path.join(FRAMES, name), "image/jpeg")
                return
            self.send_error(404)
            return
        if path == "/diagnostics.json":
            self.send_file(DIAG, "application/json; charset=utf-8", "diagnostics.json")
            return
        if path in ("/", "/index.html"):
            self.send_file(os.path.join(ROOT, "index.html"), "text/html; charset=utf-8")
            return
        self.send_error(404)

    def do_POST(self):
        if not self.from_this_page():
            return
        path = urlparse(self.path).path
        body = self.read_body()
        udid = self.udid_of(body)
        if path == "/api/screen":
            result = shoot(udid)
        elif path == "/api/home":
            result = press_home(udid)
        elif path == "/api/connect":
            result = connect(udid)
        elif path == "/api/disconnect":
            result = disconnect()
        elif path == "/api/ip":
            result = check_ip(udid)
        elif path == "/api/signature":
            result = refresh_signature(udid)
        elif path == "/api/recheck":
            result = status_for(udid)
            result["message"] = "Проверил ещё раз. Подпись не менял."
        elif path == "/api/diagnostics":
            result = save_diagnostics(udid)
        elif path == "/start":
            with start_lock:
                result = self.start_warmup(body)
        elif path == "/stop":
            result = stop_warmup()
        else:
            self.send_error(404)
            return
        self.send_json(200 if result.get("ok") else 409, result)

    def start_warmup(self, body):
        global proc
        if running():
            return {"ok": False, "error": "Уже идёт"}
        error = build()
        if error:
            return {"ok": False, "error": error}
        query = str(body.get("query") or "").strip() or "нейросети"
        cmd = [WARMUP]
        if body.get("mode") == "exact":
            counts = [whole(body.get(name), 0) for name in ("feed", "reels", "search")]
            if not any(counts):
                return {"ok": False, "error": "Везде ноль, смотреть нечего"}
            cmd += ["--feed", str(counts[0]), "--reels", str(counts[1]), "--search", str(counts[2])]
        else:
            cmd += ["--upto", str(max(1, whole(body.get("upto"), 5)))]
        cmd += ["--query", query]
        shown = list(cmd)
        udid = self.udid_of(body)
        if udid:
            cmd += ["--udid", udid]
        if not acquire():
            return {"ok": False, "error": "Телефон занят другой проверкой."}
        try:
            with open(LOG, "w", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    cwd=HOME, env={**os.environ, "PMD": PMD},
                )
        except OSError as exc:
            return {"ok": False, "error": f"Не запустился {WARMUP}: {exc.strerror}"}
        finally:
            phone_lock.release()
        rec_id = remember_run(shown, query)
        threading.Thread(target=watch_run, args=(proc, rec_id), daemon=True).start()
        return {"ok": True}


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        sys.exit(f"Порт {PORT} не открылся: {exc.strerror}. Возможно, страница уже запущена.")
    close_old_runs()
    if not os.access(PMD, os.X_OK):
        print(f"Не нашёл pymobiledevice3: {PMD}. Поставь его или укажи путь в переменной PMD.")
    print("Собираю warmup.swift, если он менялся.", flush=True)
    error = build()
    if error:
        print(error)
    print(f"Страница: http://127.0.0.1:{PORT}/", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if running():
            stop_warmup()


if __name__ == "__main__":
    main()
