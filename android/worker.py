#!/usr/bin/env python3
"""One account on one phone, in Instagram or TikTok: the screen, the warm-up, the posts. A process of its own, with its own
port, settings, memory and Reader.

server.py starts one of these for every app it finds on a phone and one for each clone, and stops it. A worker knows the
address of its phone and of no other. It knows of the others on the phone only that the screen may be taken: there is one screen, so whoever works holds a file, and the others wait for it.
It takes one line of JSON at a time from server.py: {"serial": ..., "state": ...}. The end of input means: finish.
"""

import argparse
import functools
import json
import os
import re
import signal
import socket
import struct
import sys
import threading
import time
import traceback
from collections import deque
from urllib.parse import parse_qs, unquote, urlparse

import poster
import steady
from apps import APPS, INSTAGRAM, TIKTOK
from instagram import Hands, Run, Stopped
from phone import HERE, Adb, Mirror, Problem, Reader, explain, hold
from taste import Memory, phrases, topic_words
from tiktok import Scroll
from web import Config, Door, Handler, Server


class Job:
    """A warm-up or a post, with its log."""

    def __init__(self, adb, serial, kind, plan, diary, lines=None, after=None, user=None, screen=None, app=INSTAGRAM,
                 package=None, where=None):
        """kind is a Walker, lines is the log to go on with, after is called with the outcome, where is for Hands.

        user is the Android user of a clone, package is the name under which the app is on this phone, screen is the file that whoever works on this phone's screen holds.
        """
        self.lines = deque(maxlen=500) if lines is None else lines
        self.problem, self.after = None, after
        self.screen, self.waiting = screen, False
        self.stop = threading.Event()
        self.state = "running"
        self.result = ""
        self.reader = Reader(adb, serial)
        self.hands = Hands(adb, serial, self.reader, user, app, package, where, self.log, self.stop)
        self.run = kind(self.hands, plan, self.log, self.stop, diary)
        self.plan, self.diary = plan, diary
        self.thread = threading.Thread(target=self._work, daemon=True)
        self.thread.start()

    def log(self, line):
        self.lines.append(time.strftime("%H:%M:%S ") + line)

    def _turn(self):
        """Waits until nobody else works on this phone's screen. The file is ours until it is closed."""
        while True:
            held = hold(self.screen)
            if held:
                self.waiting = False
                return held
            if not self.waiting:
                self.waiting = True
                self.log("на экране работает другой аккаунт этого телефона, жду очереди")
            if self.stop.wait(1):
                raise Stopped

    def _alone(self):
        """Android lets only one program read the screen. Our own last reader may need a moment to go."""
        for _ in range(6):
            if not self.hands.being_read():
                return
            if self.stop.wait(1):
                raise Stopped
        raise Problem("Экран этого телефона уже читает другая программа: там идёт прогрев или выкладка. Останови её и запусти ещё раз")

    def _work(self):
        state, result, held = "failed", "", None
        try:
            self.run.start()
            if self.screen:
                held = self._turn()
            self._alone()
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
        self.waiting = False
        if held:
            held.close()
        try:
            self.run.remember()
            if self.after:
                self.after(state, result, self.problem)
            self.diary.memory.save()
        except OSError as problem:
            self.log("память не сохранилась: %s" % problem)
        self.result, self.state = result, state

    def about(self):
        return {"state": self.state, "result": self.result, "lines": list(self.lines), "waiting": self.waiting}


class Keeper:
    """Everything about the phone that lives longer than one request."""

    WHAT = {"warm": "прогрев", "post": "выкладка"}

    def __init__(self, adb, name, folder, user=None, screen=None, app=INSTAGRAM, package=None):
        self.adb, self.name, self.user, self.screen = adb, name, user, screen
        self.app, self.package = app, package or app.packages[0]
        self.walker = Scroll if app is TIKTOK else Run
        self.memory = Memory(os.path.join(folder, "memory.json"))
        self.diary = self.memory.diary(name)
        self.address, self.condition = None, "none"  # how adb calls the phone now, and the state it is in
        self.clash = False  # whether adb of another version breaks our connection
        self.view = None
        self.jobs = {}  # the last warm-up and the last post
        self.lock = threading.Lock()
        self.closing = threading.Event()
        self.sockets = set()

    def where(self):
        return self.address, self.condition, self.clash or time.time() - self.adb.clash < 600

    def moved(self, address, condition, clash=False):
        """The phone went away, came back or changed the cable for Wi-Fi."""
        with self.lock:
            self.clash = clash
            changed = address != self.address
            self.address, self.condition = address, condition
            view, self.view = self.view, None if changed else self.view
        if changed and view and view.capture:
            view.capture.close()
        if changed:
            for one in list(self.sockets):
                one.hang_up()

    @property
    def serial(self):
        if not self.address:
            raise Problem("Телефон не подключён")
        if self.condition != "device":
            raise explain("device " + self.condition, "Телефон не готов")
        return self.address

    def mirror(self):
        serial = self.serial
        with self.lock:
            if not self.view:
                self.view = Mirror(self.adb, serial)
            return self.view

    def state(self):
        return {"serial": self.address, "state": self.condition, "memory": self.diary.about(),
                "clone": self.user is not None, "busy": self.busy(),
                "app": self.app.name, "title": self.app.title, "videos": poster.stamp(),
                "steady": steady.about(self.diary.record.get("steady")), "posted": self.diary.record.get("posted", {}),
                **{kind: self.jobs[kind].about() if kind in self.jobs else None for kind in self.WHAT}}

    def plan(self, body):
        def count(name, most, least=0):
            value = body.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
                raise Problem("Число «%s» должно быть от %d до %d" % (name, least, most))
            return value
        query = str(body.get("query") or "")[:300]
        topic = topic_words(str(body.get("topic") or "")[:300]) or topic_words(query)
        plan = {"minutes": count("minutes", 120),
                **{place: count(place, 100) if place in self.app.places else 0 for place in ("feed", "reels", "search")}, "max_likes": count("max_likes", 100),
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

    def begin(self, body):
        """A warm-up, once or in the persistent mode."""
        plan, lasting = self.plan(body)
        serial = self.serial
        if (self.diary.record.get("steady") or {}).get("on"):
            raise Problem("Включён постоянный режим. Сначала останови его")
        self.free()
        if not lasting:
            self.launch("warm", self.walker, plan)
            return
        with self.memory.lock:
            lasting["address"] = serial if ":" in serial else None  # server.py calls the phone back by it
            self.diary.record["steady"] = lasting
        self.memory.save()
        self.go_on()

    def post(self, body):
        """Puts a carousel or a video out."""
        name, caption = str(body.get("name") or ""), str(body.get("caption") or "").strip()
        if len(caption) > poster.LONGEST:
            raise Problem("Подпись длиннее %d знаков, столько не примут" % poster.LONGEST)
        kind = {one["name"]: one["kind"] for one in poster.things()}.get(name)
        if not kind:
            raise Problem("Выбери, что выложить")
        self.free()
        if self.busy():
            raise Problem("На этом телефоне сейчас работает другой аккаунт: там идёт прогрев или выкладка. Дождись конца или останови")
        self.launch("post", poster.KIND_OF[self.app.name],
                    {"name": name, "kind": kind, "caption": caption, "need_vpn": bool(body.get("need_vpn"))})
        if kind == "video":
            try:
                poster.keep_caption(name, caption)  # it will be offered for the other app too
            except OSError:
                pass

    def running(self):
        return next((kind for kind, job in list(self.jobs.items()) if job.state == "running"), None)

    def free(self):
        """One phone does one thing at a time."""
        kind = self.running()
        if kind:
            raise Problem("На этом телефоне уже идёт %s. Дождись конца или останови" % self.WHAT[kind])

    def busy(self):
        """Whether somebody else is at this phone's screen."""
        for wait in (0.05, 0.05, 0):
            if not self.screen or self.running():
                return False
            held = hold(self.screen)
            if held:
                held.close()
                return False
            time.sleep(wait)  # it may be just another look like this one
        return True

    def show(self):
        """Brings this app to the screen for the person."""
        serial = self.serial
        self.free()
        if self.busy():
            raise Problem("Экран занят: на этом телефоне работает другой аккаунт")
        Hands(self.adb, serial, None, self.user, self.app, self.package).open()

    def launch(self, kind, walker, plan, lasting=None):
        serial = self.serial
        ours = {"user": self.user, "screen": self.screen, "app": self.app, "package": self.package, "where": self.where}
        with self.lock:
            self.free()
            job = self.jobs.get(kind)
            if not lasting:
                self.jobs[kind] = Job(self.adb, serial, walker, plan, self.diary, **ours)
                return
            lines = job.lines if job and job.after else deque(maxlen=500)
            lines.append(time.strftime("%d.%m, постоянный режим, заход ") + str(lasting["rounds"] + 1))
            self.jobs[kind] = Job(self.adb, serial, walker, plan, self.diary, lines, functools.partial(steady.after, lasting), **ours)

    def end(self, kind):
        """Stops the post, or the warm-up together with the persistent mode."""
        lasting = self.diary.record.get("steady")
        if kind == "warm" and lasting:
            lasting.update(on=False, note="")
            self.memory.save()
        if kind in self.jobs:
            self.jobs[kind].stop.set()

    def go_on(self):
        """Starts the next run of the persistent mode when its time has come."""
        mode = self.diary.record.get("steady")
        if not mode or not mode["on"] or self.condition != "device" or time.time() < mode["next"] or self.running():
            return
        # The time may have come while this program was closed or the phone was away.
        mode["next"] = steady.opening(time.time(), mode["since"], mode["until"])
        if time.time() >= mode["next"] and not self.busy():
            try:
                self.launch("warm", self.walker, mode["plan"], mode)
            except Problem:
                pass  # another thread was first, or the phone has just gone

    def watch(self):
        while not self.closing.wait(2):
            try:
                self.go_on()
            except Exception:
                traceback.print_exc()

    def what_it_sees(self):
        serial = self.serial
        kind = self.running()
        if kind:
            raise Problem("Сейчас идёт %s. Останови, потом сохрани экран" % self.WHAT[kind])
        if self.busy():
            raise Problem("Экран занят: на этом телефоне работает другой аккаунт")
        reader = Reader(self.adb, serial)
        try:
            package, nodes = reader.read()
        finally:
            reader.close()
        return {"package": package, "nodes": [vars(node) for node in nodes]}

    def close(self):
        self.closing.set()
        for job in list(self.jobs.values()):
            job.stop.set()
        if self.view and self.view.capture:
            self.view.capture.close()
        for job in list(self.jobs.values()):
            job.thread.join(3)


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


class Desk(Handler):
    """What server.py passes on from the browser."""

    cookie = "phone"
    framed = "'self'"
    keeper = None

    def do_GET(self):
        path = urlparse(self.path).path
        if not self.inside():
            return self.answer(401, {"error": "Нужен ключ"})
        try:
            if path == "/":
                self.page(os.path.join(HERE, "phone.html"))
            elif path == "/api/state":
                self.answer(200, self.keeper.state())
            elif path == "/api/things":
                self.answer(200, {"things": poster.things()})
            elif path.startswith("/video/"):
                self.video(unquote(path[7:]))
            elif re.fullmatch(r"/slide/[a-z0-9-]+/\d\d\.png", path):
                self.slide(path)
            elif path == "/api/screen":
                self.watch()
            else:
                self.answer(404, {"error": "Нет такой страницы"})
        except Problem as problem:
            self.answer(409, {"error": str(problem)})

    def slide(self, path):
        try:
            with open(os.path.join(poster.PROMO, "out", *path.split("/")[2:]), "rb") as file:
                self.answer(200, file.read(), "image/png")
        except OSError:
            self.answer(404, {"error": "Такого слайда нет"})

    def video(self, name):
        """A video for the page. Browsers ask for it in parts."""
        found = next((one for one in poster.videos() if one["name"] == name), None)
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if not found:
            return self.answer(404, {"error": "Такого видео нет"})
        size = found["size"]
        first, last = 0, size - 1
        if asked and asked[1]:
            first, last = int(asked[1]), min(int(asked[2] or last), last)
        elif asked and asked[2]:
            first = max(0, size - int(asked[2]))
        if first > last:
            return self.answer(416, b"", headers=[("Content-Range", "bytes */%d" % size)])
        with open(os.path.join(poster.VIDEOS, name), "rb") as file:
            file.seek(first)
            self.send_response(206 if asked else 200)
            for title, value in (("Content-Type", poster.KINDS[os.path.splitext(name)[1].lower()]), ("Accept-Ranges", "bytes"),
                                 ("Content-Length", str(last - first + 1)), ("Cache-Control", "no-store"),
                                 ("X-Content-Type-Options", "nosniff")) + ((("Content-Range", "bytes %d-%d/%d" % (first, last, size)),) if asked else ()):
                self.send_header(title, value)
            self.end_headers()
            left = last - first + 1
            while left:
                data = file.read(min(left, 1 << 18))
                if not data:
                    self.close_connection = True
                    return
                self.wfile.write(data)
                left -= len(data)

    def raw(self, path):
        return path == "/api/video"

    def take(self, data):
        ask = {name: values[0] for name, values in parse_qs(urlparse(self.path).query).items()}
        try:
            at, size = int(ask["at"]), int(ask["size"])
            whole = poster.take(ask["ticket"], ask["name"], at, size, data)
        except (KeyError, ValueError):
            raise Problem("Запрос не подходит")
        return {"name": whole, "things": poster.things()} if whole else {"name": None}

    def do(self, path, body):
        keeper = self.keeper
        if self.raw(path):
            return self.take(body)
        if path == "/api/start":
            keeper.begin(body)
        elif path == "/api/post":
            keeper.post(body)
        elif path == "/api/stop":
            keeper.end("post" if body.get("what") == "post" else "warm")
        elif path == "/api/draw":
            poster.slides_of(str(body.get("name") or ""))
            return {"things": poster.things()}
        elif path == "/api/forget":
            if keeper.running() == "warm":
                raise Problem("Идёт прогрев. Останови его, потом забывай")
            keeper.diary.forget()
            keeper.memory.save()
        elif path == "/api/open":
            keeper.show()
        elif path == "/api/sees":
            return keeper.what_it_sees()
        else:
            raise Problem("Нет такой команды")
        return {}

    def hang_up(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def watch(self):
        """The live screen: a WebSocket, frames down and touches up."""
        key = self.wants_socket()
        if not key:
            return self.answer(400, {"error": "Запрос не подходит"})
        ask = {name: values[0] for name, values in parse_qs(urlparse(self.path).query).items()}
        mirror = self.keeper.mirror()
        send = self.open_socket(key)
        viewer = Viewer(send)
        viewer.mirror = mirror
        self.keeper.sockets.add(self)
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
            self.keeper.sockets.discard(self)
            mirror.let_go(viewer)
            mirror.leave(viewer)
            viewer.close()


def listen(config, first):
    """The port of the last time when it is free, so that the two phones keep theirs."""
    ports = [config.get("port")] if config.get("port") else []
    for port in ports + list(range(first, first + 50)):
        try:
            server = Server(("127.0.0.1", port), Desk)
        except (OSError, OverflowError, TypeError):
            continue
        if port != config.get("port"):
            config.set("port", port)
        return server
    raise Problem("Нет свободного порта рядом с %d" % first)


def main():
    options = argparse.ArgumentParser(description="Один аккаунт на одном телефоне. Запускает server.py")
    options.add_argument("folder", help="папка этого аккаунта")
    options.add_argument("--adb", required=True)
    options.add_argument("--port", type=int, required=True, help="с какого порта искать свободный")
    options.add_argument("--screen", help="файл, который держит тот, кто сейчас работает на экране телефона")
    options.add_argument("--user", type=int, help="номер профиля Android, если это клон")
    options.add_argument("--app", choices=list(APPS), default="instagram")
    options.add_argument("--package", help="под каким именем приложение стоит на телефоне")
    given = options.parse_args()
    # Ctrl+C reaches every process of the terminal, but it is server.py who decides here.
    for name in ("SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    say, sys.stdout = sys.stdout, sys.stderr
    try:
        lock = hold(os.path.join(given.folder, "lock"))
        if not lock:
            raise Problem("Этим телефоном уже управляет другая копия программы. Закрой её")
        config = Config(os.path.join(given.folder, "config.json"))
        keeper = Keeper(Adb(given.adb), os.path.basename(os.path.abspath(given.folder)), given.folder, given.user, given.screen,
                        APPS[given.app], given.package)
        Desk.keeper, Desk.door = keeper, Door(config)
        server = listen(config, given.port)
    except Problem as problem:
        print(json.dumps({"problem": str(problem)}), file=say, flush=True)
        sys.exit(1)
    print(json.dumps({"port": server.server_address[1], "pass": Desk.door.pass_for(Desk.door.key)}), file=say, flush=True)

    def orders():
        for line in sys.stdin:
            try:
                order = json.loads(line)
                keeper.moved(order.get("serial"), str(order.get("state")), bool(order.get("clash")))
            except (ValueError, AttributeError):
                continue
        server.shutdown()

    threading.Thread(target=orders, daemon=True).start()
    threading.Thread(target=keeper.watch, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    server.serve_forever()
    keeper.close()


if __name__ == "__main__":
    main()
