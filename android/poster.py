"""Puts a carousel from promo/ out on Instagram: copies the slides, shares them, writes the caption, presses the last button.

Every press comes from what is on the screen at that moment. The names of the buttons are in instagram.json.
"""

import os
import re
import sys
import time

from apps import INSTAGRAM
from instagram import NeedsPerson, Stopped, Walker
from phone import HERE, Problem, hold, plain

PROMO = os.path.join(os.path.dirname(HERE), "promo")
sys.path.append(PROMO)
import make  # noqa: E402

IDS, WORDS, SHEETS = INSTAGRAM.ids, INSTAGRAM.words, INSTAGRAM.sheets
PACKAGE = INSTAGRAM.packages[0]
ALBUM = "/sdcard/Pictures/ipquay"
JAR = "/data/local/tmp/promo-share.jar"
IMAGES = "content://media/external/images/media"
LONGEST = 2200  # characters that Instagram takes in a caption


def carousels():
    """What there is to put out. Slides that are not drawn yet are None."""
    try:
        found = []
        for name, file in make.choose([]).items():
            carousel, caption = make.load(file)
            slides = make.drawn(name, file)
            found.append({"name": name, "title": str(carousel.get("title") or name), "count": len(carousel["slides"]),
                          "caption": caption, "slides": slides and [slide.name for slide in slides],
                          "mark": make.mark(file)[:8]})
        return found
    except make.Wrong as problem:
        raise Problem("Карусели: %s" % problem)


def slides_of(name):
    """The slides in their order. Draws them when they are missing or older than the texts."""
    try:
        files = make.choose([])
        if name not in files:
            raise Problem("Нет такой карусели")
        os.makedirs(os.path.join(PROMO, "out"), exist_ok=True)
        # The worker of another phone may be drawing the same ones right now.
        for _ in range(240):
            lock = hold(os.path.join(PROMO, "out", "lock"))
            if lock:
                break
            time.sleep(0.5)
        else:
            raise Problem("Слайды уже две минуты рисует другая программа", True)
        with lock:
            if not make.drawn(name, files[name]):
                make.draw({name: files[name]})
            return make.drawn(name, files[name])
    except (make.Wrong, OSError) as problem:
        raise Problem("Слайды не нарисовались: %s" % problem)


class Elsewhere(Problem):
    """The slides came up in another Instagram of the same phone."""

    def __init__(self):
        super().__init__("Слайды открылись в другом Instagram этого телефона. Пост не опубликован, закрой там редактор")


class Posting(Walker):
    """One carousel, from the files to the feed."""

    PATIENCE = 75  # seconds for the post to show up in the feed

    def __init__(self, phone, plan, log, stop, diary):
        super().__init__(phone, plan, log, stop, diary)
        self.picked = False   # the feed is chosen in Android's list
        self.choice, self.several = 0, 0  # which «Feed» of the list to take, and how many it has: a clone may add its own
        self.written = not plan["caption"]
        self.sent = False
        self.opening = plain(plan["caption"])[:30]

    def start(self):
        self.log("выкладываю карусель «%s»" % self.plan["name"])

    def go(self):
        slides = slides_of(self.plan["name"])
        self.phone.prepare()
        if self.phone.locked():
            raise Problem("Телефон заблокирован. Разблокируй экран и запусти ещё раз")
        if self.plan["need_vpn"]:
            self.require_vpn()
            self.log("VPN на телефоне включён")
        self.log("копирую слайды на телефон: %d" % len(slides))
        pictures = self.copy(slides)
        # An editor that was left open would come up with its old pictures.
        self.phone.close()
        self.rest(0.5)
        self.share(pictures)
        try:
            self.edit()
        except Elsewhere:
            if self.several < 2:
                raise
            self.log("открылся другой Instagram, беру второй Instagram Feed")
            self.choice, self.picked = 1, False
            self.share(pictures)
            self.edit()
        return self.check()

    # To the phone

    def copy(self, slides):
        """Puts the slides into the gallery and returns their addresses there, in the order of the slides."""
        name, hands = self.plan["name"], self.phone
        hands.shell("mkdir", "-p", ALBUM)
        hands.shell("sh", "-c", "rm -f %s/%s-*.png" % (ALBUM, name))
        # The newest picture is the first one in the gallery, so the first slide goes last.
        for slide in reversed(slides):
            place = "%s/%s-%s" % (ALBUM, name, slide.name)
            hands.adb.run("push", str(slide), place, serial=hands.serial, timeout=60, failure="Не смог передать слайд на телефон")
            for words in (("content", "call", "--uri", "content://media", "--method", "scan_file", "--arg", place),
                          ("am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", "file://" + place)):
                try:
                    hands.adb.shell(hands.serial, *words)
                except Problem:
                    pass  # one of the two works, depending on the Android version
            self.rest(1.1)  # the gallery sorts by whole seconds
        for _ in range(15):
            rows = hands.shell("content", "query", "--uri", IMAGES, "--projection", "_id:_data",
                               "--where", "_data LIKE '%%/Pictures/ipquay/%s-%%'" % name)
            found = {path.rsplit("-", 1)[-1]: number for number, path in
                     sorted(((int(number), path) for number, path in re.findall(r"_id=(\d+), _data=(\S+)", rows)))}
            if all(slide.name in found for slide in slides):
                return ["%s/%d" % (IMAGES, found[slide.name]) for slide in slides]
            self.rest(1)
        raise Problem("Слайды на телефоне, в альбоме ipquay, но галерея их не показала. Попробуй ещё раз", True)

    def share(self, pictures):
        """Opens all the slides together. The phone's own command can pass only one."""
        hands = self.phone
        hands.adb.run("push", os.path.join(PROMO, "phone", "share.jar"), JAR, serial=hands.serial, timeout=60,
                      failure="Не смог передать программу на телефон")
        whose = ""
        if hands.user is not None:
            # The gallery belongs to the main user, and for a clone the address of a picture has to say so.
            whose = "--user %d " % hands.user
            pictures = [one.replace("content://", "content://%d@" % hands.main, 1) for one in pictures]
        said = hands.adb.run("shell", "CLASSPATH=%s app_process / Share %s%s %s" % (JAR, whose, PACKAGE, " ".join(pictures)),
                             serial=hands.serial, timeout=30)
        if "opened" not in said.split():
            raise Problem("Instagram не принял слайды: " + said.strip().replace("failed: ", "")[-200:])
        self.log("передал слайды в Instagram")
        self.rest(1.2, 1.8)

    # On the screen

    @staticmethod
    def called(nodes, what):
        """Nodes with exactly this name: «Поделиться» is not «Поделиться также в…»."""
        return [node for node in nodes if any(word in WORDS[what] for word in node.words)]

    def recognise(self, package, nodes):
        """(what the screen asks for, what to press for it), or (None, None)."""
        if package in SHEETS:
            once = [node for node in nodes if node.id in IDS["once"]]
            if self.picked and once:
                return "once", once[0]
            feed = [node for node in nodes if any(one in word.split() for word in node.words for one in WORDS["to_feed"])]
            self.several = len(feed)
            return ("sheet", feed[min(self.choice, len(feed) - 1)]) if feed else (None, None)
        if package != PACKAGE:
            return None, None
        done = sorted(self.called(nodes, "caption_done"), key=lambda node: node.top)
        if done and (self.called(nodes, "caption_screen") or any(node.edit for node in nodes)):
            return "caption", done[0]
        further = self.called(nodes, "next")
        if further:
            return "next", max(further, key=lambda node: node.click)
        # The feed has «Поделиться» under its posts too, so the button counts only in the editor.
        if (self.called(nodes, "new_post") or self.shows_caption(nodes)) and not self.find(nodes, "feed"):
            if not self.written:
                field = self.caption_field(nodes)
                return ("field", field) if field else (None, None)
            publish = self.called(nodes, "publish")
            if publish:
                return "publish", max(publish, key=lambda node: node.right - node.left)
            return None, None
        refuse = self.refusal(nodes)
        return ("refuse", refuse) if refuse else (None, None)

    @staticmethod
    def caption_field(nodes):
        named = [node for node in nodes if "caption" in node.id or any(re.search(r"\bподпись\b|\bcaption\b", word) for word in node.words)]
        fields = [node for node in named if node.edit] or [node for node in nodes if node.edit] or named
        return min(fields, key=lambda node: node.top) if fields else None

    def shows_caption(self, nodes):
        return bool(self.opening) and any(self.opening in word for node in nodes for word in node.words)

    def edit(self):
        """From Android's list to the last button."""
        says = {"sheet": "выбираю Instagram Feed", "once": "подтверждаю выбор", "next": "жму «Далее»", "field": "открываю поле подписи",
                "caption": "вставляю подпись", "refuse": "закрываю окно"}
        last, waited, times = None, 0, 0
        while True:
            package, nodes = self.phone.read()
            if package == PACKAGE and not self.sure:
                self.sure = self.mine()
                if not self.sure:
                    raise Elsewhere
            if package == PACKAGE:
                self.guard([node for node in nodes if not node.edit])
            elif "permissioncontroller" in package or "packageinstaller" in package:
                raise NeedsPerson("Телефон спрашивает разрешение: «%s». Ответь на телефоне сам и запусти ещё раз"
                                  % next((node.text for node in nodes if node.text), "")[:120])
            what, node = self.recognise(package, nodes)
            view = (what, sorted(word for one in nodes for word in one.words))
            # The same screen after a press is most likely still on its way out.
            if not what or (view == last and waited < 4):
                waited += 1
                if waited > 25:
                    raise self.lost(package, nodes)
                self.rest(0.7, 0.9)
                continue
            times = times + 1 if view == last else 0
            if times == 3:
                raise self.lost(package, nodes)
            last, waited = view, 0
            if what == "publish":
                if self.publish(node):
                    return
                last = None
                continue
            self.log(says[what])
            if what == "caption":
                self.write(nodes, node)
            else:
                self.picked = self.picked or what == "sheet"
                self.tap(node)
            self.rest(1, 1.6)

    def lost(self, package, nodes):
        seen = list(dict.fromkeys(node.text or node.desc for node in nodes if node.text or node.desc))
        return Problem("Не знаю, что нажать на этом экране (%s). На нём: %s. Нажми «Что видит программа» и пришли файл"
                       % (package or "пусто", ", ".join("«%s»" % one[:40] for one in seen[:10]) or "ничего"))

    def write(self, nodes, done):
        """Puts the caption into the field of the caption screen and presses «ОК» only when it is really there."""
        whole = plain(self.plan["caption"])[:1500]
        for _ in range(3):
            field = next((node for node in nodes if node.edit), None)
            if field and not field.focus:
                self.tap(field)
                self.rest(0.6, 0.9)
            taken = self.phone.type(self.plan["caption"])
            self.rest(0.6, 1)
            package, nodes = self.phone.read()
            if taken and any(node.edit and plain(node.text).startswith(whole) for node in nodes):
                what, done = self.recognise(package, nodes)
                if what == "caption":
                    self.tap(done)
                    self.written = True
                    self.log("подпись на месте, жму «ОК»")
                return
        raise Problem("Подпись не вставилась в поле. Пост не опубликован, редактор открыт на телефоне")

    def publish(self, node):
        """Presses the last button, once. False when the screen was still moving."""
        self.rest(0.7, 1)
        what, now = self.recognise(*self.phone.read())
        if what != "publish" or (now.left, now.top) != (node.left, node.top):
            return False
        if self.plan["need_vpn"]:
            self.require_vpn()
        if not self.mine():
            raise Elsewhere
        if self.stop.is_set():
            raise Stopped
        self.log("жму «Поделиться»")
        self.sent = True
        with self.diary.lock:
            self.diary.record.setdefault("posted", {})[self.plan["name"]] = int(time.time())
        self.tap(now)
        return True

    def check(self):
        """Whether the post is out, as far as the screen can tell."""
        closed = False
        limit = time.monotonic() + self.PATIENCE
        while time.monotonic() < limit:
            self.rest(1.5, 2)
            package, nodes = self.phone.read()
            if package != PACKAGE:
                continue
            self.guard([node for node in nodes if not node.edit])
            what, node = self.recognise(package, nodes)
            if what == "refuse":
                self.log("закрываю окно: «%s»" % (node.text or node.desc))
                self.tap(node)
            elif not closed and self.find(nodes, "feed"):
                closed = True
                if not self.opening:
                    self.log("редактор закрылся. Подписи нет, поэтому найти пост в ленте не могу, проверь профиль")
                    return True
                self.log("редактор закрылся, жду пост в ленте")
            if closed and self.shows_caption(nodes):
                self.log("пост виден в ленте")
                return True
        if not closed:
            raise Problem("Нажал «Поделиться», но редактор не закрылся. Второй раз не нажимаю, чтобы пост не вышел дважды. "
                          "Посмотри на экран телефона")
        self.log("в ленте поста пока не вижу. Instagram мог ещё не загрузить его, проверь профиль")
        return False

    def total(self, head):
        if head == "прервано":
            self.log("«Поделиться» уже нажата, проверь профиль" if self.sent else "пост не опубликован")
