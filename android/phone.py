"""The phone side: adb, the live screen, touches and what is written on the screen.

The screen comes from scrcpy's server (vendor/), which this file starts and talks to directly.
Its wire format is internal and changes with versions, so the version is pinned.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ElementTree
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
SCRCPY_VERSION = "5.0.1"
SCRCPY = os.path.join(HERE, "vendor", "scrcpy-server-v" + SCRCPY_VERSION)
READER = os.path.join(HERE, "reader", "reader.jar")
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

# name: longest side in pixels, bits per second, frames per second
QUALITY = {
    "max": (0, 12_000_000, 60),
    "high": (1600, 6_000_000, 60),
    "medium": (1280, 3_000_000, 30),
    "low": (800, 1_000_000, 24),
    "tiny": (560, 400_000, 15),
}
# What "auto" steps through while the connection cannot keep up.
AUTO = ["high", "medium", "low", "tiny"]

KEYS = {
    "home": 3, "back": 4, "up": 19, "down": 20, "left": 21, "right": 22, "volume_up": 24, "volume_down": 25,
    "power": 26, "tab": 61, "enter": 66, "backspace": 67, "page_up": 92, "page_down": 93, "delete": 112,
    "move_home": 122, "move_end": 123, "recent": 187, "wake": 224,
}


class Problem(Exception):
    """A reason written for the person."""

    def __init__(self, text, retry=False, unsent=False, lost=False):
        super().__init__(text)
        self.retry = retry
        self.lost = lost  # the connection is gone, the phone may come back
        self.unsent = unsent  # the phone has surely not done what was asked


with open(os.path.join(HERE, "errors.json"), encoding="utf-8") as file:
    ERRORS = json.load(file)


def explain(output, otherwise):
    for entry in ERRORS:
        if any(piece.lower() in output.lower() for piece in entry["match"]):
            return Problem(entry["text"], entry["retry"], entry.get("unsent", False), entry.get("lost", False))
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return Problem(otherwise + (": " + lines[-1][:200] if lines else ""), True)


def find_adb(given=None):
    name = "adb.exe" if os.name == "nt" else "adb"
    home = os.path.expanduser("~")
    places = [given, os.environ.get("ADB"), shutil.which("adb")]
    for sdk in (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
                os.path.join(home, "Library", "Android", "sdk"), os.path.join(home, "Android", "Sdk"),
                os.path.join(os.environ.get("LOCALAPPDATA", home), "Android", "Sdk")):
        if sdk:
            places.append(os.path.join(sdk, "platform-tools", name))
    places += [os.path.join(HERE, "platform-tools", name), "/opt/homebrew/bin/adb", "/usr/local/bin/adb"]
    for place in places:
        if place and os.path.isfile(place) and os.access(place, os.X_OK):
            return place
    how = {"darwin": "brew install android-platform-tools", "win32": "winget install Google.PlatformTools"}
    raise Problem("Не нашёл adb. Поставь его: " + how.get(sys.platform, "sudo apt install adb")
                  + ". Или укажи путь ключом --adb")


def own_key():
    """The fingerprint of this computer's key, the way Android shows it when it asks about debugging."""
    try:
        with open(os.path.join(os.path.expanduser("~"), ".android", "adbkey.pub"), "rb") as file:
            digest = hashlib.md5(base64.b64decode(file.read().split()[0])).hexdigest().upper()
    except (OSError, ValueError, IndexError):
        return ""
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))


class Adb:
    def __init__(self, path):
        self.path = path
        self.clash = 0  # when adb of another version was last found in the place of ours

    def start(self, *words, serial=None, **options):
        return subprocess.Popen([self.path] + (["-s", serial] if serial else []) + list(words), **QUIET, **options)

    def raw(self, *words, serial=None, timeout=15, failure="adb не сработал"):
        try:
            done = subprocess.run([self.path] + (["-s", serial] if serial else []) + list(words),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=timeout, **QUIET)
        except subprocess.TimeoutExpired:
            raise Problem("Телефон не ответил за %d с" % timeout, True, lost=True)
        except OSError as problem:
            raise Problem("adb не запускается: %s" % problem)
        if b"doesn't match this client" in done.stderr:
            self.clash = time.time()
        if done.returncode:
            raise explain((done.stdout[-4000:] + b"\n" + done.stderr[-4000:]).decode("utf-8", "replace"), failure)
        return done.stdout

    def run(self, *words, **options):
        return self.raw(*words, **options).decode("utf-8", "replace")

    def shell(self, serial, *words, **options):
        """The phone's shell gets one line, so every word is quoted for it."""
        return self.run("shell", " ".join(shlex.quote(str(word)) for word in words), serial=serial, **options)

    def devices(self):
        found = []
        for line in self.run("devices", "-l").splitlines()[1:]:
            # The state can be two words ("no permissions"), the details are always name:value.
            seen = re.match(r"(\S+)\s+(.*?)(?:\s+(?:usb|product|model|device|transport_id):.*)?$", line.strip())
            if not seen or line.startswith("*"):
                continue
            model = re.search(r"\bmodel:(\S+)", line)
            found.append({"serial": seen[1], "state": re.split(r"[;(]", seen[2])[0].strip(),
                          "name": model[1].replace("_", " ") if model else seen[1],
                          "wireless": ":" in seen[1] or "_adb-tls" in seen[1]})
        return found

    def identity(self, serial):
        """(serial number, name of the phone's own folder). adb calls the same phone differently by cable and by Wi-Fi.

        Cheap phones may have one serial number for all, so the name has a part of Android's own number too.
        """
        number = self.shell(serial, "getprop", "ro.serialno").strip() or serial
        own = self.shell(serial, "settings", "get", "secure", "android_id").strip()
        name = re.sub(r"[^A-Za-z0-9]", "_", number)[:40]
        if re.fullmatch(r"[0-9a-f]{8,16}", own):
            name += "-" + hashlib.sha1(own.encode("ascii")).hexdigest()[:6]
        return number, name

    def apps(self, serial):
        """{Android user: (title, packages)}: None for the main one, the others are where copies of apps live.

        The phone's own app cloner and a work profile keep a copy in a user that belongs to the main one and shares its
        screen. A user for another person has a screen of its own and does not count.
        """
        def packages(user):
            lines = self.shell(serial, "pm", "list", "packages", "--user", user, timeout=8).splitlines()
            return {line.strip()[8:] for line in lines if line.startswith("package:")}
        main = self.shell(serial, "am", "get-current-user", timeout=5).strip()
        found = {None: ("", packages(main))}
        titles = []
        users = re.findall(r"UserInfo\{(\d+):.*:([0-9a-fA-F]+)\}\s+running", self.shell(serial, "pm", "list", "users", timeout=5))
        for user, flags in users:
            work = bool(int(flags, 16) & 0x20)
            if user == main or not (work or int(flags, 16) & 0x1000 or user == "999"):
                continue
            try:
                has = packages(user)
            except Problem:
                continue  # a locked folder, or a phone that keeps its clones to itself
            title = "рабочий профиль" if work and user != "999" else "клон"
            found[int(user)] = (title + " " + user if title in titles else title, has)
            titles.append(title)
        return found

    def outages(self, serial, seconds):
        """How many times power by the cable went away lately, by the phone's own log. None when the log does not tell.

        Android writes [status, health, present, plugged, technology] whenever one of them changes, plugged is 0
        without power.
        """
        try:
            now = float(self.shell(serial, "date", "+%s", timeout=5))
            log = self.shell(serial, "logcat", "-d", "-b", "events", "-v", "epoch", "-s", "battery_status", timeout=10)
        except (Problem, ValueError):
            return None
        seen = [(float(when), plugged != "0") for when, plugged in
                re.findall(r"^\s*(\d+\.\d+)\s.*battery_status\s*: \[\d+,\d+,\w+,(\d+),", log, re.M)]
        lost, power = 0, True
        for when, plugged in seen:
            lost += power and not plugged and when > now - seconds
            power = plugged
        # Nothing at all may mean that the log is closed or already overwritten.
        return lost if lost or any(when <= now - seconds for when, _ in seen) else None

    def address(self, serial):
        """The phone's address in the local network, not the one of a VPN on it."""
        lines = self.shell(serial, "ip", "-o", "-4", "addr", "show", "up")
        for name in ("wlan", "ap", "swlan", "eth", "rndis"):
            seen = re.search(r"\b%s\d*\s+inet (\d+\.\d+\.\d+\.\d+)" % name, lines)
            if seen:
                return seen[1]
        raise Problem("Телефон не в Wi-Fi. Подключи его к той же сети, что и компьютер")


def hold(path):
    """Takes a file for this program alone, or returns None when another one has it.

    The system lets it go when the program ends, however it ends.
    """
    file = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        file.close()
        return None
    return file


def place(value):
    """host or host:port, nothing that adb could take for an option."""
    value = str(value or "").strip()
    if not re.fullmatch(r"(\[[0-9a-fA-F:]+\]|[A-Za-z0-9][A-Za-z0-9.-]*):\d{1,5}", value):
        raise Problem("Адрес нужен в виде 192.168.1.5:37123")
    return value


# Messages for scrcpy's control socket.

def key_message(action, code):
    return struct.pack(">BBiii", 0, action, code, 0, 0)


def text_message(text):
    data = text.encode("utf-8")
    return struct.pack(">Bi", 1, len(data)) + data


def touch_message(action, pointer, x, y, size):
    down = action != 1
    return struct.pack(">BBqiiHHHii", 2, action, pointer, x, y, size[0], size[1], 0xFFFF if down else 0, 0, 0)


def scroll_message(x, y, size, across, along):
    def fixed(value):
        return max(-0x8000, min(0x7FFF, int(value / 16 * 0x8000)))
    return struct.pack(">BiiHHhhi", 3, x, y, size[0], size[1], fixed(across), fixed(along), 0)


def paste_message(text):
    data = text.encode("utf-8")
    return struct.pack(">BqBi", 9, 0, 1, len(data)) + data


GET_CLIPBOARD = b"\x08\x00"
SCREEN_OFF, SCREEN_ON = b"\x0a\x00", b"\x0a\x01"
ROTATE, NOTIFICATIONS, REFRESH = b"\x0b", b"\x05", b"\x11"


def text_messages(text):
    """Plain characters are typed as keys. The rest has no keys on Android, so it is pasted."""
    if all(" " <= char <= "~" for char in text):
        return [text_message(text[i:i + 300]) for i in range(0, len(text), 300)]
    return [paste_message(text)]


def codec_name(config):
    """avc1.PPCCLL for the browser's decoder, from the first parameter set in the stream."""
    at = 0
    while True:
        at = config.find(b"\0\0\1", at)
        if at < 0 or at + 7 > len(config):
            raise Problem("Телефон прислал видео в незнакомом виде", True)
        if config[at + 3] & 0x1F == 7:
            return "avc1." + config[at + 4:at + 7].hex()
        at += 3


def read_exactly(source, size):
    parts = []
    while size:
        part = source.recv(min(size, 1 << 16))
        if not part:
            raise EOFError
        parts.append(part)
        size -= len(part)
    return b"".join(parts)


class Capture:
    """One run of scrcpy's server on the phone."""

    def __init__(self, adb, serial, quality):
        self.size = None
        self.codec = None
        self.output = deque(maxlen=40)
        self.lock = threading.Lock()
        self.video = self.control = None
        self.failure = ""
        name = "%08x" % secrets.randbits(31)
        side, rate, frames = QUALITY[quality]
        remote = "/data/local/tmp/warmup-mirror.jar"
        adb.run("push", SCRCPY, remote, serial=serial, timeout=60, failure="Не смог передать программу на телефон")
        port = int(adb.run("forward", "tcp:0", "localabstract:scrcpy_" + name, serial=serial).strip() or 0)
        self.process = adb.start(
            "shell", "CLASSPATH=" + remote, "app_process", "/", "com.genymobile.scrcpy.Server", SCRCPY_VERSION,
            "scid=" + name, "log_level=info", "audio=false", "tunnel_forward=true", "clipboard_autosync=false",
            "stay_awake=true", "keep_active=true", "max_size=%d" % side, "video_bit_rate=%d" % rate,
            "max_fps=%d" % frames,
            serial=serial, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.talk = threading.Thread(target=self._listen, daemon=True)
        self.talk.start()
        try:
            self.video = self._reach(port)
            self.control = socket.create_connection(("127.0.0.1", port), 10)
            for one in (self.video, self.control):
                one.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.name = read_exactly(self.video, 64).rstrip(b"\0").decode("utf-8", "replace")
            head = read_exactly(self.video, 4)
            if head != b"h264":
                raise EOFError
        except (OSError, EOFError):
            raise self.reason()
        finally:
            # Connections that are already open survive this.
            try:
                adb.run("forward", "--remove", "tcp:%d" % port, serial=serial)
            except Problem:
                pass
            if self.video is None or self.control is None:
                self.close()
        self.video.settimeout(None)
        self.control.settimeout(None)

    def _listen(self):
        for line in self.process.stdout:
            self.output.append(line.decode("utf-8", "replace").rstrip())

    def _reach(self, port):
        """adb accepts the connection before the phone listens, so only a received byte proves it."""
        limit = time.time() + 15
        while time.time() < limit and self.process.poll() is None:
            one = socket.create_connection(("127.0.0.1", port), 10)
            try:
                if one.recv(1):
                    return one
            except OSError:
                pass
            one.close()
            time.sleep(0.1)
        raise EOFError

    def reason(self):
        self.close()
        self.talk.join(2)
        lines = [line for line in self.output if not re.match(r"\s+at |\[server\] INFO", line)]
        return explain("\n".join(lines), "Экран не запустился")

    def packets(self):
        """Yields (new session or None, is a key frame, data). Config goes in front of its key frame."""
        config = b""
        try:
            while True:
                head = read_exactly(self.video, 12)
                flags = head[0]
                if flags & 0x80:
                    size = struct.unpack(">ii", head[4:])
                    self.size = size
                    config = b""
                    continue
                data = read_exactly(self.video, struct.unpack(">i", head[8:])[0])
                if flags & 0x40:
                    config = data
                    self.codec = codec_name(data)
                    continue
                key = bool(flags & 0x20)
                yield key, (config + data if key else data)
        except (OSError, EOFError):
            return

    def send(self, message):
        try:
            with self.lock:
                self.control.sendall(message)
        except OSError:
            raise Problem("Связь с телефоном оборвалась", True)

    def answers(self):
        """Clipboard texts the phone sends back."""
        try:
            while True:
                kind = read_exactly(self.control, 1)[0]
                if kind == 0:
                    yield read_exactly(self.control, struct.unpack(">i", read_exactly(self.control, 4))[0]).decode("utf-8", "replace")
                elif kind == 1:
                    read_exactly(self.control, 8)
                else:
                    read_exactly(self.control, struct.unpack(">HH", read_exactly(self.control, 4))[1])
        except (OSError, EOFError):
            return

    def close(self):
        for one in (self.video, self.control):
            if one:
                try:
                    one.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                one.close()
        # The server notices the closed sockets and puts the phone's settings back by itself.
        try:
            self.process.wait(2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class Mirror:
    """The screen of one phone: one capture, any number of viewers, touches from all of them.

    A viewer has show(message), frame(key, data) and picture(data).
    The capture runs only while somebody watches.
    """

    def __init__(self, adb, serial):
        self.adb = adb
        self.serial = serial
        self.viewers = {}  # viewer: wants pictures instead of video
        self.quality = "auto"
        self.step = 0
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.capture = None
        self.session = 0
        self.about = None
        self.status = {"type": "status", "state": "off"}
        self.video_worker = self.picture_worker = None
        self.no_video = False
        self.refreshed = 0
        self.picture_size = None
        self.hands = deque()
        self.hands_worker = None
        self.held = {}

    # Viewers

    def join(self, viewer, pictures, far):
        with self.lock:
            if not self.viewers:
                # Over the internet a smaller first picture comes at once, a big one may take seconds.
                self.step = 1 if far else 0
                self.no_video = False
            self.viewers[viewer] = pictures or self.no_video
            viewer.show(self.status)
            if not self.viewers[viewer] and self.about:
                viewer.show(self.about)
            self._keep_working()
        self.refresh()

    def leave(self, viewer):
        with self.lock:
            self.viewers.pop(viewer, None)
        self.wake.set()
        # A still screen sends nothing for minutes, so the capture cannot be left to notice this itself.
        rest = threading.Timer(10, self._rest)
        rest.daemon = True
        rest.start()

    def _rest(self):
        if not self.watching(False):
            self._restart()

    def watching(self, pictures):
        with self.lock:
            return [viewer for viewer, wants in self.viewers.items() if wants == pictures]

    def _keep_working(self):
        if self.watching(False) and not (self.video_worker and self.video_worker.is_alive()):
            self.video_worker = threading.Thread(target=self._video, daemon=True)
            self.video_worker.start()
        if self.watching(True) and not (self.picture_worker and self.picture_worker.is_alive()):
            self.picture_worker = threading.Thread(target=self._pictures, daemon=True)
            self.picture_worker.start()

    def _say(self, state, text=""):
        with self.lock:
            self.status = {"type": "status", "state": state, "text": text, "quality": self.current()}
            viewers = list(self.viewers)
        for viewer in viewers:
            viewer.show(self.status)

    # Quality

    def current(self):
        return AUTO[self.step] if self.quality == "auto" else self.quality

    def choose(self, quality):
        if quality != "auto" and quality not in QUALITY:
            return
        with self.lock:
            self.quality = quality
            self.step = min(self.step, 1)
        self._restart()

    def too_slow(self, speed):
        """The network carries this many bits a second. Takes the picture that fits, False if there is no smaller."""
        with self.lock:
            if self.quality != "auto" or self.step + 1 >= len(AUTO):
                return False
            smaller = range(self.step + 1, len(AUTO))
            self.step = next((step for step in smaller if QUALITY[AUTO[step]][1] * 1.15 < speed), smaller[-1])
        self._restart()
        return True

    def _restart(self):
        capture = self.capture
        if capture:
            capture.close()

    def refresh(self):
        """Asks for a key frame: a new viewer, or one that skipped frames, cannot start without it."""
        capture = self.capture
        with self.lock:
            if not capture or time.time() - self.refreshed < 0.7:
                return
            self.refreshed = time.time()
        try:
            capture.send(REFRESH)
        except Problem:
            pass

    # Video

    def _video(self):
        fails = 0
        while True:
            with self.lock:
                if not self.watching(False):
                    self.video_worker = None
                    self._say("off")
                    return
            began = None
            try:
                self._say("starting")
                capture = Capture(self.adb, self.serial, self.current())
                threading.Thread(target=self._clipboard, args=(capture,), daemon=True).start()
                self.capture = capture
                began = self._stream(capture)
                problem = Problem("Связь с телефоном оборвалась", True) if began else capture.reason()
            except Problem as caught:
                problem = caught
            finally:
                capture, self.capture = self.capture, None
                if capture:
                    capture.close()
                with self.lock:
                    self.about = None
                    self.held.clear()
            if not self.watching(False):
                continue
            if began and time.time() - began > 5:
                fails = 0
                continue
            fails += 1
            if fails >= 3 and problem.retry and self._answers():
                # The phone is there, only its video encoder is not. Plain screenshots still work.
                with self.lock:
                    self.no_video = True
                    self.viewers = {viewer: True for viewer in self.viewers}
                    self._keep_working()
                continue
            self._say("waiting", str(problem))
            self.wake.clear()
            self.wake.wait(min(2 ** fails, 15))

    def _answers(self):
        try:
            return self.adb.shell(self.serial, "echo", "here").strip() == "here"
        except Problem:
            return False

    def _stream(self, capture):
        """Returns when the first frame came, or None if none did."""
        began = None
        shown = None
        for key, data in capture.packets():
            if began is None:
                began = time.time()
                self._say("live")
            viewers = self.watching(False)
            if (capture.size, capture.codec) != shown and capture.codec:
                shown = (capture.size, capture.codec)
                with self.lock:
                    self.session += 1
                    self.about = {"type": "video", "session": self.session, "codec": capture.codec,
                                  "width": capture.size[0], "height": capture.size[1], "name": capture.name}
                for viewer in viewers:
                    viewer.show(self.about)
            for viewer in viewers:
                viewer.frame(key, data)
        return began

    def _clipboard(self, capture):
        for text in capture.answers():
            with self.lock:
                viewers = list(self.viewers)
            for viewer in viewers:
                viewer.show({"type": "clipboard", "text": text})

    # Screenshots, for browsers and phones that cannot do video

    def _pictures(self):
        while True:
            with self.lock:
                if not self.watching(True):
                    self.picture_worker = None
                    return
            try:
                data = self.adb.raw("exec-out", "screencap", "-p", serial=self.serial, timeout=20,
                                    failure="Не смог снять экран")
                if data[:8] != b"\x89PNG\r\n\x1a\n":
                    raise explain(data[:2000].decode("utf-8", "replace"), "Телефон не отдал снимок экрана")
                self.picture_size = struct.unpack(">II", data[16:24])
                if self.status["state"] != "pictures" and not self.capture:
                    self._say("pictures")
                for viewer in self.watching(True):
                    viewer.picture(data)
                time.sleep(0.15)
            except Problem as problem:
                self._say("waiting", str(problem))
                time.sleep(3)

    # Hands

    def act(self, viewer, event):
        """One thing done by the person in the browser."""
        kind = event.get("type")
        capture = self.capture
        if kind == "touch":
            self._touch(viewer, event, capture)
            return
        messages = []
        words = None
        if kind == "key" and event.get("name") in KEYS:
            code = KEYS[event["name"]]
            messages = [key_message(0, code), key_message(1, code)]
            words = ["input", "keyevent", code]
        elif kind == "text" and event.get("text"):
            text = str(event["text"])[:20000]
            messages = text_messages(text)
            if not capture and not all(" " <= char <= "~" for char in text):
                raise Problem("Без живого видео набираются только латиница и цифры")
            words = ["input", "text", text.replace(" ", "%s")]
        elif kind == "scroll" and capture and capture.size:
            x, y = self._point(event, capture.size)
            messages = [scroll_message(x, y, capture.size, number(event, "dx", -16, 16), number(event, "dy", -16, 16))]
        elif kind == "screen":
            messages = [SCREEN_ON if event.get("on") else SCREEN_OFF]
        elif kind == "rotate":
            messages = [ROTATE]
        elif kind == "notifications":
            messages = [NOTIFICATIONS]
            words = ["cmd", "statusbar", "expand-notifications"]
        elif kind == "clipboard":
            messages = [GET_CLIPBOARD]
        if capture:
            for message in messages:
                capture.send(message)
        elif words:
            self._by_hand(words)
        elif messages:
            raise Problem("Это работает только при живом видео")

    @staticmethod
    def _point(event, size):
        return (min(size[0] - 1, int(number(event, "x", 0, 1) * size[0])),
                min(size[1] - 1, int(number(event, "y", 0, 1) * size[1])))

    def _touch(self, viewer, event, capture):
        action = event.get("action")
        if action not in (0, 1, 2):
            return
        finger = (viewer, int(number(event, "id", 0, 2 ** 31)))
        if not capture:
            self._slow_touch(finger, action, event)
            return
        with self.lock:
            size = capture.size
            if not size or (action != 0 and finger not in self.held):
                return
            # After a turn of the phone the old coordinates mean nothing, but a finger must still go up.
            if event.get("session") != self.session and action != 1:
                return
            if action == 0:
                taken = {number for number, _ in self.held.values()}
                slot = next(slot for slot in range(len(taken) + 1) if slot not in taken)
            else:
                slot = self.held[finger][0]
            x, y = self._point(event, size)
            if action == 1:
                del self.held[finger]
            else:
                self.held[finger] = (slot, (event["x"], event["y"]))
        capture.send(touch_message(action, slot, x, y, size))

    def let_go(self, viewer):
        """A closed tab must not leave a finger pressed on the phone."""
        with self.lock:
            left = [(finger[1], spot) for finger, (_, spot) in self.held.items() if finger[0] is viewer]
            if not self.capture:
                # Nothing was sent to the phone yet, so there is nothing to lift.
                for finger, _ in left:
                    del self.held[(viewer, finger)]
                return
        for finger, spot in left:
            try:
                self.act(viewer, {"type": "touch", "action": 1, "id": finger, "x": spot[0], "y": spot[1]})
            except Problem:
                return

    def _slow_touch(self, finger, action, event):
        """Without the control socket a gesture is sent whole, once the finger is up."""
        size = self.picture_size
        if not size:
            return
        spot = self._point(event, size)
        if action == 0:
            self.held[finger] = (time.time(), spot)
        elif action == 1 and finger in self.held:
            began, start = self.held.pop(finger)
            long = int((time.time() - began) * 1000)
            moved = max(abs(spot[0] - start[0]), abs(spot[1] - start[1])) > size[0] * 0.02
            if moved or long > 450:
                self._by_hand(["input", "swipe", *start, *spot, max(80, min(long, 3000))])
            else:
                self._by_hand(["input", "tap", *spot])

    def _by_hand(self, words):
        with self.lock:
            if len(self.hands) >= 20:
                return
            self.hands.append(words)
            if self.hands_worker and self.hands_worker.is_alive():
                return
            self.hands_worker = threading.Thread(target=self._press, daemon=True)
            self.hands_worker.start()

    def _press(self):
        while True:
            with self.lock:
                if not self.hands:
                    self.hands_worker = None
                    return
                words = self.hands.popleft()
            try:
                self.adb.shell(self.serial, *words)
            except Problem as problem:
                with self.lock:
                    viewers = list(self.viewers)
                for viewer in viewers:
                    viewer.show({"type": "problem", "text": str(problem)})


def number(event, name, least, most):
    value = event.get(name, 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise Problem("Непонятное нажатие")
    return max(least, min(most, value))


# What is written on the screen

class Node:
    def __init__(self, id="", text="", desc="", box=(0, 0, 0, 0), click=False, on=False, edit=False, focus=False, **_):
        self.id, self.text, self.desc = id, text, desc
        self.left, self.top, self.right, self.bottom = box
        self.click, self.on, self.edit, self.focus = click, on, edit, focus

    @property
    def middle(self):
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    @property
    def words(self):
        """What it says, to compare with: lower case, single spaces."""
        return [plain(value) for value in (self.text, self.desc) if value]


def plain(text):
    return " ".join(text.lower().replace("ё", "е").replace("’", "'").replace("\u00a0", " ").split())


class Reader:
    """Reads texts and buttons with their places. See reader/Reader.java."""

    def __init__(self, adb, serial):
        self.adb = adb
        self.serial = serial
        self.process = None
        self.lines = None
        self.simple = False

    def _open(self):
        remote = "/data/local/tmp/warmup-reader.jar"
        self.adb.run("push", READER, remote, serial=self.serial, timeout=60,
                     failure="Не смог передать программу на телефон")
        self.process = self.adb.start("shell", "CLASSPATH=" + remote, "app_process", "/", "Reader", serial=self.serial,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.lines = deque()
        self.arrived = threading.Condition()
        threading.Thread(target=self._listen, args=(self.process, self.lines), daemon=True).start()
        self._answer(20)

    def _listen(self, process, lines):
        for line in process.stdout:
            with self.arrived:
                lines.append(line.decode("utf-8", "replace"))
                self.arrived.notify()
        with self.arrived:
            lines.append(None)
            self.arrived.notify()

    def _answer(self, timeout):
        limit = time.time() + timeout
        noise = []
        while True:
            with self.arrived:
                while not self.lines:
                    if not self.arrived.wait(max(0, limit - time.time())):
                        raise Problem("Телефон не прочитал экран за %d с" % timeout, True)
                line = self.lines.popleft()
            if line is None:
                raise explain("\n".join(noise), "Чтение экрана остановилось")
            if not line.startswith("{"):
                noise.append(line)
                continue
            answer = json.loads(line)
            if "error" in answer:
                raise explain(answer["error"], "Экран не читается")
            return answer

    def _ask(self, line, timeout=10):
        for attempt in (1, 2):
            try:
                if not self.process:
                    self._open()
                self.process.stdin.write((line + "\n").encode("utf-8"))
                self.process.stdin.flush()
                return self._answer(timeout)
            except (OSError, ValueError, Problem) as problem:
                self.close()
                if attempt == 2:
                    raise problem if isinstance(problem, Problem) else Problem("Чтение экрана остановилось", True)
                time.sleep(1)

    def read(self):
        """(package on top, nodes)"""
        if not self.simple:
            try:
                answer = self._ask("dump")
                return answer.get("package", ""), [Node(**node) for node in answer["nodes"]]
            except Problem as problem:
                if problem.lost:
                    raise
                try:
                    found = self._read_simply()
                except Problem as second:
                    raise second if second.lost else problem
                self.simple = True
                return found
        return self._read_simply()

    def _read_simply(self):
        """The phone's own reader. Slower, and gives up while something moves on the screen."""
        output = self.adb.run("exec-out", "uiautomator", "dump", "/dev/tty", serial=self.serial, timeout=30)
        start, end = output.find("<?xml"), output.rfind("</hierarchy>")
        if start < 0 or end < 0:
            raise Problem("Телефон не прочитал экран: на нём всё время что-то движется", True)
        nodes = []
        package = ""
        for one in ElementTree.fromstring(output[start:end + 12].encode("utf-8")).iter("node"):
            package = package or one.get("package", "")
            box = [int(value) for value in re.findall(r"-?\d+", one.get("bounds", ""))]
            nodes.append(Node(one.get("resource-id", "").split("/")[-1], one.get("text", ""), one.get("content-desc", ""),
                              box if len(box) == 4 else (0, 0, 0, 0), one.get("clickable") == "true",
                              one.get("selected") == "true" or one.get("checked") == "true",
                              "EditText" in one.get("class", ""), one.get("focused") == "true"))
        return package, nodes

    def type(self, text):
        if self.simple:
            return False
        return bool(self._ask("type " + json.dumps(text, ensure_ascii=False)).get("done"))

    def close(self):
        process, self.process = self.process, None
        if process:
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
