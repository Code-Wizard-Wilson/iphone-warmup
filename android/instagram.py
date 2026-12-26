"""One run through Instagram on Android: feed, reels, search, likes on the topic.

Buttons are found by their ids and names from instagram.json, not by their place on the screen.
"""

import json
import os
import random
import re
import time

from phone import HERE, Problem, plain

with open(os.path.join(HERE, "instagram.json"), encoding="utf-8") as file:
    KNOWN = json.load(file)
IDS = {name: set(values) for name, values in KNOWN["ids"].items()}
WORDS = {name: [plain(value) for value in values] for name, values in KNOWN["words"].items()}
PACKAGE = KNOWN["package"]
NAMES = {"feed": "лента", "reels": "рилсы", "search": "поиск"}
EMPTY = {"и", "в", "во", "на", "с", "со", "к", "о", "об", "по", "из", "за", "для", "от", "до", "не", "как",
         "что", "это", "или", "the", "and", "for", "of", "to", "in", "a", "how", "with"}


class Stopped(Exception):
    pass


class Limited(Problem):
    """Instagram itself asked to stop."""


def words_of(text):
    return re.findall(r"[^\W_]+", plain(text))


def topic_words(text):
    return list(dict.fromkeys(word for word in words_of(text) if word not in EMPTY))


def match(words, topic):
    """The first topic word that is there. Endings may differ: «нейросети» finds «нейросетью»."""
    for word in topic:
        slack = 2 if len(word) >= 7 else 1 if len(word) >= 5 else 0
        for seen in words:
            if len(word) < 4:
                if seen == word:
                    return word
            elif len(seen) <= len(word) + 4 and len(os.path.commonprefix([seen, word])) >= len(word) - slack:
                return word
    return None


class Post:
    """What is known about the post on the screen."""

    def __init__(self, nodes, like, author, full):
        self.like = like
        self.full = full
        self.below = None  # where the next post begins, if it is on the screen
        texts = [value for node in nodes for value in (node.text, node.desc) if value]
        self.words = [word for text in texts for word in words_of(text)]
        self.author = author
        self.ad = any(part in WORDS["ad"] for node in nodes for word in node.words for part in re.split(r"\s*[·•|]\s*", word))
        self.liked = like.on or any(word in WORDS["liked"] for word in like.words)
        # Counters, timers and the like button change on their own. Letters of the longest texts do not.
        name = plain(author.text or author.desc) if author else ""
        own = [plain(text) for text in texts if plain(text) not in WORDS["like"] + WORDS["liked"]]
        steady = sorted({re.sub(r"[\d\W_]+", " ", text).strip() for text in own}, key=lambda text: (-len(text), text))
        self.key = (name, tuple(steady[:3]))


class Run:
    def __init__(self, phone, plan, log, stop):
        """phone is a Hands object, plan is a dict, log takes a line, stop is an Event."""
        self.phone, self.plan, self.log, self.stop = phone, plan, log, stop
        self.seen = self.on_topic = self.liked = self.missed = self.ads = 0
        self.likes_off = self.restarted = False
        self.since_check = 0

    # Small steps

    def rest(self, least, most=None):
        if self.stop.wait(random.uniform(least, most or least)):
            raise Stopped

    def tap(self, node):
        x, y = node.middle
        wide, tall = (node.right - node.left) // 5, (node.bottom - node.top) // 5
        self.phone.tap(x + random.randint(-wide, wide), y + random.randint(-tall, tall))

    def swipe(self, start, end, fast=True):
        width, height = self.phone.size
        x = width * random.uniform(0.45, 0.6)
        # A slow finger, half a screen a second: a faster one leaves the feed rolling past the next post.
        long = random.randint(180, 280) if fast else int(abs(start - end) * random.uniform(1900, 2300))
        self.phone.swipe(x, height * start, x + width * random.uniform(-0.03, 0.03), height * end, long)

    def look(self):
        """The nodes on the screen, with whatever Instagram put on top already closed."""
        gone = 0
        for _ in range(8):
            if self.stop.is_set():
                raise Stopped
            package, nodes = self.phone.read()
            said = [(word, node) for node in nodes for word in node.words]
            words = {word for word, _ in said}
            limit = next((node for word, node in said if any(word.startswith(one) for one in WORDS["limited"])), None)
            # A post may say "try again later" too. A window that says it covers the like button and the tabs.
            if limit and package == PACKAGE and not self.find(nodes, "like") and not self.find(nodes, "feed"):
                raise Limited("Instagram ограничил действия: «%s». Дай аккаунту отдохнуть, хотя бы сутки"
                              % (limit.text or limit.desc)[:120])
            check = next((node for word, node in said if any(one in word for one in WORDS["check"])), None)
            if check and package == PACKAGE and not self.find(nodes, "like") and not self.find(nodes, "feed"):
                raise Limited("Instagram просит проверку: «%s». Пройди её сам на телефоне" % (check.text or check.desc)[:120])
            if package == PACKAGE and words & set(WORDS["login"]):
                raise Problem("В Instagram не выполнен вход. Войди на телефоне и запусти ещё раз")
            refuse = next((node for word, node in said if word in WORDS["refuse"]), None)
            if refuse and (package != PACKAGE or not self.find(nodes, "like")):
                self.log("закрываю окно: «%s»" % (refuse.text or refuse.desc))
                self.tap(refuse)
                self.rest(0.8)
                continue
            if package == PACKAGE and nodes:
                return nodes
            if package == "com.android.systemui" and self.phone.locked():
                raise Problem("Телефон заблокирован. Разблокируй экран и запусти ещё раз")
            gone += 1
            if gone == 3:
                self.log("на экране не Instagram (%s), открываю его снова" % (package or "пусто"))
                self.phone.open(PACKAGE)
            self.rest(1.2)
        raise Problem("Instagram не остаётся на экране. Посмотри, что поверх него")

    def find(self, nodes, what):
        """By id, and by the exact name when Instagram has renamed its ids."""
        ids = IDS.get(what, set())
        found = [node for node in nodes if node.id in ids]
        if not found and what in WORDS:
            found = [node for node in nodes if any(word in WORDS[what] for word in node.words)]
            if what in NAMES:
                # The names of the tabs are common words, so only the bottom row counts.
                found = [node for node in found if node.middle[1] > self.phone.size[1] * 0.88]
            if what == "like":
                found = [node for node in found if node.right - node.left < self.phone.size[0] * 0.25]
        return found

    def tab(self, name):
        for attempt in range(3):
            found = self.find(self.look(), name)
            if found:
                self.tap(found[-1])
                self.rest(1.2, 1.8)
                return
            # A post opened over the tabs hides them.
            self.phone.key("BACK")
            self.rest(0.9)
        raise Problem("Не нашёл вкладку «%s». Нажми «Что видит программа» и пришли файл" % NAMES[name])

    # Posts

    def post(self, nodes):
        """The post to deal with, or None when no like button is in reach."""
        height = self.phone.size[1]
        likes = [node for node in self.find(nodes, "like") + [n for n in nodes if any(w in WORDS["liked"] for w in n.words)]
                 if height * 0.12 < node.middle[1] < height * 0.92]
        if not likes:
            return None
        like = min(likes, key=lambda node: node.top)
        authors = sorted((node for node in nodes if node.id in IDS["author"]), key=lambda node: node.top)
        full = like.middle[0] > self.phone.size[0] * 0.75
        if full:
            return Post(nodes, like, authors[0] if authors else None, True)
        above = [node for node in authors if node.top <= like.top]
        below = [node for node in authors if node.top > like.top]
        top = above[-1].top - height * 0.02 if above else 0
        bottom = below[0].top - height * 0.02 if below else height * 0.92
        inside = [node for node in nodes if top <= node.middle[1] <= bottom and node.bottom - node.top < height * 0.9]
        if not authors:
            # Where posts begin is unknown, so only the caption under the buttons surely belongs to this one.
            inside = [node for node in inside if like.top - height * 0.02 <= node.middle[1] <= like.bottom + height * 0.08]
        post = Post(inside, like, above[-1] if above else None, False)
        post.below = below[0].top if below else None
        return post

    def like(self, name, post, why):
        if post.liked:
            self.log("%s: %s, уже с лайком" % (name, why))
            return
        if self.likes_off or self.liked >= self.plan["max_likes"]:
            self.log("%s: %s, без лайка" % (name, why))
            return
        self.tap(post.like)
        for wait in (0.7, 1.2):
            self.rest(wait)
            after = self.post(self.look())
            if after and after.liked:
                self.liked += 1
                self.missed = 0
                self.log("%s: %s, лайк" % (name, why))
                if self.liked == self.plan["max_likes"]:
                    self.log("лайков уже %d, это предел, дальше только смотрю" % self.liked)
                return
        self.missed += 1
        self.log("%s: %s, лайк не встал" % (name, why))
        # Instagram can drop likes without a word. Pressing on would only make it worse.
        if self.missed == 3:
            self.likes_off = True
            self.log("три лайка подряд не встали, дальше только смотрю")

    def collect(self, place, goal):
        """Goes through the posts. False when it ended before the goal."""
        name = NAMES[place]
        got = stuck = ads = blind = 0
        last = None
        signed = False
        while got < goal:
            nodes = self.look()
            post = self.post(nodes)
            signed = signed or any(node.id in IDS["author"] for node in nodes)
            # In the feed a post without its author on the screen is the rest of the one above.
            if not post or (signed and not post.full and not post.author):
                blind += 1
                if blind > 15:
                    self.log("%s: постов не видно, посмотрел %d из %d" % (name, got, goal))
                    return False
                self.reach(nodes)
                continue
            blind = 0
            if last and post.key == last.key:
                stuck += 1
                if stuck <= 2:
                    self.swipe(0.85, 0.12)
                    self.rest(0.8)
                elif stuck == 3 and place != "search":
                    self.log("не листается, захожу на вкладку заново")
                    self.tab(place)
                    self.next(post)
                elif stuck == 4 and place != "search" and not self.restarted:
                    self.log("не листается, перезапускаю Instagram")
                    self.restarted = True
                    self.phone.close(PACKAGE)
                    self.enter()
                    self.tab(place)
                    self.next(post)
                else:
                    self.log("%s: дальше не листается, посмотрел %d из %d" % (name, got, goal))
                    return False
                continue
            stuck = 0
            last = post
            if post.ad:
                ads += 1
                self.ads += 1
                self.log("реклама, пропускаю")
                if ads > goal + 5:
                    self.log("%s: одна реклама, посмотрел %d из %d" % (name, got, goal))
                    return False
                self.rest(0.5, 1)
                self.next(post)
                continue
            got += 1
            self.seen += 1
            title = "%s %d" % (name, got)
            found = match(post.words, self.plan["topic"])
            if found:
                self.on_topic += 1
            third = got % 3 == 0
            why = None
            if self.plan["by_topic"]:
                # Everything in search is close to the topic already, the caption may just not say so.
                why = "по теме «%s»" % found if found else "третий в поиске" if place == "search" and third else None
            elif third:
                why = "третий"
            # Watching to the end is a stronger sign of interest than a like.
            self.rest(4, 7) if found else self.rest(1.2, 2.4)
            if why:
                # The post is looked at again: in these seconds the screen may have moved.
                now = self.post(self.look())
                if now and now.key == post.key:
                    self.like(title, now, why)
                else:
                    self.log("%s: %s, пост сменился сам, без лайка" % (title, why))
            else:
                self.log("%s: %s" % (title, "не по теме" if self.plan["by_topic"] else "не третий"))
            self.check_vpn()
            self.next(post)
        return True

    HEAD = 0.17  # where a post should begin; the feed still rolls a little further

    def reach(self, nodes):
        """Brings the next author to the top, so that the whole post fits on the screen."""
        height = self.phone.size[1]
        tops = [node.top for node in nodes if node.id in IDS["author"] and node.top > height * 0.22]
        self.climb(min(tops) / height - self.HEAD if tops else 0.4)
        self.rest(0.6, 0.9)

    def climb(self, way):
        """Moves the feed by a part of the screen. Starts above the tabs, ends below the title."""
        way = max(0.08, min(0.75, way))
        self.swipe(0.1 + way, 0.1, fast=False)

    def next(self, post):
        if post.full:
            self.swipe(0.78, 0.22)
            self.rest(0.9, 1.3)
            return
        # Without the next author in sight, the buttons just seen must at least leave the screen.
        height = self.phone.size[1]
        self.climb(post.below / height - self.HEAD if post.below else max(0.3, post.like.bottom / height - 0.05))
        self.rest(0.8, 1.2)

    # Search

    def open_search(self):
        """Types the words and opens the first result. False when that did not work out."""
        query = self.plan["query"]
        self.log("поиск: " + query)
        self.tab("search")
        field = self.find(self.look(), "field")
        if not field:
            self.log("поиск пропускаю: не нашёл поле поиска")
            return False
        self.tap(field[0])
        self.rest(1)
        if not self.phone.type(query):
            self.log("поиск пропускаю: слова не набрались")
            return False
        self.rest(1.2)
        wanted = plain(query)
        nodes = self.look()
        offered = [node for node in nodes if node.id in IDS["suggestion"] and wanted in node.words]
        if offered:
            self.tap(offered[0])
        else:
            self.phone.key("ENTER")
        self.rest(2.2, 2.8)
        for number in range(4):
            tiles = self.tiles(self.look())
            if not tiles:
                self.rest(1.2)
                continue
            self.tap(tiles[min(number, len(tiles) - 1)])
            self.rest(1.8, 2.4)
            nodes = self.look()
            if self.find(nodes, "like") or not self.tiles(nodes):
                self.log("поиск: слова набраны, пост открыт")
                return True
        self.log("поиск пропускаю: ни один результат не открылся")
        return False

    def tiles(self, nodes):
        """Pictures in the grid of results, by id or simply by size."""
        width, height = self.phone.size
        named = [node for node in nodes if node.id in IDS["tile"]]
        found = [node for node in named or nodes
                 if (named or node.click) and node.top > height * 0.1 and node.bottom < height * 0.93
                 and width * 0.25 < node.right - node.left < width * 0.7
                 and height * 0.08 < node.bottom - node.top < height * 0.6]
        return sorted(found, key=lambda node: (node.top, node.left))

    # The whole

    def check_vpn(self):
        if not self.plan["need_vpn"]:
            return
        self.since_check += 1
        if self.since_check >= 5:
            self.since_check = 0
            self.require_vpn()

    def require_vpn(self):
        if not self.phone.vpn():
            self.phone.close(PACKAGE)
            raise Problem("VPN на телефоне выключен, Instagram закрыт. Включи приложение с прокси и запусти ещё раз")

    def enter(self):
        self.phone.open(PACKAGE)
        self.rest(2.5, 3.2)

    def go(self):
        """Returns False when a part was skipped."""
        self.phone.prepare()
        if self.plan["need_vpn"]:
            self.require_vpn()
            self.log("VPN на телефоне включён")
        self.log("открываю Instagram")
        self.enter()
        whole = True
        for place in ("feed", "reels"):
            if self.plan[place]:
                self.log(NAMES[place])
                self.tab(place)
                whole = self.collect(place, self.plan[place]) and whole
        if self.plan["search"]:
            whole = self.open_search() and self.collect("search", self.plan["search"]) and whole
        # A reel left open keeps playing, so the run ends on the feed.
        self.tab("feed")
        self.log("ушёл на ленту")
        return whole

    def total(self, head):
        self.log("%s: посмотрел %d, по теме %d, лайков %d, рекламы %d" % (head, self.seen, self.on_topic, self.liked, self.ads))


class Hands:
    """What a run may do with the phone."""

    def __init__(self, adb, serial, reader):
        self.adb, self.serial, self.reader = adb, serial, reader
        self.size = None

    def shell(self, *words, **options):
        """Again after a broken connection. A press is repeated only if the phone never got it."""
        for wait in (2, 4, 0):
            try:
                return self.adb.shell(self.serial, *words, **options)
            except Problem as problem:
                again = problem.unsent if words[0] == "input" else problem.retry
                if not again or not wait:
                    raise
            time.sleep(wait)

    def prepare(self):
        found = re.findall(r"size: (\d+)x(\d+)", self.shell("wm", "size"))
        if not found:
            raise Problem("Телефон не сказал размер экрана")
        self.size = tuple(int(value) for value in found[-1])
        self.key("WAKEUP")
        try:
            self.adb.shell(self.serial, "wm", "dismiss-keyguard")
        except Problem:
            pass

    def read(self):
        return self.reader.read()

    def type(self, text):
        return self.reader.type(text)

    def tap(self, x, y):
        self.shell("input", "tap", int(x), int(y))

    def swipe(self, x1, y1, x2, y2, long):
        self.shell("input", "swipe", int(x1), int(y1), int(x2), int(y2), long)

    def key(self, name):
        self.shell("input", "keyevent", "KEYCODE_" + name)

    def open(self, package):
        try:
            found = self.shell("cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", package)
        except Problem as problem:
            if problem.retry:
                raise
            found = ""
        activity = next((line.strip() for line in reversed(found.splitlines()) if line.strip().startswith(package + "/")), None)
        if not activity:
            raise Problem("Instagram не установлен на этом телефоне")
        self.shell("am", "start", "-n", activity)

    def close(self, package):
        self.shell("am", "force-stop", package)

    def locked(self):
        state = self.shell("dumpsys", "window")
        return bool(re.search(r"(mDreamingLockscreen|mShowingLockscreen|isKeyguardShowing|KeyguardShowing|mKeyguardShowing)=true", state))

    def vpn(self):
        """A VPN app always gets a tun interface, the built-in IPsec gets ipsec."""
        return bool(re.search(r"\b(tun|ppp|ipsec|wg)\d+\s+inet6? ", self.shell("ip", "-o", "addr", "show", "up")))
