"""Puts a carousel from promo/ or a video from promo/videos out: copies the files, shares them with the app, writes the
caption, presses the last button.

Every press comes from what is on the screen at that moment. The names of the buttons are in instagram.json and tiktok.json.
"""

import hashlib
import os
import re
import sys
import time

from apps import INSTAGRAM, TIKTOK
from instagram import NeedsPerson, Stopped, Walker
from phone import HERE, Problem, hold, plain
from tiktok import Scroll

PROMO = os.path.join(os.path.dirname(HERE), "promo")
sys.path.append(PROMO)
import make  # noqa: E402

VIDEOS = os.path.join(PROMO, "videos")
KINDS = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime"}
JAR = "/data/local/tmp/promo-share.jar"
LONGEST = 2200  # characters that both apps take in a caption
BIGGEST = 2 << 30  # bytes of one video


def carousels():
    """The carousels there are. Slides that are not drawn yet are None."""
    try:
        found = []
        for name, file in make.choose([]).items():
            carousel, caption = make.load(file)
            slides = make.drawn(name, file)
            found.append({"name": name, "kind": "carousel", "title": str(carousel.get("title") or name), "count": len(carousel["slides"]),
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


def videos():
    """The files in promo/videos, the newest first. The caption of the last time is kept next to the file."""
    found = []
    for name in os.listdir(VIDEOS) if os.path.isdir(VIDEOS) else ():
        path = os.path.join(VIDEOS, name)
        if name.startswith(".") or os.path.splitext(name)[1].lower() not in KINDS or not os.path.isfile(path):
            continue
        about = os.stat(path)
        try:
            with open(path + ".txt", encoding="utf-8") as file:
                caption = file.read().strip()
        except (OSError, ValueError):
            caption = ""
        found.append({"name": name, "kind": "video", "title": os.path.splitext(name)[0], "caption": caption, "size": about.st_size,
                      "mark": "%x" % about.st_mtime_ns, "at": about.st_mtime})
    return sorted(found, key=lambda one: -one["at"])


def stamp():
    """Changes when a video is added or removed."""
    try:
        return str(os.stat(VIDEOS).st_mtime_ns)
    except OSError:
        return ""


def things():
    """All there is to put out."""
    return carousels() + videos()


def keep_caption(name, caption):
    with open(os.path.join(VIDEOS, name + ".txt"), "w", encoding="utf-8") as file:
        file.write(caption + "\n")


def take(ticket, name, at, size, data):
    """One piece of a video from the browser. Returns the name of the whole file after the last piece."""
    stem, kind = os.path.splitext(os.path.basename(name.replace("\\", "/")))
    if kind.lower() not in KINDS:
        raise Problem("Нужно видео mp4 или mov")
    if not re.fullmatch(r"[0-9a-f]{16}", ticket) or not 0 < size <= BIGGEST:
        raise Problem("Видео больше 2 ГБ" if size > BIGGEST else "Запрос не подходит")
    part = os.path.join(VIDEOS, "." + ticket + ".part")
    try:
        os.makedirs(VIDEOS, exist_ok=True)
        if not at:
            for old in os.listdir(VIDEOS):
                if old.endswith(".part") and time.time() - os.path.getmtime(os.path.join(VIDEOS, old)) > 86400:
                    os.remove(os.path.join(VIDEOS, old))
        with open(part, "wb" if not at else "r+b") as file:
            # A piece that came twice after a broken connection lands in the same place.
            if file.seek(0, os.SEEK_END) < at:
                raise Problem("Кусок видео потерялся, добавь его ещё раз")
            file.seek(at)
            file.write(data)
            file.truncate()
        if at + len(data) < size:
            return None
        stem = " ".join(re.sub(r"[^\w -]", " ", stem).split())[:80] or "video"
        number, free = 1, stem + kind.lower()
        while os.path.exists(os.path.join(VIDEOS, free)):
            number += 1
            free = "%s %d%s" % (stem, number, kind.lower())
        os.replace(part, os.path.join(VIDEOS, free))
        return free
    except OSError as problem:
        raise Problem("Видео не сохранилось на компьютере: %s" % (problem.strerror or problem))


class Elsewhere(Problem):
    """The files came up in another copy of the app on the same phone."""

    def __init__(self, title):
        super().__init__("Пост открылся в другом %s этого телефона. Он не опубликован, закрой там редактор" % title)


class Posting(Walker):
    """One post on Instagram, from the files to the feed."""

    PATIENCE = 75  # seconds for the post to show up in the feed
    HELP = 180  # seconds for the person to press what the program does not know
    LAST = "Поделиться"

    def __init__(self, phone, plan, log, stop, diary):
        super().__init__(phone, plan, log, stop, diary)
        self.video = plan["kind"] == "video"
        self.picked = False   # the app is chosen in Android's list
        self.choice, self.several = 0, 0  # which target of the list to take, and how many alike it has: a clone may add its own
        self.written = not plan["caption"]
        self.sent = False
        self.opening = plain(plan["caption"])[:30]
        self.target = "Instagram Reels" if self.video else "Instagram Feed"

    def start(self):
        self.log("выкладываю %s «%s»" % ("видео" if self.video else "карусель", self.plan["name"]))

    def go(self):
        files = [os.path.join(VIDEOS, self.plan["name"])] if self.video else [str(slide) for slide in slides_of(self.plan["name"])]
        self.phone.prepare()
        if self.phone.locked():
            raise Problem("Телефон заблокирован. Разблокируй экран и запусти ещё раз")
        if self.plan["need_vpn"]:
            self.require_vpn()
            self.log("VPN на телефоне включён")
        self.size = sum(os.path.getsize(file) for file in files)
        self.log("копирую видео на телефон, %d МБ" % max(1, round(self.size / 1e6)) if self.video else "копирую слайды на телефон: %d" % len(files))
        addresses = self.copy(files)
        # An editor that was left open would come up with its old pictures.
        self.phone.close()
        self.rest(0.5)
        self.share(addresses)
        try:
            self.edit()
        except Elsewhere:
            if self.several < 2:
                raise
            self.log("открылся другой %s, беру второй %s" % (self.app.title, self.target))
            self.choice, self.picked = 1, False
            self.share(addresses)
            self.edit()
        return self.check()

    # To the phone

    def copy(self, files):
        """Puts the files into the gallery and returns their addresses there, in the same order."""
        hands = self.phone
        if self.video:
            # The phone gets a plain name, whatever the file is called here.
            album, table = "Movies", "video"
            name = "video-" + hashlib.sha1(self.plan["name"].encode("utf-8")).hexdigest()[:8]
            names = [name + os.path.splitext(files[0])[1].lower()]
        else:
            album, table, name = "Pictures", "images", self.plan["name"]
            names = ["%s-%s" % (name, os.path.basename(file)) for file in files]
        place, table = "/sdcard/%s/ipquay" % album, "content://media/external/%s/media" % table
        hands.shell("mkdir", "-p", place)
        hands.shell("sh", "-c", "rm -f %s/%s%s" % (place, name, ".*" if self.video else "-*.png"))
        # The newest picture is the first one in the gallery, so the first slide goes last.
        for file, its in reversed(list(zip(files, names))):
            its = "%s/%s" % (place, its)
            hands.push(file, its, 60 + os.path.getsize(file) / 500_000)
            for words in (("content", "call", "--uri", "content://media", "--method", "scan_file", "--arg", its),
                          ("am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", "file://" + its)):
                try:
                    hands.adb.shell(hands.serial, *words, timeout=60)
                except Problem:
                    pass  # one of the two works, depending on the Android version
            self.rest(1.1)  # the gallery sorts by whole seconds
        for _ in range(15):
            rows = hands.shell("content", "query", "--uri", table, "--projection", "_id:_data",
                               "--where", "_data LIKE '%%/%s/ipquay/%s%%'" % (album, name))
            found = {os.path.basename(path): number for number, path in
                     sorted((int(number), path) for number, path in re.findall(r"_id=(\d+), _data=(\S+)", rows))}
            if all(one in found for one in names):
                return ["%s/%d" % (table, found[one]) for one in names]
            self.rest(1)
        raise Problem("%s на телефоне, в альбоме ipquay, но галерея не показала. Попробуй ещё раз"
                      % ("Видео" if self.video else "Слайды"), True)

    def share(self, addresses):
        """Opens all the files together. The phone's own command can pass only one picture."""
        hands = self.phone
        hands.push(os.path.join(PROMO, "phone", "share.jar"), JAR)
        words = ["--type", "video/mp4" if self.video else "image/png"]
        if self.app.share:
            words += ["--to", self.app.share]
        if hands.user is not None:
            # The gallery belongs to the main user, and for a clone the address of a file has to say so.
            words += ["--user", str(hands.user)]
            addresses = [one.replace("content://", "content://%d@" % hands.main, 1) for one in addresses]
        said = hands.adb.run("shell", "CLASSPATH=%s app_process / Share %s" % (JAR, " ".join(words + [hands.package] + addresses)),
                             serial=hands.serial, timeout=30)
        if "opened" not in said.split():
            raise Problem("%s не принял файлы: %s" % (self.app.title, said.strip().replace("failed: ", "")[-200:]))
        self.log("передал %s в %s" % ("видео" if self.video else "слайды", self.app.title))
        self.rest(1.2, 1.8)

    # On the screen

    def called(self, nodes, what):
        """Nodes with exactly this name: «Поделиться» is not «Поделиться также в…»."""
        return [node for node in nodes if any(word in self.app.words[what] for word in node.words)]

    def recognise(self, package, nodes):
        """(what the screen asks for, what to press for it), or (None, None)."""
        if package in self.app.sheets:
            once = [node for node in nodes if node.id in self.app.ids["once"]]
            if self.picked and once:
                return "once", once[0]
            targets = self.targets(nodes)
            self.several = len(targets)
            return ("sheet", targets[min(self.choice, len(targets) - 1)]) if targets else (None, None)
        if package != self.phone.package:
            return None, None
        return self.stage(nodes)

    def targets(self, nodes):
        """Where to share to, in Android's list."""
        for what in ("to_reels", "to_feed") if self.video else ("to_feed",):
            found = [node for node in nodes if any(one in word.split() for word in node.words for one in self.app.words[what])]
            if found:
                return found
        return []

    def stage(self, nodes):
        """The same for a screen of the app itself."""
        done = sorted(self.called(nodes, "caption_done"), key=lambda node: node.top)
        if done and (self.called(nodes, "caption_screen") or any(node.edit for node in nodes)):
            return "caption", done[0]
        further = self.called(nodes, "next")
        if further:
            return "next", max(further, key=lambda node: node.click)
        # The feed has «Поделиться» under its posts too, so the button counts only in the editor.
        if (self.called(nodes, "new_post") or self.shows_caption(nodes)) and not self.find(nodes, "feed"):
            return self.last(nodes, self.called(nodes, "publish"))
        refuse = self.refusal(nodes)
        return ("refuse", refuse) if refuse else (None, None)

    def last(self, nodes, publish):
        """The screen with the caption and the last button."""
        if not self.written:
            field = self.caption_field(nodes)
            if not field:
                return None, None
            return ("inline" if field.edit and field.focus else "field"), field
        return ("publish", max(publish, key=lambda node: node.right - node.left)) if publish else (None, None)

    def caption_field(self, nodes):
        named = [node for node in nodes if "caption" in node.id or any(re.search(r"\bподпись\b|\bcaption\b", word) for word in node.words)]
        fields = [node for node in named if node.edit] or [node for node in nodes if node.edit] or named
        return min(fields, key=lambda node: node.top) if fields else None

    def shows_caption(self, nodes):
        return bool(self.opening) and any(self.opening in word for node in nodes for word in node.words)

    def edit(self):
        """From Android's list to the last button."""
        says = {"sheet": "выбираю " + self.target, "once": "подтверждаю выбор", "next": "жму «Далее»", "field": "открываю поле подписи",
                "caption": "вставляю подпись", "inline": "вставляю подпись", "refuse": "закрываю окно"}
        last, waited, times, asked = None, 0, 0, None
        begun = False  # whether anything but Android's list has been there yet
        while True:
            package, nodes = self.phone.read()
            ours = package == self.phone.package
            if ours and not self.sure:
                self.sure = self.mine()
                if not self.sure:
                    raise Elsewhere(self.app.title)
            if ours:
                self.guard([node for node in nodes if not node.edit])
            elif "permissioncontroller" in package or "packageinstaller" in package:
                raise NeedsPerson("Телефон спрашивает разрешение: «%s». Ответь на телефоне сам и запусти ещё раз"
                                  % next((node.text for node in nodes if node.text), "")[:120])
            elif self.debugging(package, nodes):
                continue
            what, node = self.recognise(package, nodes)
            view = (what, sorted(word for one in nodes for word in one.words))
            stuck = view == last and what and times == 2 and waited >= 4
            # The same screen after a press is most likely still on its way out.
            if not what or stuck or (view == last and waited < 4):
                waited += 1
                if asked:
                    if begun and ours and self.find(nodes, "feed"):
                        raise Problem("Редактор закрылся, а «%s» нажимал не я. Проверь профиль" % self.LAST)
                    if time.monotonic() > asked:
                        raise self.lost(package, nodes)
                elif not begun and waited > 12 and ours and self.find(nodes, "feed"):
                    raise Problem("%s открылся на ленте, файлы не взял. Ничего не опубликовано. Обнови приложение и попробуй ещё раз"
                                  % self.app.title, True)
                elif waited > 25 or stuck:
                    asked = time.monotonic() + self.HELP
                    self.log(str(self.lost(package, nodes)))
                    self.log("нажми сам на телефоне или на экране в панели, дальше продолжу. Жду до %d минут" % (self.HELP // 60))
                self.rest(0.7, 0.9)
                continue
            if asked:
                self.log("экран знакомый, продолжаю сам")
            times = times + 1 if view == last else 0
            last, waited, asked = view, 0, None
            begun = begun or ours
            if what == "publish":
                if self.publish(node):
                    return
                last = None
                continue
            self.log(says[what])
            if what == "caption":
                self.write(node)
            elif what == "inline":
                self.write(None)
            else:
                self.picked = self.picked or what == "sheet"
                self.tap(node)
            self.rest(1, 1.6)

    def lost(self, package, nodes):
        seen = list(dict.fromkeys(node.text or node.desc for node in nodes if node.text or node.desc))
        return Problem("Не знаю, что нажать на этом экране (%s). На нём: %s"
                       % (package or "пусто", ", ".join("«%s»" % one[:40] for one in seen[:10]) or "ничего"))

    def write(self, done):
        """Puts the caption into its field. «ОК» of the caption screen is pressed only when the text is really there."""
        whole = plain(self.plan["caption"])[:1500]
        for _ in range(3):
            _, nodes = self.phone.read()
            field = self.caption_field(nodes)
            if field and field.edit and not field.focus:
                self.tap(field)
                self.rest(0.6, 0.9)
            taken = self.phone.type(self.typed())
            self.rest(0.6, 1)
            package, nodes = self.phone.read()
            if taken and any(node.edit and plain(node.text).startswith(whole) for node in nodes):
                if done:
                    what, done = self.recognise(package, nodes)
                    if what != "caption":
                        return
                    self.tap(done)
                self.written = True
                self.log("подпись на месте" + (", жму «ОК»" if done else ""))
                if not done:
                    self.phone.hide_keyboard()
                return
        raise Problem("Подпись не вставилась в поле. Пост не опубликован, редактор открыт на телефоне")

    def typed(self):
        return self.plan["caption"]

    def publish(self, node):
        """Presses the last button, once. False when the screen was still moving."""
        self.rest(0.7, 1)
        what, now = self.recognise(*self.phone.read())
        if what != "publish" or (now.left, now.top) != (node.left, node.top):
            return False
        if self.plan["need_vpn"]:
            self.require_vpn()
        if not self.mine():
            raise Elsewhere(self.app.title)
        if self.stop.is_set():
            raise Stopped
        self.pressed = plain(now.text or now.desc)
        self.log("жму «%s»" % (now.text or now.desc))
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
            if package != self.phone.package:
                self.debugging(package, nodes)
                continue
            self.guard([node for node in nodes if not node.edit])
            what, node = self.recognise(package, nodes)
            if what == "refuse":
                self.log("закрываю окно: «%s»" % (node.text or node.desc))
                self.tap(node)
            elif not closed and self.find(nodes, "feed"):
                closed = True
                if self.video:
                    return self.uploaded()
                if not self.opening:
                    self.log("редактор закрылся. Подписи нет, поэтому найти пост в ленте не могу, проверь профиль")
                    return True
                self.log("редактор закрылся, жду пост в ленте")
            if closed and self.shows_caption(nodes):
                self.log("пост виден в ленте")
                return True
        if not closed:
            raise self.unclosed()
        self.log("в ленте поста пока не вижу. Instagram мог ещё не загрузить его, проверь профиль")
        return False

    def unclosed(self):
        return Problem("Нажал «%s», но редактор не закрылся. Второй раз не нажимаю, чтобы пост не вышел дважды. "
                       "Посмотри на экран телефона" % self.LAST)

    def uploaded(self):
        """Gives the app time to send the files: closing it now would break that off."""
        self.log("редактор закрылся, %s загружает пост" % self.app.title)
        began = time.monotonic()
        least = min(180, 15 + self.size / 1_000_000) * self.PATIENCE / 75
        while time.monotonic() - began < least * 3:
            self.rest(2, 3)
            package, nodes = self.phone.read()
            going = package == self.phone.package and any(re.fullmatch(r"\d{1,3} ?%", word) for node in nodes for word in node.words)
            if not going and time.monotonic() - began > least:
                break
        self.log("загрузка должна была закончиться. Проверь пост в профиле")
        return True

    def total(self, head):
        if head == "прервано":
            self.log("«%s» уже нажата, проверь профиль" % self.LAST if self.sent else "пост не опубликован")


class Upload(Posting):
    """One post on TikTok. After sharing there are the editor with «Далее» and the screen with the caption and «Опубликовать».

    The editor has «Ваша история» too, which publishes with one press. Nothing here ever presses it.
    """

    app = TIKTOK
    LAST = "Опубликовать"
    tabs = Scroll.tabs

    def __init__(self, *given):
        super().__init__(*given)
        self.target = "TikTok"

    def find(self, nodes, what):
        return (self.tabs(nodes)[:1] if what == "feed" else []) or super().find(nodes, what)

    def targets(self, nodes):
        return [node for node in nodes if self.app.title.lower() in node.words]

    def stage(self, nodes):
        if self.find(nodes, "feed"):
            return None, None
        story = self.called(nodes, "story")
        publish = [node for node in self.called(nodes, "publish") if node not in story]
        edits = [node for node in nodes if node.edit]
        if edits and (publish or self.called(nodes, "drafts") or any(node.focus for node in edits)):
            return self.last(nodes, publish)
        further = [node for node in self.called(nodes, "next") if node not in story]
        if further and not edits:
            return "next", max(further, key=lambda node: (node.click, node.top))
        refuse = self.refusal(nodes)
        return ("refuse", refuse) if refuse else (None, None)

    def caption_field(self, nodes):
        # A post with photos has a title of its own above the caption.
        fields = [node for node in nodes if node.edit]
        named = [node for node in fields if any(one in word for word in node.words for one in ("описани", "description", "describe"))]
        return max(named or fields, key=lambda node: node.top, default=None)

    def typed(self):
        # After a bare hashtag TikTok lays its list of hashtags over the button.
        caption = self.plan["caption"]
        return caption + " " if "#" in caption.split()[-1] else caption

    def publish(self, node):
        if not self.sent and self.called(self.phone.read()[1], "only_me"):
            self.log("внимание: в TikTok выбрано «Только я», пост увидишь только ты. Он помнит это с прошлой публикации")
        return super().publish(node)

    def check(self):
        limit = time.monotonic() + self.PATIENCE
        away = confirmed = 0
        while time.monotonic() < limit:
            self.rest(1.5, 2)
            package, nodes = self.phone.read()
            if package != self.phone.package:
                self.debugging(package, nodes)
                continue
            self.guard([node for node in nodes if not node.edit])
            if self.find(nodes, "feed") or self.closed(nodes):
                away += 1
                if away == 2:
                    return self.uploaded()
                continue
            away = 0
            again = self.question(nodes)
            refuse = self.refusal(nodes)
            if again and confirmed < 2:
                confirmed += 1
                self.log("TikTok переспрашивает, подтверждаю: «%s»" % (again.text or again.desc))
                self.tap(again)
            elif refuse:
                self.log("закрываю окно: «%s»" % (refuse.text or refuse.desc))
                self.tap(refuse)
        raise self.unclosed()

    def closed(self, nodes):
        """A video with its buttons is on the screen: the editor has none."""
        return len(self.buttons(nodes)) >= 3

    buttons = Scroll.buttons

    def question(self, nodes):
        """The button that says yes to «publish for everyone?». It begins with the word that was pressed: Post, Post Now."""
        if any(node.edit for node in nodes) or self.called(nodes, "drafts"):
            return None  # still the screen with the caption
        first = self.pressed.split()[:1]
        found = [node for node in nodes for word in node.words
                 if word.split()[:1] == first and len(word.split()) <= 3 and not word.endswith("?")]
        return max(found, key=lambda node: (node.click, node.top), default=None)


KIND_OF = {INSTAGRAM.name: Posting, TIKTOK.name: Upload}
