"""One run through Instagram on Android: feed, reels, search, likes on the topic.

Buttons are found by their ids and names from instagram.json, not by their place on the screen.
"""

import json
import math
import os
import random
import re
import time

from phone import HERE, Problem, plain
from taste import MAYBE, SURE, split_time, watching, words_of

with open(os.path.join(HERE, "instagram.json"), encoding="utf-8") as file:
    KNOWN = json.load(file)
IDS = {name: set(values) for name, values in KNOWN["ids"].items()}
WORDS = {name: [plain(value) for value in values] for name, values in KNOWN["words"].items()}
PACKAGE = KNOWN["package"]
PHOTO = re.compile(r"(?<!\d)(\d{1,2})\s*(?:%s)\s*(\d{1,2})(?!\d)" % "|".join(re.escape(word) for word in WORDS["of"]))
NAMES = {"feed": "лента", "reels": "рилсы", "search": "поиск"}


class Stopped(Exception):
    pass


class Limited(Problem):
    """Instagram itself asked to stop."""


class NeedsPerson(Problem):
    """Waiting will not help, only the owner can."""


class Post:
    """What is known about the post on the screen."""

    def __init__(self, nodes, like, author, full):
        self.like = like
        self.full = full
        self.below = None  # the author of the next post, if on the screen
        self.photo = None  # (node, number, of how many) when there are several photos
        texts = [value for node in nodes for value in (node.text, node.desc) if value]
        self.words = [word for text in texts for word in words_of(text)]
        self.author = author
        self.name = plain(author.text or author.desc) if author else ""
        self.ad = any(part in WORDS["ad"] for node in nodes for word in node.words for part in re.split(r"\s*[·•|]\s*", word))
        self.liked = like.on or any(word in WORDS["liked"] for word in like.words)
        # Counters, timers and the like button change on their own. Letters of the longest texts do not.
        own = [plain(text) for text in texts if plain(text) not in WORDS["like"] + WORDS["liked"]]
        steady = sorted({re.sub(r"[\d\W_]+", " ", text).strip() for text in own}, key=lambda text: (-len(text), text))
        self.key = (self.name, tuple(steady[:3]))


def throw(glide, density):
    """(px/s, seconds): how fast a finger must leave the screen for a list to roll that far, and how long it rolls.

    This is the formula of Android's own OverScroller, turned around.
    """
    friction = 0.015 * 9.80665 * 39.37 * density * 0.84
    power = math.log(0.78) / math.log(0.9)
    pace = math.log(max(glide, 1) / friction) * (power - 1) / power
    return math.exp(pace) * friction / 0.35, math.exp(pace / (power - 1))


class Run:
    def __init__(self, phone, plan, log, stop, diary):
        """phone is a Hands object, plan is a dict, log takes a line, stop is an Event, diary remembers."""
        self.phone, self.plan, self.log, self.stop, self.diary = phone, plan, log, stop, diary
        self.taste = diary.taste(plan["topic"], plan["skip"])
        self.counts = {place: [0, 0] for place in NAMES}  # posts on the topic, posts
        self.liked = self.missed = self.ads = 0
        self.likes_off = self.restarted = False
        self.since_check = 0
        self.grip = diary.record.get("grip", 1.0)  # how far lists really roll on this phone, compared to the formula
        self.above = None    # the author of a post so tall that its name is already off the screen
        self.aim = None      # what the last throw was aimed at, to correct the grip
        self.flips = True
        self.began = time.monotonic()
        self.goal = plan["feed"] + plan["reels"] + plan["search"]

    # Small steps

    def rest(self, least, most=None):
        if self.stop.wait(random.uniform(least, most or least)):
            raise Stopped

    def tap(self, node):
        x, y = node.middle
        wide, tall = (node.right - node.left) // 5, (node.bottom - node.top) // 5
        self.phone.tap(x + random.randint(-wide, wide), y + random.randint(-tall, tall))

    def swipe(self, start, end):
        width, height = self.phone.size
        x = width * random.uniform(0.45, 0.6)
        self.phone.swipe(x, height * start, x + width * random.uniform(-0.03, 0.03), height * end, random.randint(180, 280))

    def roll(self, way, target=None):
        """Throws the feed up by a part of the screen, the way a thumb does: a short flick, the rest is inertia."""
        width, height = self.phone.size
        way = max(0.08, min(0.95, way))
        length = way * height / self.grip
        drag = min(length * random.uniform(0.4, 0.55), height * 0.5)
        speed, rolling = throw(length - drag, self.phone.density)
        drag += self.phone.density / 20  # the first 8 dp only wake the list up
        start = height * random.uniform(0.7, 0.8)
        x = width * random.uniform(0.5, 0.75)
        self.phone.swipe(x, start, x + width * random.uniform(-0.06, 0.03), start - drag, max(60, int(drag / speed * 1000)))
        self.aim = (target.text or target.desc, target.top, length) if target else None
        self.rest(rolling + 0.15, rolling + 0.6)

    def measure(self, nodes):
        """Compares the last throw with where its target really is now."""
        if not self.aim:
            return
        (name, top, length), self.aim = self.aim, None
        now = next((node for node in nodes if node.id in IDS["author"] and (node.text or node.desc) == name), None)
        if now:
            seen = (top - now.top) / length
            self.grip += (seen - self.grip) * 0.5
        elif self.find(nodes, "like"):
            self.grip *= 1.2  # rolled past it
        self.grip = max(0.4, min(2.0, self.grip))
        with self.diary.lock:
            self.diary.record["grip"] = round(self.grip, 3)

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
                raise NeedsPerson("Instagram просит проверку: «%s». Пройди её сам на телефоне" % (check.text or check.desc)[:120])
            if package == PACKAGE and words & set(WORDS["login"]):
                raise NeedsPerson("В Instagram не выполнен вход. Войди на телефоне и запусти ещё раз")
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
        likes.sort(key=lambda node: node.top)
        like = likes[0]
        authors = sorted((node for node in nodes if node.id in IDS["author"]), key=lambda node: node.top)
        full = like.middle[0] > self.phone.size[0] * 0.75
        if full:
            return Post(nodes, like, authors[0] if authors else None, True)
        if authors and not self.above:
            # The buttons of the post before may still be in sight. The next one has its author above them.
            like = next((one for one in likes if one.top >= authors[0].top), like)
        above = [node for node in authors if node.top <= like.top] or ([self.above] if self.above else [])
        below = [node for node in authors if node.top > like.top]
        top = above[-1].top - height * 0.02 if above and above[-1] is not self.above else 0
        bottom = below[0].top - height * 0.02 if below else height * 0.92
        inside = [node for node in nodes if top <= node.middle[1] <= bottom and node.bottom - node.top < height * 0.9]
        if not authors:
            # Where posts begin is unknown, so only the caption under the buttons surely belongs to this one.
            inside = [node for node in inside if like.top - height * 0.02 <= node.middle[1] <= like.bottom + height * 0.08]
        post = Post(inside, like, above[-1] if above else None, False)
        post.below = below[0] if below else None
        width = self.phone.size[0]
        for node in inside:
            # Only a big picture above the buttons: «5 из 10» in a caption means something else.
            found = PHOTO.search(node.desc)
            if (found and node.right - node.left > width * 0.6 and node.bottom - node.top > height * 0.12
                    and node.bottom <= like.bottom and 1 <= int(found[1]) <= int(found[2]) and int(found[2]) > 1):
                post.photo = (node, int(found[1]), int(found[2]))
        return post

    def photos(self, post, score):
        """Goes through some photos of the post. Returns the post as it is now."""
        if not post.photo or not self.flips:
            return post
        node, number, total = post.photo
        # The closer to the topic, the more there is to look at.
        if score >= SURE:
            wanted = random.randint(2, 6)
        elif score >= MAYBE:
            wanted = random.randint(1, 2)
        else:
            wanted = 1 if random.random() < 0.3 else 0
        width, height = self.phone.size
        first = number
        # Never past the last one: there the same movement opens the messages.
        while number < min(total, first + wanted):
            y = (max(node.top, height * 0.12) + min(node.bottom, height * 0.88)) / 2 + height * random.uniform(-0.04, 0.04)
            self.phone.swipe(width * random.uniform(0.74, 0.84), y, width * random.uniform(0.18, 0.3),
                             y + height * random.uniform(-0.015, 0.015), random.randint(150, 260))
            self.rest(*((1.3, 2.8) if score >= SURE else (0.8, 1.6)))
            now = self.post(self.look())
            if not now or now.name != post.name:
                self.log("вместо следующего фото открылось что-то другое, фото больше не листаю")
                self.flips = False
                self.phone.key("BACK")
                self.rest(1)
                return self.post(self.look()) or post
            post = now
            if not now.photo or now.photo[1] <= number:
                break
            node, number, _ = now.photo
        if number > first:
            self.log("листал фото: %d из %d" % (number, total))
        return post

    @property
    def seen(self):
        return sum(seen for _, seen in self.counts.values())

    def progress(self):
        """How much of the run is behind, 0..1."""
        if self.plan["minutes"]:
            return min(1, (time.monotonic() - self.began) / (self.plan["minutes"] * 60))
        return min(1, self.seen / self.goal)

    def why_not(self, post, score):
        """A reason to leave the post without a like, or None."""
        if post.liked:
            return "уже с лайком"
        if self.likes_off or self.liked >= self.plan["max_likes"]:
            return "без лайка"
        if self.diary.today()["liked"] >= self.plan["day_likes"]:
            return "без лайка, на сегодня хватит"
        if not self.diary.may_like(post.name):
            return "без лайка, автора сегодня уже лайкал"
        # The likes are spread over the run. Only a post that is clearly the best may jump the queue.
        if self.plan["by_topic"] and score < 1.5 and self.liked >= self.plan["max_likes"] * (self.progress() + 0.25):
            return "без лайка, берегу на потом"
        return None

    def like(self, name, post, why, score):
        excuse = self.why_not(post, score)
        if excuse:
            self.log("%s: %s, %s" % (name, why, excuse))
            return
        self.tap(post.like)
        for wait in (0.7, 1.2):
            self.rest(wait)
            after = self.post(self.look())
            if after and after.liked:
                self.liked += 1
                self.missed = 0
                self.diary.liked(post.name)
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

    def collect(self, place, goal, until=None):
        """Goes through the posts. False when it ended before the goal. until is a moment to stop at."""
        name = NAMES[place]
        got = stuck = ads = blind = old = 0
        last = None
        signed = False
        while got < goal and not (until and time.monotonic() >= until):
            nodes = self.look()
            self.measure(nodes)
            post = self.post(nodes)
            signed = signed or any(node.id in IDS["author"] for node in nodes)
            # In the feed a post without its author on the screen is the rest of the one above.
            if not post or (signed and not post.full and not post.author):
                blind += 1
                if blind > 15:
                    self.log("%s: постов не видно, посмотрел %d из %d" % (name, got, goal))
                    return False
                if place == "reels" and blind % 3:
                    self.rest(0.8, 1.2)  # a reel is still loading
                else:
                    self.reach(nodes)
                continue
            blind = 0
            if last and post.key == last.key:
                stuck += 1
                if stuck == 1 and not post.full:
                    self.next(post)  # rolled less than expected
                elif stuck <= 2:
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
            if self.diary.seen_before(post.key):
                old += 1
                if old == 1:
                    self.log("%s: это уже видел раньше, листаю дальше" % name)
                if old > goal + 12:
                    self.log("%s: новых постов нет, посмотрел %d из %d" % (name, got, goal))
                    return False
                self.rest(0.4, 0.9)
                self.next(post)
                continue
            got += 1
            count = self.counts[place]
            count[1] += 1
            title = "%s %d" % (name, count[1])
            # Everything in search is close to the topic already, the caption may just not say so.
            score, why = self.taste.judge(post.words, MAYBE if place == "search" else 0)
            if score >= SURE:
                count[0] += 1
            with self.diary.lock:
                self.diary.today()["seen"] += 1
                self.taste.learn(post.words, post.name, place == "search")
            third = got % 3 == 0
            if not self.plan["by_topic"]:
                wanted, why = third, "третий" if third else "не третий"
            elif score < SURE and place == "search" and third and score > 0:
                wanted, why = True, "третий в поиске"
            else:
                wanted = score >= SURE
            # Watching to the end is a stronger sign of interest than a like.
            self.rest(*watching(score, post.words))
            # Each photo may have a description of its own, so from here on the post is what it is now.
            post = last = self.photos(post, score)
            if wanted:
                # The post is looked at again: in these seconds the screen may have moved.
                now = self.post(self.look())
                if now and now.key == post.key:
                    self.like(title, now, why, score)
                else:
                    self.log("%s: %s, пост сменился сам, без лайка" % (title, why))
            else:
                self.log("%s: %s" % (title, why))
            self.diary.keep()
            self.check_vpn()
            self.next(post)
        return True

    HEAD = 0.2  # where a post should begin

    def reach(self, nodes):
        """Brings up the post whose buttons are still below the screen."""
        height = self.phone.size[1]
        found = [node for node in nodes if node.id in IDS["author"]]
        target = max(found, key=lambda node: node.top) if found else None
        if target and target.top > height * 0.16:
            self.roll(target.top / height - 0.11, target)
            return
        # Its author is at the top and the buttons are still not here: a post taller than the screen.
        self.above = target or self.above
        self.roll(0.4)

    def next(self, post):
        self.above = None
        if post.full:
            self.swipe(0.78, 0.22)
            self.rest(0.9, 1.3)
            return
        # Without the next author in sight, the buttons just seen must at least leave the screen.
        height = self.phone.size[1]
        self.roll(post.below.top / height - self.HEAD if post.below else max(0.3, post.like.bottom / height - 0.05), post.below)

    # Search

    def query(self):
        """The person's searches in turn, then the first of them with a word that turned out to go with the topic."""
        known = self.plan["queries"]
        # A learned word alone would lead away: «бизнес» is not «нейросети бизнес».
        learned = ["%s %s" % (known[0], word) for word in self.taste.learned(SURE)
                   if word not in words_of(" ".join(known))][:2] if self.plan["by_topic"] else []
        options = known + learned
        return options[self.diary.turn(len(options))]

    def open_search(self):
        """Types the words and opens the first result. False when that did not work out."""
        query = self.query()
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
        left = self.plan["day_likes"] - self.diary.today()["liked"]
        if left < self.plan["max_likes"]:
            self.log("сегодня можно ещё лайков: %d" % max(0, left))
        self.log("открываю Instagram")
        self.enter()
        whole = self.wander() if self.plan["minutes"] else self.by_numbers()
        # A reel left open keeps playing, so the run ends on the feed.
        self.tab("feed")
        self.log("ушёл на ленту")
        if self.plan.get("leave"):
            # Between the runs of the persistent mode nothing plays, and the screen can go dark.
            self.phone.key("HOME")
        return whole

    def by_numbers(self):
        whole = True
        for place in ("feed", "reels"):
            if self.plan[place]:
                self.log(NAMES[place])
                self.tab(place)
                whole = self.collect(place, self.plan[place]) and whole
        left = self.plan["search"]
        # Several searches share the number, at least four posts each.
        parts = max(1, min(len(self.plan["queries"]), left // 4)) if left else 0
        for part in range(parts, 0, -1):
            goal = left // part
            left -= goal
            whole = self.open_search() and self.collect("search", goal) and whole
        return whole

    def wander(self):
        """Spends the given minutes where they do the most for the topic."""
        until = self.began + self.plan["minutes"] * 60
        can = {"feed", "reels"} | ({"search"} if self.plan["queries"] else set())
        blocks = {place: 0 for place in NAMES}
        whole = True
        here = None
        while can and time.monotonic() < until:
            shares = {place: self.share(place) for place in ("feed", "reels")}
            place = split_time(shares, blocks, can)
            if place != here or place == "search":
                self.log("%s. Темы пока: лента %d%%, рилсы %d%%" % (NAMES[place], shares["feed"] * 100, shares["reels"] * 100))
                if place != "search":
                    self.tab(place)
            here = place
            blocks[place] += 1
            if (place == "search" and not self.open_search()) or not self.collect(place, random.randint(4, 7), until):
                # Once more later would only waste the time.
                can.discard(place)
                here = None
                whole = False
        return whole

    def share(self, place):
        """How much of the topic is here: this run, with the last ones as a starting point."""
        on, seen = self.counts[place]
        before = self.diary.share(place)
        return (on + (0.2 if before is None else before) * 4) / (seen + 4)

    def total(self, head):
        on = sum(on for on, _ in self.counts.values())
        self.log("%s: посмотрел %d, по теме %d, лайков %d, рекламы %d" % (head, self.seen, on, self.liked, self.ads))
        parts = ["%s %d из %d" % (NAMES[place], *count) for place, count in self.counts.items() if count[1]]
        if parts and self.plan["by_topic"]:
            self.log("по теме: " + ", ".join(parts))
        words = self.taste.learned()
        if words:
            self.log("слова, которые идут с темой: " + ", ".join(words[:8]))


class Hands:
    """What a run may do with the phone."""

    def __init__(self, adb, serial, reader):
        self.adb, self.serial, self.reader = adb, serial, reader
        self.size = self.density = None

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

    def identity(self):
        """The same phone has different names in adb over the cable and over Wi-Fi."""
        return self.shell("getprop", "ro.serialno").strip() or self.serial

    def prepare(self):
        found = re.findall(r"size: (\d+)x(\d+)", self.shell("wm", "size"))
        if not found:
            raise Problem("Телефон не сказал размер экрана")
        self.size = tuple(int(value) for value in found[-1])
        found = re.findall(r"density: (\d+)", self.shell("wm", "density"))
        self.density = int(found[-1]) if found else round(self.size[0] / 1080 * 420)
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
            raise NeedsPerson("Instagram не установлен на этом телефоне")
        self.shell("am", "start", "-n", activity)

    def close(self, package):
        self.shell("am", "force-stop", package)

    def locked(self):
        state = self.shell("dumpsys", "window")
        return bool(re.search(r"(mDreamingLockscreen|mShowingLockscreen|isKeyguardShowing|KeyguardShowing|mKeyguardShowing)=true", state))

    def vpn(self):
        """A VPN app always gets a tun interface, the built-in IPsec gets ipsec."""
        return bool(re.search(r"\b(tun|ppp|ipsec|wg)\d+\s+inet6? ", self.shell("ip", "-o", "addr", "show", "up")))
