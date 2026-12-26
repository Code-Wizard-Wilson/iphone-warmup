"""What the panel and the workers share as web servers: settings, the key at the door, answers, WebSockets."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import sys
import threading
import time
import traceback
from collections import deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from phone import Problem


PIECE = 6 << 20  # the most bytes of a file that one request brings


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


class Handler(BaseHTTPRequestHandler):
    """Everything except the empty page needs the key. A server fills in the door and the name of its cookie."""

    protocol_version = "HTTP/1.1"
    server_version = "warmup"
    sys_version = ""
    timeout = 70
    door = None
    cookie = "warmup"
    framed = "'none'"  # who may show our pages inside of theirs

    def log_message(self, *_):
        pass

    def answer(self, code, body, kind="application/json; charset=utf-8", headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("X-Robots-Tag", "noindex"),
                            ("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
                             "frame-ancestors %s; base-uri 'none'; form-action 'none'" % self.framed)) + tuple(headers):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def page(self, path):
        with open(path, "rb") as file:
            self.answer(200, file.read(), "text/html; charset=utf-8")

    def inside(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(self.cookie)
        except CookieError:
            return False
        return bool(cookie) and self.door.knows(cookie.value)

    def from_here(self):
        """Requests that change something must come from our own page."""
        origin = urlparse(self.headers.get("Origin", "")).netloc.lower()
        return bool(origin) and origin in (self.headers.get("Host", "").lower(),
                                           self.headers.get("X-Forwarded-Host", "").lower())

    def raw(self, path):
        """Whether a request brings a piece of a file and not JSON."""
        return False

    def do_POST(self):
        path = urlparse(self.path).path
        raw_ = self.raw(path)
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            size = -1
        if not 0 <= size <= (PIECE if raw_ else 100_000):
            self.close_connection = True
            return self.answer(400, {"error": "Запрос не подходит"})
        if raw_ and not self.inside():
            self.close_connection = True
            return self.answer(401, {"error": "Нужен ключ"})
        raw = self.rfile.read(size)
        if not self.from_here():
            return self.answer(403, {"error": "Запрос с чужой страницы"})
        try:
            body = raw if raw_ else json.loads(raw or b"{}")
            if not raw_ and not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.answer(400, {"error": "Запрос не подходит"})
        try:
            if path == "/api/login":
                return self.login(body)
            if not self.inside():
                return self.answer(401, {"error": "Нужен ключ"})
            answer = self.do(path, body)
            if answer is not None:
                self.answer(200, answer)
        except Problem as problem:
            self.answer(409, {"error": str(problem)})
        except (ConnectionError, TimeoutError):
            raise
        except Exception as problem:
            traceback.print_exc()
            self.answer(500, {"error": "Ошибка в программе: %s" % problem})

    def do(self, path, body):
        """One command. Returns the answer, or None when it has answered itself."""
        raise NotImplementedError

    def login(self, body):
        value = self.door.enter(str(body.get("key") or ""))
        if not value:
            return self.answer(401, {"error": "Ключ не подошёл"})
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        cookie = "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000%s" % (self.cookie, value, secure)
        self.answer(200, {"ok": True}, headers=[("Set-Cookie", cookie)])

    def wants_socket(self):
        """The browser's key when the request for a WebSocket is in order."""
        key = self.headers.get("Sec-WebSocket-Key") or ""
        good = self.headers.get("Upgrade", "").lower() == "websocket" and re.fullmatch(r"[A-Za-z0-9+/=]{16,64}", key)
        return key if good and self.from_here() else None

    def open_socket(self, key):
        """Turns the request into a WebSocket. Returns what sends one message to the browser."""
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
        return send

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
    allow_reuse_address = os.name != "nt"  # there it would let two programs have one port

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            traceback.print_exc()
