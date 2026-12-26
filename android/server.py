#!/usr/bin/env python3
"""The phone's screen and hands in a browser, from this computer or from anywhere.

Only the standard library. Everything except the empty page needs the key.
"""

import argparse
import base64
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import steady
from instagram import Hands, Run, Stopped
from phone import HERE, QUIET, Adb, Mirror, Problem, Reader, explain, find_adb, place
from taste import Memory, phrases, topic_words

CONFIG = os.path.join(HERE, "config.json")
MEMORY = os.path.join(HERE, "memory.json")
COOKIE = "warmup"


class Config:
    """Settings that outlive a restart. The key is in here, so the file is for its owner only."""

    def __init__(self, path):
        self.path = path
        self.values = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as file:
                    self.values = json.load(file)
                if not isinstance(self.values, dict):
                    raise ValueError
            except (OSError, ValueError):
                raise Problem("Файл настроек испорчен: %s. Поправь его или удали" % path)

    def get(self, name, otherwise=None):
        return self.values.get(name, otherwise)

    def set(self, name, value):
        self.values[name] = value
        draft = self.path + ".new"
        with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
            json.dump(self.values, file, ensure_ascii=False, indent=2)
        os.replace(draft, self.path)


class Door:
    """Who may come in: whoever has the key. A browser gets a cookie made from it."""

    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.wrong = deque()
        if len(str(config.get("key", ""))) < 12:
            if config.get("key"):
                raise Problem("Ключ в config.json короче 12 знаков. По ссылке из интернета такой подберут")
            config.set("key", secrets.token_urlsafe(24))

    @property
    def key(self):
        return str(self.config.get("key"))

    def pass_for(self, key):
        return hmac.new(key.encode("utf-8"), b"warmup browser", hashlib.sha256).hexdigest()

    def enter(self, key):
        """The pass for the cookie, or None."""
        with self.lock:
            now = time.time()
            while self.wrong and now - self.wrong[0] > 300:
                self.wrong.popleft()
            if len(self.wrong) >= 20:
                raise Problem("Слишком много неверных ключей. Подожди пять минут")
            if hmac.compare_digest(key.encode("utf-8"), self.key.encode("utf-8")):
                return self.pass_for(self.key)
            self.wrong.append(now)
        time.sleep(0.5)
        return None

    def knows(self, value):
        return hmac.compare_digest(value.encode("utf-8"), self.pass_for(self.key).encode("utf-8"))

    def change(self):
        self.config.set("key", secrets.token_urlsafe(24))


class Tunnel:
    """The way in from the internet. A Cloudflare quick tunnel, or any command from config.json."""

    def __init__(self, config, port):
        self.config, self.port = config, port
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
                        print("Из интернета: %s/#key=%s" % (self.address, KEEPER.door.key), flush=True)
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


class Job:
    """A run on one phone, with its log."""

    def __init__(self, adb, serial, plan, diary, lines=None, after=None):
        """lines is the log to go on with, after is called with the job when its run is over."""
        self.lines = deque(maxlen=500) if lines is None else lines
        self.problem, self.after = None, after
        self.stop = threading.Event()
        self.state = "running"
        self.result = ""
        self.reader = Reader(adb, serial)
        self.hands = Hands(adb, serial, self.reader)
        self.run = Run(self.hands, plan, self.log, self.stop, diary)
        self.plan, self.diary = plan, diary
        self.thread = threading.Thread(target=self._work, daemon=True)
        self.thread.start()

    def log(self, line):
        self.lines.append(time.strftime("%H:%M:%S ") + line)

    def _work(self):
        plan = self.plan
        self.log("старт: сам решаю, %d мин" % plan["minutes"] if plan["minutes"]
                 else "старт: лента %d, рилсы %d, поиск %d" % (plan["feed"], plan["reels"], plan["search"]))
        self.log("лайки по теме: %s, не больше %d" % (", ".join(plan["topic"]), plan["max_likes"]) if plan["by_topic"]
                 else "лайк на каждый третий, не больше %d" % plan["max_likes"])
        state, result = "failed", ""
        try:
            whole = self.run.go()
            self.run.total("готово" if whole else "готово не полностью")
            state, result = "done", "Готово" if whole else "Готово, но не полностью: причина в журнале"
        except Stopped:
            self.run.total("прервано")
            state, result = "stopped", "Остановлено"
            self.log("СТОП: остановлено с этой страницы")
        except Problem as problem:
            self.run.total("прервано")
            result, self.problem = str(problem), problem
            self.log("СТОП: " + result)
        except Exception as problem:  # a bug here must not look like a run that goes on for ever
            traceback.print_exc()
            result = "Ошибка в программе: %s" % problem
            self.log("СТОП: " + result)
        self.reader.close()
        try:
            self.diary.finish(self.run.counts, self.run.liked)
            if self.after:
                self.after(state, result, self.problem)
            self.diary.memory.save()
        except OSError as problem:
            self.log("память не сохранилась: %s" % problem)
        self.result, self.state = result, state

    def about(self):
        return {"state": self.state, "result": self.result, "lines": list(self.lines)}


class Keeper:
    """Everything that lives longer than one request."""

    def __init__(self, adb, config, port):
        self.adb, self.config = adb, config
        self.door = Door(config)
        self.tunnel = Tunnel(config, port)
        self.lock = threading.Lock()
        self.asking = threading.Lock()
        self.mirrors, self.jobs = {}, {}
        self.memory = Memory(MEMORY)
        self.names = {}
        self.called = {}  # when a lost phone was last called over Wi-Fi
        self.closing = threading.Event()
        self.sockets = set()
        self.phones, self.phones_at, self.phones_problem = [], 0, ""

    def devices(self, fresh=False):
        with self.asking:
            if fresh or time.time() - self.phones_at > 2:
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

    def mirror(self, serial):
        with self.lock:
            if serial not in self.mirrors:
                self.mirrors[serial] = Mirror(self.adb, serial)
            return self.mirrors[serial]

    def state(self):
        phones = []
        for phone in self.devices():
            job = self.jobs.get(phone["serial"])
            phones.append(dict(phone, job=job.about() if job else None, **self.remembered(phone)))
        here = {self.names.get(phone["serial"]) for phone in phones if phone["state"] == "device"}
        return {"phones": phones, "problem": self.phones_problem, "tunnel": self.tunnel.about(),
                "missing": sum(name not in here for name in self.lasting()),
                "local_key": self.door.key}

    def diary(self, serial):
        if serial not in self.names:
            self.names[serial] = Hands(self.adb, serial, None).identity()
        return self.memory.diary(self.names[serial])

    def remembered(self, phone):
        if phone["state"] == "device":
            try:
                diary = self.diary(phone["serial"])
                return {"memory": diary.about(), "steady": steady.about(diary.record.get("steady"))}
            except Problem:
                pass
        return {"memory": None, "steady": None}

    def lasting(self):
        """Phones in the persistent mode, connected or not."""
        with self.memory.lock:
            return {name: record["steady"] for name, record in self.memory.phones.items()
                    if (record.get("steady") or {}).get("on")}

    def plan(self, body):
        def count(name, most, least=0):
            value = body.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
                raise Problem("Число «%s» должно быть от %d до %d" % (name, least, most))
            return value
        query = str(body.get("query") or "")[:300]
        topic = topic_words(str(body.get("topic") or "")[:300]) or topic_words(query)
        plan = {"minutes": count("minutes", 120), "feed": count("feed", 100), "reels": count("reels", 100),
                "search": count("search", 100), "max_likes": count("max_likes", 100),
                "day_likes": count("day_likes", 200) if "day_likes" in body else 200,
                "queries": phrases(query), "topic": topic, "skip": topic_words(str(body.get("skip") or "")[:300]),
                "by_topic": body.get("likes") != "third" and bool(topic), "need_vpn": bool(body.get("need_vpn"))}
        if body.get("steady") and not plan["minutes"]:
            raise Problem("Впиши, сколько минут длится один заход")
        if plan["minutes"] and not topic:
            raise Problem("Впиши тему или слова поиска, иначе решать не по чему")
        if not plan["minutes"] + plan["feed"] + plan["reels"] + plan["search"]:
            raise Problem("Все числа по нулям, смотреть нечего")
        if plan["search"] and not plan["queries"]:
            raise Problem("Впиши слова поиска или поставь поиску ноль")
        if not body.get("steady"):
            return plan, None
        return plan, steady.new(plan, count("pause", 1440), steady.clock(body.get("since")), steady.clock(body.get("until")))

    def begin(self, serial, body):
        plan, lasting = self.plan(body)
        diary = self.diary(serial)
        if (diary.record.get("steady") or {}).get("on"):
            raise Problem("Включён постоянный режим. Сначала останови его")
        if not lasting:
            self.launch(serial, plan, diary)
            return
        if self.busy(diary):
            raise Problem("На этом телефоне прогон уже идёт")
        with self.memory.lock:
            lasting["address"] = serial if ":" in serial else None
            diary.record["steady"] = lasting
        self.memory.save()
        self.go_on()

    def busy(self, diary):
        return any(job.state == "running" and job.diary.record is diary.record for job in list(self.jobs.values()))

    def launch(self, serial, plan, diary, lasting=None):
        with self.lock:
            job = self.jobs.get(serial)
            if job and job.state == "running":
                raise Problem("На этом телефоне прогон уже идёт")
            if self.busy(diary):
                raise Problem("Этот телефон подключён и кабелем, и по Wi-Fi. На другом подключении прогон уже идёт")
            if not lasting:
                self.jobs[serial] = Job(self.adb, serial, plan, diary)
                return
            lines = job.lines if job and job.after else deque(maxlen=500)
            lines.append(time.strftime("%d.%m, постоянный режим, заход ") + str(lasting["rounds"] + 1))
            self.jobs[serial] = Job(self.adb, serial, plan, diary, lines, functools.partial(steady.after, lasting))

    def end(self, serial):
        """Stops the run and the persistent mode."""
        lasting = self.diary(serial).record.get("steady")
        if lasting:
            lasting.update(on=False, note="")
            self.memory.save()
        job = self.jobs.get(serial)
        if job:
            job.stop.set()

    def go_on(self):
        """Starts the next run of the persistent mode on every phone whose time has come."""
        lasting = self.lasting()
        if not lasting:
            return
        for phone in self.devices():
            if phone["state"] != "device":
                continue
            try:
                diary = self.diary(phone["serial"])
            except Problem:
                continue
            mode = lasting.pop(self.names[phone["serial"]], None)
            if not mode or time.time() < mode["next"] or self.busy(diary):
                continue
            # The time may have come while this program was closed or the phone was away.
            mode["next"] = steady.opening(time.time(), mode["since"], mode["until"])
            if time.time() >= mode["next"]:
                try:
                    self.launch(phone["serial"], mode["plan"], diary, mode)
                except Problem:
                    pass  # another thread was first
        for name, mode in lasting.items():
            # adb forgets a phone on Wi-Fi when the connection breaks.
            if mode.get("address") and time.time() - self.called.get(name, 0) > 60:
                self.called[name] = time.time()
                try:
                    self.connect(mode["address"])
                except Problem:
                    pass

    def watch(self):
        while not self.closing.wait(3):
            try:
                self.go_on()
            except Problem:
                pass
            except Exception:
                traceback.print_exc()

    def unplug(self, serial):
        """From the cable to Wi-Fi."""
        address = self.adb.address(serial) + ":5555"
        self.adb.run("tcpip", "5555", serial=serial)
        for _ in range(8):
            time.sleep(1)
            try:
                return dict(self.connect(address), text="Телефон на Wi-Fi, кабель можно отсоединить")
            except Problem as problem:
                last = problem
        raise last

    def connect(self, address):
        output = self.adb.run("connect", place(address), timeout=20, failure="Не подключился")
        if "connected to" not in output:
            raise explain(output, "Не подключился")
        self.devices(fresh=True)
        return {"text": "Подключён " + address, "serial": address}

    def pair(self, address, code):
        if not re.fullmatch(r"\d{6}", str(code or "").strip()):
            raise Problem("Код для подключения состоит из шести цифр")
        output = self.adb.run("pair", place(address), str(code).strip(), timeout=30, failure="Не сопряглось")
        if "Successfully paired" not in output:
            raise explain(output, "Не сопряглось")
        return "Код принят. Теперь подключись по адресу с основного экрана «Отладка по Wi-Fi», порт там другой"

    def what_it_sees(self, serial):
        job = self.jobs.get(serial)
        if job and job.state == "running":
            raise Problem("Идёт прогон. Останови его, потом сохрани экран")
        reader = Reader(self.adb, serial)
        try:
            package, nodes = reader.read()
        finally:
            reader.close()
        return {"package": package, "nodes": [vars(node) for node in nodes]}

    def close(self):
        self.closing.set()
        self.tunnel.close()
        for job in list(self.jobs.values()):
            job.stop.set()
        for mirror in list(self.mirrors.values()):
            capture = mirror.capture
            if capture:
                capture.close()
        for job in list(self.jobs.values()):
            job.thread.join(3)


KEEPER = None


class Viewer:
    """One browser. Shows the present: when the network is late, frames are thrown away, not queued."""

    LATE = 1.0  # seconds a frame may be on its way
    ROOM = 160_000  # bytes let out ahead of confirmations. The rest waits here, where it can still be dropped

    def __init__(self, send):
        self.send = send
        self.queue = deque()
        self.ready = threading.Condition()
        self.closed = False
        self.need_key = True
        self.number = 0
        self.flight = deque()  # (number, when, size) of frames the browser has not confirmed
        self.gone = 0  # the last frame that left the queue
        self.away = 0  # bytes that left and are not confirmed
        self.arrived = deque()  # (when, size) of what was confirmed in the last second
        self.began = time.monotonic()
        self.jammed = None  # (when the late frame was made, bytes on their way, when it was noticed)
        self.jams = deque()
        self.picture_waits = False
        self.mirror = None
        threading.Thread(target=self._pump, daemon=True).start()

    def show(self, message):
        self._put(1, json.dumps(message, ensure_ascii=False).encode("utf-8"))

    def picture(self, data):
        with self.ready:
            # The next screenshot goes out only when the last one has left.
            if self.picture_waits:
                return
            self.picture_waits = True
        self._put(2, b"\2" + data)

    def frame(self, key, data):
        now = time.monotonic()
        with self.ready:
            if self.jammed and now - self.jammed[2] > 15:
                # Nothing is confirmed at all: the browser has lost the thread.
                self.jammed = None
                self.flight.clear()
                self.away = 0
            if self.jammed or (self.need_key and not key):
                return
            if self.flight and now - self.flight[0][1] > self.LATE:
                # What has not left yet never will. What has must arrive before anything newer is worth sending.
                self.queue = deque(item for item in self.queue if item[0] != 2)
                self.flight = deque(item for item in self.flight if item[0] <= self.gone)
                self.need_key = True
                if self.flight:
                    self.jammed = (self.flight[0][1], self.away, now)
                    return
            if self.need_key and not key:
                return
            self.need_key = False
            self.number += 1
            self.flight.append((self.number, now, len(data)))
            number = self.number
        self._put(2, (b"\1" if key else b"\0") + struct.pack(">I", number) + data)

    def confirm(self, number):
        """The browser has drawn this frame."""
        if not isinstance(number, int):
            return
        now = time.monotonic()
        with self.ready:
            while self.flight and self.flight[0][0] <= min(number, self.gone):
                size = self.flight.popleft()[2]
                self.away -= size
                self.arrived.append((now, size))
            self.ready.notify()
            if not self.jammed or self.flight:
                return
            began, size, _ = self.jammed
            self.jammed = None
            self.jams.append(now)
            while now - self.jams[0] > 15:
                self.jams.popleft()
            # One hiccup happens to any network. Two in a row, or one at once, mean the picture is too big for it.
            slow = len(self.jams) >= 2 or now - self.began < 15
            if slow:
                self.jams.clear()
        if not slow or not self.mirror.too_slow(size * 8 / (now - began)):
            self.mirror.refresh()

    def again(self):
        """The browser lost the thread and needs a frame to start from."""
        with self.ready:
            self.need_key = True
        self.mirror.refresh()

    def _put(self, kind, data):
        with self.ready:
            if len(self.queue) < 400:
                self.queue.append((kind, data))
            self.ready.notify()

    def _full(self):
        """More than half a second of this network is already on its way."""
        if not self.queue or self.queue[0][0] != 2 or self.queue[0][1][0] == 2:
            return False
        now = time.monotonic()
        while self.arrived and now - self.arrived[0][0] > 1:
            self.arrived.popleft()
        return self.away > max(self.ROOM, sum(size for _, size in self.arrived) * 0.6)

    def _pump(self):
        while True:
            with self.ready:
                while not self.closed and (not self.queue or self._full()):
                    if not self.ready.wait(20):
                        self.queue.appendleft((9, b""))
                if self.closed:
                    return
                kind, data = self.queue.popleft()
                if kind == 2 and data[0] < 2:
                    self.gone = struct.unpack(">I", data[1:5])[0]
                    self.away += len(data) - 5
            try:
                self.send(kind, data)
            except OSError:
                self.close()
                return
            if kind == 2 and data[:1] == b"\2":
                with self.ready:
                    self.picture_waits = False

    def close(self):
        with self.ready:
            self.closed = True
            self.ready.notify()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "warmup"
    sys_version = ""
    timeout = 60

    def log_message(self, *_):
        pass

    def answer(self, code, body, kind="application/json; charset=utf-8", headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("X-Robots-Tag", "noindex"),
                            ("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")) + tuple(headers):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def inside(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        except CookieError:
            return False
        return bool(cookie) and KEEPER.door.knows(cookie.value)

    def from_far(self):
        """Tunnels tell whom they speak for, a browser on this computer does not."""
        return any(self.headers.get(name) for name in ("Cf-Connecting-Ip", "X-Forwarded-For", "X-Forwarded-Host"))

    def from_here(self):
        """Requests that change something must come from our own page."""
        origin = urlparse(self.headers.get("Origin", "")).netloc.lower()
        return bool(origin) and origin in (self.headers.get("Host", "").lower(),
                                           self.headers.get("X-Forwarded-Host", "").lower())

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            with open(os.path.join(HERE, "index.html"), "rb") as file:
                self.answer(200, file.read(), "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self.answer(204, b"")
        elif not self.inside():
            self.answer(401, {"error": "Нужен ключ"})
        elif path == "/api/state":
            self.answer(200, KEEPER.state())
        elif path == "/api/screen":
            if self.from_far():
                KEEPER.tunnel.visited = time.time()
            self.watch()
        else:
            self.answer(404, {"error": "Нет такой страницы"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            size = -1
        if not 0 <= size <= 100_000:
            self.close_connection = True
            return self.answer(400, {"error": "Запрос не подходит"})
        raw = self.rfile.read(size)
        if not self.from_here():
            return self.answer(403, {"error": "Запрос с чужой страницы"})
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.answer(400, {"error": "Запрос не подходит"})
        try:
            if path == "/api/login":
                return self.login(body)
            if not self.inside():
                return self.answer(401, {"error": "Нужен ключ"})
            self.answer(200, self.do(path, body))
        except Problem as problem:
            self.answer(409, {"error": str(problem)})
        except (ConnectionError, TimeoutError):
            raise
        except Exception as problem:
            traceback.print_exc()
            self.answer(500, {"error": "Ошибка в программе: %s" % problem})

    def login(self, body):
        value = KEEPER.door.enter(str(body.get("key") or ""))
        if not value:
            return self.answer(401, {"error": "Ключ не подошёл"})
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        cookie = "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000%s" % (COOKIE, value, secure)
        self.answer(200, {"ok": True}, headers=[("Set-Cookie", cookie)])

    def do(self, path, body):
        if path == "/api/connect":
            return KEEPER.connect(body.get("address"))
        if path == "/api/pair":
            return {"text": KEEPER.pair(body.get("address"), body.get("code"))}
        if path == "/api/tunnel":
            if body.get("open"):
                mail = [str(one).strip() for one in body.get("mail") or [] if str(one).strip()]
                if any(not re.fullmatch(r"[^\s@,\-][^\s@,]*@[^\s@,]+\.[^\s@,]+", one) for one in mail):
                    raise Problem("Почта нужна в виде name@example.com")
                if mail != (KEEPER.config.get("mail") or []):
                    KEEPER.config.set("mail", mail)
                KEEPER.tunnel.open()
            else:
                KEEPER.tunnel.close()
            return {}
        if path == "/api/new-key":
            KEEPER.door.change()
            for one in list(KEEPER.sockets):
                try:
                    one.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            return {"key": KEEPER.door.key}
        serial = KEEPER.serial(body.get("serial"))
        if path == "/api/unplug":
            return KEEPER.unplug(serial)
        if path == "/api/start":
            KEEPER.begin(serial, body)
            return {}
        if path == "/api/stop":
            KEEPER.end(serial)
            return {}
        if path == "/api/forget":
            job = KEEPER.jobs.get(serial)
            if job and job.state == "running":
                raise Problem("Идёт прогон. Останови его, потом забывай")
            KEEPER.diary(serial).forget()
            KEEPER.memory.save()
            return {}
        if path == "/api/sees":
            return KEEPER.what_it_sees(serial)
        raise Problem("Нет такой команды")

    # The live screen: a WebSocket, frames down and touches up

    def watch(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if self.headers.get("Upgrade", "").lower() != "websocket" or not key or not self.from_here():
            return self.answer(400, {"error": "Запрос не подходит"})
        ask = {name: values[0] for name, values in parse_qs(urlparse(self.path).query).items()}
        try:
            mirror = KEEPER.mirror(KEEPER.serial(ask.get("serial")))
        except Problem as problem:
            return self.answer(409, {"error": str(problem)})
        self.close_connection = True
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101)
        for name, value in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", accept)):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.flush()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        lock = threading.Lock()

        def send(kind, data):
            size = len(data)
            head = bytes([0x80 | kind]) + (bytes([size]) if size < 126 else struct.pack(">BH", 126, size) if size < 65536
                                           else struct.pack(">BQ", 127, size))
            with lock:
                self.connection.sendall(head + data)

        viewer = Viewer(send)
        viewer.mirror = mirror
        KEEPER.sockets.add(self.connection)
        try:
            mirror.join(viewer, ask.get("pictures") == "1", ask.get("far") == "1")
            for message in self.messages(send):
                try:
                    event = json.loads(message)
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "shown":
                        viewer.confirm(event.get("number"))
                    elif event.get("type") == "again":
                        viewer.again()
                    elif event.get("type") == "quality":
                        mirror.choose(str(event.get("name")))
                    else:
                        mirror.act(viewer, event)
                except Problem as problem:
                    viewer.show({"type": "problem", "text": str(problem)})
                except (ValueError, TypeError, KeyError, OverflowError, struct.error):
                    viewer.show({"type": "problem", "text": "Непонятная команда"})
        except (OSError, EOFError):
            pass
        finally:
            KEEPER.sockets.discard(self.connection)
            mirror.let_go(viewer)
            mirror.leave(viewer)
            viewer.close()

    def messages(self, send):
        def take(size):
            data = self.rfile.read(size)
            if len(data) < size:
                raise EOFError
            return data
        whole = b""
        while True:
            first, second = take(2)
            size = second & 127
            if size == 126:
                size = struct.unpack(">H", take(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", take(8))[0]
            if not second & 128 or size + len(whole) > 200_000:
                return
            mask = take(4)
            data = bytes(byte ^ mask[i & 3] for i, byte in enumerate(take(size)))
            kind = first & 15
            if kind == 8:
                send(8, data[:2])
                return
            if kind == 9:
                send(10, data)
            elif kind in (0, 1, 2):
                whole += data
                if first & 128:
                    yield whole
                    whole = b""


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            traceback.print_exc()


def stay_awake():
    """A sleeping Mac is out of reach. Lets it sleep again when this program ends."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])


def main():
    global KEEPER
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    options = argparse.ArgumentParser(description="Экран Android в браузере, прогрев Instagram")
    options.add_argument("--public", action="store_true", help="сразу открыть доступ из интернета")
    options.add_argument("--port", type=int, help="порт, обычно 8770")
    options.add_argument("--host", default="127.0.0.1", help="0.0.0.0 пускает из домашней сети, но без живого видео")
    options.add_argument("--adb", help="путь к adb")
    options.add_argument("--no-browser", action="store_true", help="не открывать страницу самому")
    given = options.parse_args()
    try:
        config = Config(CONFIG)
        port = given.port or config.get("port") or 8770
        adb = Adb(find_adb(given.adb or config.get("adb")))
        KEEPER = Keeper(adb, config, port)
        server = Server((given.host, port), Handler)
        if given.public:
            KEEPER.tunnel.open()
    except Problem as problem:
        sys.exit("СТОП: %s" % problem)
    except OSError as problem:
        sys.exit("СТОП: порт %s занят или недоступен (%s). Возьми другой: --port 8771" % (port, problem))
    stay_awake()
    link = "http://127.0.0.1:%d/#key=%s" % (port, KEEPER.door.key)
    print("Страница: %s\nВ ссылке ключ от телефона. Не давай её никому.\nОстановить: Ctrl+C" % link, flush=True)
    if KEEPER.lasting():
        print("Включён постоянный режим: прогрев продолжится сам. Остановить его можно на странице", flush=True)
    threading.Thread(target=KEEPER.watch, daemon=True).start()
    if not given.no_browser:
        webbrowser.open(link)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    KEEPER.close()


if __name__ == "__main__":
    main()
