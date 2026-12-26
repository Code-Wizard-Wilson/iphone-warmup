#!/usr/bin/env python3
"""The phones' screens and hands in a browser, from this computer or from anywhere.

This is the common part: it finds the phones, the Instagrams and TikToks on them, starts and stops one worker.py for each, lets
people in by the key and hands their requests over to the worker. It never reads or presses a phone's screen itself.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from urllib.parse import urlparse

from apps import APPS, INSTAGRAM
from phone import HERE, QUIET, Adb, Problem, explain, find_adb, place
from taste import Memory
from web import Config, Door, Handler, Server

CONFIG = os.path.join(HERE, "config.json")
MEMORY = os.path.join(HERE, "memory.json")  # of the versions that kept all the phones in one file
PHONES = os.path.join(HERE, "phones")


class Tunnel:
    """The way in from the internet. A Cloudflare quick tunnel, or any command from config.json."""

    def __init__(self, config, door, port):
        self.config, self.door, self.port = config, door, port
        self.lock = threading.Lock()
        self.process = None
        self.wanted = False
        self.address = None
        self.problem = ""
        self.ready = False    # cloudflared gives the address before anyone can come in by it
        self.since = 0        # when it began to connect
        self.visited = None   # when the screen was last opened through the tunnel

    def command(self):
        own = self.config.get("tunnel_command")
        if own:
            words = shlex.split(own) if isinstance(own, str) else [str(word) for word in own]
            return [word.replace("{port}", str(self.port)) for word in words]
        found = shutil.which("cloudflared") or next(
            (path for path in ("/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared") if os.path.isfile(path)), None)
        if not found:
            how = {"darwin": "brew install cloudflared", "win32": "winget install Cloudflare.cloudflared"}
            raise Problem("Для доступа из интернета нужен cloudflared. Поставь его: "
                          + how.get(sys.platform, "https://developers.cloudflare.com/tunnel/downloads/"))
        words = [found, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%d" % self.port]
        for mail in self.config.get("mail") or []:
            words += ["--allowed-mail", mail]
        return words

    def open(self):
        with self.lock:
            if self.wanted:
                return
            words = self.command()
            self.wanted = True
            self.problem = ""
            self.visited = None
            threading.Thread(target=self._keep, args=(words,), daemon=True).start()

    def _keep(self, words):
        fails = 0
        while self.wanted:
            output = deque(maxlen=30)
            began = time.time()
            try:
                process = subprocess.Popen(words, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, **QUIET)
            except OSError as problem:
                self.wanted = False
                self.problem = "Туннель не запустился: %s" % problem
                return
            self.process = process
            if not self.wanted:
                process.terminate()
            self.address = self.config.get("public_url")
            self.ready, self.since = False, time.time()
            for line in process.stdout:
                line = line.decode("utf-8", "replace").strip()
                output.append(line)
                seen = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if seen and "api.trycloudflare.com" not in line and not self.config.get("public_url"):
                    self.address = seen[0]
                if "Registered tunnel connection" in line:
                    self.ready, self.problem = True, ""
                    if self.address:
                        print("Из интернета: %s/#key=%s" % (self.address, self.door.key), flush=True)
                elif self.ready and ("Unregistered tunnel connection" in line or "Lost connection with the edge" in line):
                    self.ready, self.since = False, time.time()
            process.wait()
            self.address, self.ready = None, False
            if not self.wanted:
                return
            fails = 0 if time.time() - began > 60 else fails + 1
            last = next((line for line in reversed(output) if "ERR" in line or "error" in line.lower()), output[-1] if output else "")
            self.problem = "Туннель закрылся: %s" % last[-200:]
            if fails >= 5:
                self.wanted = False
                return
            time.sleep(min(30, 2 ** fails))

    def close(self):
        self.wanted = self.ready = False
        self.address = None
        self.problem = ""
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def about(self):
        own = bool(self.config.get("tunnel_command"))
        problem = self.problem
        # What another program says about its connection is unknown, so only cloudflared is judged.
        if self.wanted and self.address and not own and not self.ready and not problem and time.time() - self.since > 40:
            problem = ("Cloudflare не отвечает, пробую дальше. Похоже, сеть не пускает порт 7844: "
                       "выключи VPN на компьютере или попробуй другую сеть, например раздай интернет с телефона")
        return {"open": self.wanted, "address": self.address, "problem": problem,
                "ready": self.ready or own, "visited": self.visited, "mail": self.config.get("mail") or [], "own": own}


class Worker:
    """A process that has one account of one phone. When it dies, the others do not notice."""

    def __init__(self, name, title, adb, port, app=INSTAGRAM, user=None, copy="", package=None):
        """user is the Android user of a clone and copy is what to call it, package is the app's name on this phone."""
        self.owner, self.app, self.user = name, app, user
        self.label = app.title + (", " + copy if copy else "")
        self.name = name + ("" if user is None else "-u%d" % user) + ("" if app is INSTAGRAM else "-" + app.name)
        self.title = title
        self.folder = os.path.join(PHONES, self.name)
        self.words = [sys.executable, os.path.join(HERE, "worker.py"), self.folder, "--adb", adb, "--port", str(port),
                      "--screen", os.path.join(PHONES, name, "screen"), "--app", app.name,
                      "--package", package or app.packages[0]] + ([] if user is None else ["--user", str(user)])
        self.lock = threading.Lock()
        self.process = None
        self.wanted = True
        self.port = self.pass_ = None
        self.problem = ""
        self.fails, self.again = 0, 0
        self.told = None
        self.phone = None  # what adb says about the phone now

    def keep(self):
        """Starts the process, and once more when it has died."""
        with self.lock:
            if self.process and self.process.poll() is not None:
                code, self.process, self.port = self.process.returncode, None, None
                self.problem = self.problem or "Работник остановился сам, код %s. Включаю его снова" % code
                self.fails = self.fails + 1 if time.time() - self.began < 60 else 1
                self.again = time.time() + min(60, 3 * 2 ** min(self.fails - 1, 5))
            if not self.wanted or self.process or time.time() < self.again:
                return
            self.began, self.told = time.time(), None
            try:
                self.process = subprocess.Popen(self.words, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **QUIET)
            except OSError as problem:
                self.problem, self.again = "Работник не запустился: %s" % problem, time.time() + 30
                return
            threading.Thread(target=self._meet, args=(self.process,), daemon=True).start()

    def _meet(self, process):
        """The first line of a worker is its port or what went wrong."""
        try:
            hello = json.loads(process.stdout.readline() or b"{}")
        except ValueError:
            hello = {}
        with self.lock:
            if process is self.process:
                self.port, self.pass_, self.problem = hello.get("port"), hello.get("pass"), hello.get("problem", "")
        self.tell(self.phone)

    def tell(self, phone, clash=False):
        """Where the phone is now. A worker knows only what is said here."""
        self.phone = phone
        order = {"serial": phone and phone["serial"], "state": phone["state"] if phone else "none", "clash": clash}
        with self.lock:
            if self.process and self.port and order != self.told:
                try:
                    self.process.stdin.write((json.dumps(order) + "\n").encode("utf-8"))
                    self.process.stdin.flush()
                    self.told = order
                except OSError:
                    pass  # it has just died, keep() will see that

    def turn(self, on):
        with self.lock:
            self.wanted = on
            process = self.process
            if on:
                self.fails = self.again = 0
                self.problem = ""
                return
            self.process = self.port = None
        if process:
            self.end(process)

    @staticmethod
    def end(process):
        """Politely first: a worker lets the phone go and saves what it has learned."""
        try:
            process.stdin.close()
        except OSError:
            pass
        for hurry in (process.terminate, process.kill, lambda: None):
            try:
                process.wait(8)
                break
            except subprocess.TimeoutExpired:
                hurry()

    def about(self):
        phone = self.phone
        return {"name": self.name, "phone": self.owner, "label": self.label, "title": phone["name"] if phone else self.title, "on": self.wanted,
                "ready": bool(self.port), "port": self.port, "problem": self.problem,
                "serial": phone and phone["serial"], "state": phone["state"] if phone else "none",
                "wireless": bool(phone) and phone["wireless"]}


class Panel:
    """Everything that lives longer than one request."""

    def __init__(self, adb, config, port):
        self.adb, self.config, self.port = adb, config, port
        self.door = Door(config)
        self.tunnel = Tunnel(config, self.door, port)
        self.asking, self.looking = threading.Lock(), threading.Lock()
        self.workers = {}
        self.names = {}   # by adb's name of a phone, while it is connected
        self.before = {}  # the same, also of phones that have gone
        self.apps = {}    # by the phone's own name: when they were looked for, and what was found, as (app, Android user)
        self.called = {}  # when a lost phone was last called over Wi-Fi
        self.closing = threading.Event()
        self.sockets = set()
        self.phones, self.phones_at, self.phones_problem = [], 0, ""

    def devices(self, fresh=False):
        with self.asking:
            if fresh or time.time() - self.phones_at > 1.5:
                try:
                    self.phones, self.phones_problem = self.adb.devices(), ""
                except Problem as problem:
                    self.phones, self.phones_problem = [], str(problem)
                self.phones_at = time.time()
            return self.phones

    def serial(self, value):
        """Only a phone from adb's own list goes any further."""
        for phone in self.devices():
            if phone["serial"] == value:
                if phone["state"] != "device":
                    raise explain("device " + phone["state"], "Телефон не готов")
                return value
        raise Problem("Этот телефон не подключён")

    # Workers

    def look(self):
        """Gives every account on every connected phone its worker, and every worker its phone."""
        with self.looking:
            phones = self.devices()
            here = {phone["serial"] for phone in phones}
            # Another phone may come back under the same address.
            self.names = {serial: name for serial, name in self.names.items() if serial in here}
            found = {}
            for phone in phones:
                serial = phone["serial"]
                if serial not in self.names and phone["state"] == "device":
                    try:
                        number, name = self.adb.identity(serial)
                    except Problem:
                        continue  # not ready yet, the next look will tell
                    self.names[serial] = name
                    if name not in self.workers:
                        self.adopt(number, name)
                        self.workers[name] = Worker(name, phone["name"], self.adb.path, self.port + 1)
                    self.before[serial] = name
                # A phone that asks about debugging again does not say who it is, but its address is known.
                name = self.names.get(serial) or (self.before.get(serial) if phone["state"] != "device" else None)
                if name:
                    found.setdefault(name, []).append(phone)
            for name, ways in found.items():
                now = self.workers[name].phone
                # The way in use stays, so that a second connection does not break a run. Then the cable is better.
                ways.sort(key=lambda way: (way["state"] != "device", way["serial"] != (now and now["serial"]), way["wireless"]))
                self.look_for_apps(name, ways[0])
            for worker in list(self.workers.values()):
                way = found.get(worker.owner, [None])[0]
                if way and way["state"] == "device" and worker.name != worker.owner and (worker.app.name, worker.user) not in self.apps[worker.owner][1]:
                    way = dict(way, state="absent")
                worker.keep()
                worker.tell(way, self.quarrel())

    def look_for_apps(self, name, phone):
        """An app or its clone may be put on the phone or removed at any time, but not often."""
        at, known = self.apps.get(name, (0, set()))
        if phone["state"] != "device" or time.time() - at < 20:
            self.apps.setdefault(name, (0, set()))
            return
        try:
            found = [(app, user, copy, package) for user, (copy, packages) in self.adb.apps(phone["serial"]).items()
                     for app in APPS.values() for package in app.packages if package in packages]
        except Problem:
            self.apps[name] = (time.time(), known)  # what was known stays
            return
        self.apps[name] = (time.time(), {(app.name, user) for app, user, _, _ in found})
        for app, user, copy, package in found:
            if app is INSTAGRAM and user is None:
                continue  # the phone itself came with this one
            worker = Worker(name, phone["name"], self.adb.path, self.port + 1, app, user, copy, package)
            if worker.name not in self.workers:
                os.makedirs(worker.folder, exist_ok=True)
                self.workers[worker.name] = worker

    def quarrel(self):
        """Two versions of adb on one computer throw each other out, and every time the phones are lost for a moment."""
        return time.time() - self.adb.clash < 600

    def adopt(self, number, name):
        """Makes the phone's own folder and moves there what the common file knew about it."""
        folder = os.path.join(PHONES, name)
        os.makedirs(folder, exist_ok=True)
        own = os.path.join(folder, "memory.json")
        if os.path.exists(MEMORY) and not os.path.exists(own):
            try:
                common, memory = Memory(MEMORY), Memory(own)
                if number in common.phones:
                    memory.phones[name] = common.phones.pop(number)
                    memory.save()
                    common.save()
            except (Problem, OSError) as problem:
                print("Память %s не перенеслась: %s" % (name, problem), file=sys.stderr)

    def lasting(self):
        """Phones in the persistent mode, connected or not: name and where to call them."""
        found = {}
        for name in os.listdir(PHONES) if os.path.isdir(PHONES) else ():
            try:
                with open(os.path.join(PHONES, name, "memory.json"), encoding="utf-8") as file:
                    mode = json.load(file)["phones"][name].get("steady") or {}
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if mode.get("on"):
                found[name] = mode.get("address")
        return found

    def lost(self):
        """Phones in the persistent mode that are not connected."""
        here = {name for name, worker in self.workers.items() if worker.phone}
        return {name: address for name, address in self.lasting().items() if name not in here}

    def call(self):
        """adb forgets a phone on Wi-Fi when the connection breaks."""
        for address in set(self.lost().values()):
            if address and time.time() - self.called.get(address, 0) > 60:
                self.called[address] = time.time()
                try:
                    self.connect(address)
                except Problem:
                    pass

    def watch(self):
        while not self.closing.is_set():
            for step in (self.look, self.call):
                try:
                    step()
                except Exception:
                    traceback.print_exc()
            self.closing.wait(2)

    def state(self):
        return {"phones": self.devices(), "problem": self.phones_problem, "quarrel": self.quarrel(), "tunnel": self.tunnel.about(),
                "workers": [worker.about() for worker in sorted(self.workers.values(), key=lambda one: (one.owner, one.user or 0, one.name))],
                "missing": len({re.sub(r"(-u\d+)?(-tiktok)?$", "", name) for name in self.lost()}), "local_key": self.door.key}

    # Connections

    def unplug(self, serial):
        """From the cable to Wi-Fi."""
        address = self.adb.address(serial) + ":5555"
        self.adb.run("tcpip", "5555", serial=serial)
        for _ in range(8):
            time.sleep(1)
            try:
                self.connect(address)
                return "Телефон на Wi-Fi, кабель можно отсоединить"
            except Problem as problem:
                last = problem
        raise last

    def connect(self, address):
        output = self.adb.run("connect", place(address), timeout=20, failure="Не подключился")
        if "connected to" not in output:
            raise explain(output, "Не подключился")
        self.devices(fresh=True)
        return "Подключён " + address

    def pair(self, address, code):
        if not re.fullmatch(r"\d{6}", str(code or "").strip()):
            raise Problem("Код для подключения состоит из шести цифр")
        output = self.adb.run("pair", place(address), str(code).strip(), timeout=30, failure="Не сопряглось")
        if "Successfully paired" not in output:
            raise explain(output, "Не сопряглось")
        return "Код принят. Теперь подключись по адресу с основного экрана «Отладка по Wi-Fi», порт там другой"

    def hang_up(self):
        for one in list(self.sockets):
            try:
                one.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.closing.set()
        self.tunnel.close()
        enders = [threading.Thread(target=worker.turn, args=(False,)) for worker in self.workers.values()]
        for one in enders:
            one.start()
        for one in enders:
            one.join()


class Gate(Handler):
    """The page with all the phones. What is under /phone/NAME/ goes to the worker of that phone as it is."""

    panel = None

    def from_far(self):
        """Tunnels tell whom they speak for, a browser on this computer does not."""
        return any(self.headers.get(name) for name in ("Cf-Connecting-Ip", "X-Forwarded-For", "X-Forwarded-Host"))

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.page(os.path.join(HERE, "index.html"))
        elif path == "/favicon.ico":
            self.answer(204, b"")
        elif not self.inside():
            self.answer(401, {"error": "Нужен ключ"})
        elif path == "/api/state":
            self.answer(200, self.panel.state())
        elif path.startswith("/phone/"):
            self.pass_on()
        else:
            self.answer(404, {"error": "Нет такой страницы"})

    def do(self, path, body):
        panel = self.panel
        if path.startswith("/phone/"):
            return self.pass_on(body if self.raw(path) else json.dumps(body).encode("utf-8"))
        if path == "/api/connect":
            return {"text": panel.connect(body.get("address"))}
        if path == "/api/pair":
            return {"text": panel.pair(body.get("address"), body.get("code"))}
        if path == "/api/unplug":
            return {"text": panel.unplug(panel.serial(body.get("serial")))}
        if path == "/api/worker":
            worker = panel.workers.get(body.get("name"))
            if not worker:
                raise Problem("Такого аккаунта здесь ещё не было")
            worker.turn(bool(body.get("on")))
            return {}
        if path == "/api/tunnel":
            if body.get("open"):
                mail = [str(one).strip() for one in body.get("mail") or [] if str(one).strip()]
                if any(not re.fullmatch(r"[^\s@,\-][^\s@,]*@[^\s@,]+\.[^\s@,]+", one) for one in mail):
                    raise Problem("Почта нужна в виде name@example.com")
                if mail != (panel.config.get("mail") or []):
                    panel.config.set("mail", mail)
                panel.tunnel.open()
            else:
                panel.tunnel.close()
            return {}
        if path == "/api/new-key":
            panel.door.change()
            panel.hang_up()
            return {"key": panel.door.key}
        raise Problem("Нет такой команды")

    def raw(self, path):
        return bool(re.fullmatch(r"/phone/[^/]+/api/video", path))

    def pass_on(self, body=b""):
        """Hands the request over and carries the bytes both ways, without looking into them."""
        _, _, name, rest = self.path.split("/", 3) if self.path.count("/") > 2 else ("", "", "", "")
        worker = self.panel.workers.get(name)
        port = worker and worker.port
        if not port:
            return self.answer(409, {"error": worker and worker.problem or "Программа этого телефона не запущена"})
        live = self.command == "GET" and urlparse(rest).path == "api/screen"
        if live and not self.wants_socket():
            return self.answer(400, {"error": "Запрос не подходит"})
        try:
            far = socket.create_connection(("127.0.0.1", port), 5)
        except OSError:
            return self.answer(409, {"error": "Программа этого телефона не отвечает"})
        self.close_connection = True
        lines = ["%s /%s HTTP/1.1" % (self.command, rest), "Cookie: phone=%s" % worker.pass_, "Content-Length: %d" % len(body)]
        lines += ["%s: %s" % pair for pair in self.headers.items() if pair[0].lower() not in ("cookie", "content-length", "connection")]
        lines.append("Connection: " + ("Upgrade" if live else "close"))
        with far:
            far.settimeout(None)
            far.sendall("\r\n".join(lines + ["", ""]).encode("latin-1") + body)
            if live:
                if self.from_far():
                    self.panel.tunnel.visited = time.time()
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                far.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.panel.sockets.add(self.connection)
                threading.Thread(target=self._touches, args=(far,), daemon=True).start()
            try:
                while True:
                    data = far.recv(65536)
                    if not data:
                        break
                    self.wfile.write(data)
            finally:
                self.panel.sockets.discard(self.connection)
                if live:
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)  # ends the other direction
                    except OSError:
                        pass

    def _touches(self, far):
        try:
            while True:
                data = self.rfile.read1(65536)
                if not data:
                    break
                far.sendall(data)
        except (OSError, ValueError):
            pass
        try:
            far.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def stay_awake():
    """A sleeping Mac is out of reach. Lets it sleep again when this program ends."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    options = argparse.ArgumentParser(description="Экраны Android в браузере, прогрев Instagram и TikTok, выкладка каруселей")
    options.add_argument("--public", action="store_true", help="сразу открыть доступ из интернета")
    options.add_argument("--port", type=int, help="порт страницы, обычно 8770. Телефоны берут следующие")
    options.add_argument("--host", default="127.0.0.1", help="0.0.0.0 пускает из домашней сети, но без живого видео")
    options.add_argument("--adb", help="путь к adb")
    options.add_argument("--no-browser", action="store_true", help="не открывать страницу самому")
    given = options.parse_args()
    try:
        config = Config(CONFIG)
        port = given.port or config.get("port") or 8770
        panel = Panel(Adb(find_adb(given.adb or config.get("adb"))), config, port)
        Gate.panel, Gate.door = panel, panel.door
        server = Server((given.host, port), Gate)
        if given.public:
            panel.tunnel.open()
    except Problem as problem:
        sys.exit("СТОП: %s" % problem)
    except OSError as problem:
        sys.exit("СТОП: порт %s занят или недоступен (%s). Возьми другой: --port 8780" % (port, problem))
    stay_awake()
    link = "http://127.0.0.1:%d/#key=%s" % (port, panel.door.key)
    print("Страница: %s\nВ ссылке ключ от телефонов. Не давай её никому.\nОстановить: Ctrl+C" % link, flush=True)
    if panel.lasting():
        print("Включён постоянный режим: прогрев продолжится сам. Остановить его можно на странице", flush=True)
    threading.Thread(target=panel.watch, daemon=True).start()
    if not given.no_browser:
        webbrowser.open(link)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    panel.close()


if __name__ == "__main__":
    main()
