"""One run through Instagram on Android: feed, reels, search, likes on the topic. tiktok.py builds on it.

Buttons are found by their ids and names from instagram.json, not by their place on the screen.
"""

import math
import random
import re
import subprocess
import threading
import time

from apps import INSTAGRAM
from phone import Problem, explain, own_key, plain
from taste import MAYBE, SURE, split_time, watching, words_of

PHOTO = re.compile(r"(?<!\d)(\d{1,2})\s*(?:%s)\s*(\d{1,2})(?!\d)" % "|".join(re.escape(word) for word in INSTAGRAM.words["of"]))
KEY = re.compile(r"(?<![0-9A-F:])(?:[0-9A-F]{2}:){15}[0-9A-F]{2}(?![0-9A-F:])")


class Stopped(Exception):
    pass


class Limited(Problem):
    """The app itself asked to stop."""


class NeedsPerson(Problem):
    """Waiting will not help, only the owner can."""


class Post:
    """What is known about the post on the screen."""

    def __init__(self, app, nodes, like, author, full):
        self.like = like
        self.full = full
        self.below = None  # the author of the next post, if on the screen
        self.photo = None  # (node, number, of how many) when there are several photos
        texts = [value for node in nodes for value in (node.text, node.desc) if value]
        self.words = [word for text in texts for word in words_of(text)]
        self.author = author
        self.name = plain(author.text or author.desc) if author else ""
        self.ad = any(part in app.words["ad"] for node in nodes for word in node.words for part in re.split(r"\s*[·•|]\s*", word))
        self.liked = like.on or any(word in app.words["liked"] for word in like.words)
        # Counters, timers and the like button change on their own. Letters of the longest texts do not.
        own = [plain(text) for text in texts if plain(text) not in app.words["like"] + app.words["liked"]]
        steady = sorted({re.sub(r"[\d\W_]+", " ", text).strip() for text in own}, key=lambda text: (-len(text), text))
        self.key = (self.name, tuple(steady[:3]))

    def same(self, other):
        """Whether it is the post seen a moment ago."""
        return self.key == other.key


def rolls(speed, density):
    """(pixels, seconds) a list goes on for after a finger has left it at that many pixels a second.

    This is the formula of Android's own OverScroller.
    """
    friction = 0.015 * 9.80665 * 39.37 * density * 0.84
    power = math.log(0.78) / math.log(0.9)
    pace = math.log(0.35 * max(speed, 1) / friction) / (power - 1)
    return friction * math.exp(pace * power), math.exp(pace)


class Walker:
    """Whoever goes through an app on the phone: waits, presses, finds, and notices when it must not go on."""

    app = INSTAGRAM
    ANSWER = 120  # seconds for the person to answer Android's question

    def __init__(self, phone, plan, log, stop, diary):
        """phone is a Hands object, plan is a dict, log takes a line, stop is an Event, diary remembers."""
        self.phone, self.plan, self.log, self.stop, self.diary = phone, plan, log, stop, diary
        self.sure = False  # that the app on the screen is ours and not another copy of it on this phone

    def mine(self):
        """The markup of the screen is the same for the main app and a clone, so Android is asked."""
        seen = self.phone.mine()
        if seen is None and self.phone.user is not None:
            raise Problem("Телефон не говорит, какой из его %s открыт, поэтому ничего не нажимаю" % self.app.title)
        return seen is not False

    def start(self):
        """The first lines of the log."""

    def go(self):
        """Does the whole work. Returns False when a part was skipped."""
        raise NotImplementedError

    def total(self, head):
        """The last lines of the log, whatever happened."""

    def remember(self):
        """Puts the outcome into the diary."""

    def rest(self, least, most=None):
        if self.stop.wait(random.uniform(least, most or least)):
            raise Stopped

    def tap(self, node):
        x, y = node.middle
        wide, tall = (node.right - node.left) // 5, (node.bottom - node.top) // 5
        self.phone.tap(x + random.randint(-wide, wide), y + random.randint(-tall, tall))

    def find(self, nodes, what):
        """By id, and by the exact name when the app has renamed its ids."""
        ids, words = self.app.ids.get(what, set()), self.app.words
        found = [node for node in nodes if node.id in ids]
        if not found and what in words:
            found = [node for node in nodes if any(word in words[what] for word in node.words)]
            if what in self.app.places:
                # The names of the tabs are common words, so only the bottom row counts.
                found = [node for node in found if node.middle[1] > self.phone.size[1] * 0.88]
            if what == "like":
                found = [node for node in found if node.right - node.left < self.phone.size[0] * 0.25]
        return found

    def guard(self, nodes):
        """Raises when the app itself says that going on makes no sense."""
        words, title = self.app.words, self.app.title
        if any(word in words["login"] for node in nodes for word in node.words):
            raise NeedsPerson("В %s не выполнен вход. Войди на телефоне и запусти ещё раз" % title)
        # A post may say "try again later" too. A window that says it covers the like button and the tabs.
        if self.find(nodes, "like") or self.find(nodes, "feed"):
            return
        for node in nodes:
            for word in node.words:
                if any(word.startswith(one) for one in words["limited"]):
                    raise Limited("%s ограничил действия: «%s». Дай аккаунту отдохнуть, хотя бы сутки"
                                  % (title, (node.text or node.desc)[:120]))
                if any(one in word for one in words["check"]):
                    raise NeedsPerson("%s просит проверку: «%s». Пройди её сам на телефоне" % (title, (node.text or node.desc)[:120]))

    def debugging(self, package, nodes):
        """Android's question whether to allow debugging lies over everything. Answering it is up to the person."""
        def asks(package, nodes):
            return package == "com.android.systemui" and any(one in word for node in nodes for word in node.words for one in ("отладк", "debugging"))

        if not asks(package, nodes):
            return False
        text = " ".join(node.text for node in nodes if node.text)
        self.log("поверх всего окно Android: «%s». Поставь галочку «Всегда разрешать» и нажми «Разрешить», я подожду"
                 % next(node.text for node in nodes for word in node.words if "отладк" in word or "debugging" in word)[:80])
        key, own = KEY.search(text), own_key()
        if key and own:
            self.log("спрашивает этот же компьютер. Похоже, он подключился заново, а в прошлый раз галочки не было" if key[0] == own else
                     "отпечаток ключа не от этого компьютера: спрашивает другой компьютер или программа. Если не знаешь, кто это, не разрешай")
        limit = time.monotonic() + self.ANSWER
        while time.monotonic() < limit:
            self.rest(2)
            if not asks(*self.phone.read()):
                self.log("окно закрылось, продолжаю")
                return True
        self.log("ответа не дождался, закрываю окно без разрешения")
        self.phone.key("BACK")
        self.rest(1)
        return True

    def refusal(self, nodes):
        """The button that closes a window put on top."""
        return next((node for node in nodes for word in node.words if word in self.app.words["refuse"]), None)

    def require_vpn(self):
        if not self.phone.vpn():
            self.phone.close()
            if self.phone.user is not None:
                raise Problem("Этот %s идёт мимо VPN, поэтому закрыт. У клона свой профиль Android, и VPN из основного "
                              "профиля на него обычно не действует" % self.app.title)
            raise Problem("VPN на телефоне выключен, %s закрыт. Включи приложение с прокси и запусти ещё раз" % self.app.title)


class Run(Walker):
    """A warm-up."""

    def __init__(self, phone, plan, log, stop, diary):
        super().__init__(phone, plan, log, stop, diary)
        self.taste = diary.taste(plan["topic"], plan["skip"])
        self.counts = {place: [0, 0] for place in self.app.places}  # posts on the topic, posts
        self.liked = self.missed = self.ads = 0
        self.likes_off = self.restarted = False
        self.since_check = 0
        # How far lists really roll on this phone, compared to the formula, and how many times that was measured.
        self.grip, self.known = diary.record.get("roll", (1.0, 0))
        self.above = None    # the author of a post so tall that its name is already off the screen
        self.aim = None      # what the last throw was aimed at, to correct the grip and to notice a skipped post
        self.flips = True
        self.began = time.monotonic()
        self.goal = sum(plan[place] for place in self.app.places)

    # Small steps

    def swipe(self, start, end):
        width, height = self.phone.size
        x = width * random.uniform(0.45, 0.6)
        self.phone.swipe(x, height * start, x + width * random.uniform(-0.03, 0.03), height * end, random.randint(180, 280))

    def roll(self, way, target=None):
        """Throws the feed by a part of the screen, up when way is positive: a short flick, the rest is inertia."""
        width, height = self.phone.size
        length = max(0.08, min(0.95, abs(way))) * height
        # Under the finger the list moves exactly as far as the finger, only the rolling after it differs between
        # phones. Until that is measured, the finger moves a little longer and does most of the way itself.
        hold = random.uniform(0.15, 0.22) if self.known >= 2 else random.uniform(0.32, 0.4)
        slow, fast = 100, 20000
        for _ in range(30):
            speed = (slow + fast) / 2
            drag = min(speed * hold, height * 0.5)
            glide, rolling = rolls(speed, self.phone.density)
            slow, fast = (slow, speed) if drag + glide * self.grip > length else (speed, fast)
        up = 1 if way > 0 else -1
        start = height * (random.uniform(0.7, 0.8) if way > 0 else random.uniform(0.25, 0.32))
        x = width * random.uniform(0.5, 0.75)
        slop = self.phone.density / 20  # the first 8 dp only wake the list up
        self.phone.swipe(x, start, x + width * random.uniform(-0.06, 0.03), start - up * (drag + slop),
                         max(60, int((drag + slop) / speed * 1000)))
        self.aim = (target.text or target.desc, target.top, drag, glide) if target else None
        self.rest(rolling + 0.05, rolling + 0.25)

    def measure(self, nodes):
        """Compares the last throw with where its target really is now. False when the target was rolled past."""
        if not self.aim:
            return True
        (name, top, drag, glide), self.aim = self.aim, None
        now = next((node for node in nodes if node.id in self.app.ids["author"] and (node.text or node.desc) == name), None)
        if not now:
            if not self.find(nodes, "like"):
                return True
            self.learn_grip(max(self.grip * 1.3, (top - drag) / glide))
            return False
        # A short roll says little: a few pixels of error would look like a different phone.
        if glide > self.phone.size[1] * 0.04:
            self.learn_grip((top - now.top - drag) / glide)
        return True

    def learn_grip(self, seen):
        seen = max(0.3, min(4.0, seen))
        self.grip += (seen - self.grip) * (1 if not self.known else 0.5 if self.known < 3 else 0.25)
        self.known += 1
        with self.diary.lock:
            self.diary.record["roll"] = (round(self.grip, 3), min(self.known, 100))

    def back(self, name, nodes):
        """Returns to a post the feed has rolled past, as a person would. Gives the screen as it is then."""
        for _ in range(3):
            self.roll(-0.5)
            nodes = self.look()
            if any(node.id in self.app.ids["author"] and (node.text or node.desc) == name for node in nodes):
                self.log("пролистнул лишнее, вернулся")
                break
        return nodes

    def look(self):
        """The nodes on the screen, with whatever was put on top already closed."""
        gone = 0
        for _ in range(8):
            if self.stop.is_set():
                raise Stopped
            package, nodes = self.phone.read()
            ours = package == self.phone.package
            if ours and not self.sure:
                self.sure = self.mine()
                if not self.sure:
                    self.log("на экране другой %s этого телефона, открываю свой" % self.app.title)
                    self.phone.open()
                    self.rest(2, 2.5)
                    continue
            if ours:
                self.guard(nodes)
            refuse = self.refusal(nodes)
            if refuse and (not ours or not self.find(nodes, "like")):
                self.log("закрываю окно: «%s»" % (refuse.text or refuse.desc))
                self.tap(refuse)
                self.rest(0.8)
                continue
            if ours and nodes:
                return nodes
            if package == "com.android.systemui" and self.phone.locked():
                raise Problem("Телефон заблокирован. Разблокируй экран и запусти ещё раз")
            if self.debugging(package, nodes):
                continue
            gone += 1
            if gone == 3:
                over = next((node.text for node in nodes if len(node.text) > 5), "")
                self.log("на экране не %s (%s%s), открываю его снова"
                         % (self.app.title, package or "пусто", over and ", «%s»" % over[:50]))
                self.sure = False
                self.phone.open()
            self.rest(1.2)
        raise Problem("%s не остаётся на экране. Посмотри, что поверх него" % self.app.title)

    def tab(self, name):
        for attempt in range(3):
            found = self.find(self.look(), name)
            if found:
                self.tap(found[-1])
                self.rest(0.8, 1.2)
                return
            # A post opened over the tabs hides them.
            self.phone.key("BACK")
            self.rest(0.9)
        raise Problem("Не нашёл вкладку «%s». Нажми «Что видит программа» и пришли файл" % self.app.places[name])

    # Posts

    def post(self, nodes):
        """The post to deal with, or None when no like button is in reach."""
        height = self.phone.size[1]
        likes = [node for node in self.find(nodes, "like") + [n for n in nodes if any(w in self.app.words["liked"] for w in n.words)]
                 if height * 0.12 < node.middle[1] < height * 0.92]
        if not likes:
            return None
        likes.sort(key=lambda node: node.top)
        like = likes[0]
        authors = sorted((node for node in nodes if node.id in self.app.ids["author"]), key=lambda node: node.top)
        full = like.middle[0] > self.phone.size[0] * 0.75
        if full:
            return Post(self.app, nodes, like, authors[0] if authors else None, True)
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
        post = Post(self.app, inside, like, above[-1] if above else None, False)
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
            self.rest(*((0.5, 1.1) if score >= SURE else (0.35, 0.7)))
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

    def fresh(self, post):
        """Called once for every new post."""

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

    def took(self, before, after):
        """Whether the like is there."""
        return after.liked

    def like(self, name, post, why, score):
        excuse = self.why_not(post, score)
        if excuse:
            self.log("%s: %s, %s" % (name, why, excuse))
            return
        if not self.mine():
            self.sure = False
            self.log("%s: %s, без лайка, на экране другой %s" % (name, why, self.app.title))
            return
        self.tap(post.like)
        for wait in (0.4, 1.2):
            self.rest(wait)
            after = self.post(self.look())
            if after and self.took(post, after):
                self.liked += 1
                self.missed = 0
                self.diary.liked(post.name)
                self.log("%s: %s, лайк" % (name, why))
                if self.liked == self.plan["max_likes"]:
                    self.log("лайков уже %d, это предел, дальше только смотрю" % self.liked)
                return
        self.missed += 1
        self.log("%s: %s, лайк не встал" % (name, why))
        # Likes can be dropped without a word. Pressing on would only make it worse.
        if self.missed == 3:
            self.likes_off = True
            self.log("три лайка подряд не встали, дальше только смотрю")

    def collect(self, place, goal, until=None):
        """Goes through the posts. False when it ended before the goal. until is a moment to stop at."""
        name = self.app.places[place]
        got = stuck = ads = blind = old = 0
        last = None
        signed = False
        while got < goal and not (until and time.monotonic() >= until):
            nodes = self.look()
            aimed = self.aim and self.aim[0]
            if not self.measure(nodes):
                nodes = self.back(aimed, nodes)
            post = self.post(nodes)
            signed = signed or any(node.id in self.app.ids["author"] for node in nodes)
            # In the feed a post without its author on the screen is the rest of the one above.
            if not post or (signed and not post.full and not post.author):
                blind += 1
                if blind > 15:
                    self.log("%s: постов не видно, посмотрел %d из %d" % (name, got, goal))
                    return False
                self.blank(place, blind, nodes)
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
                    self.log("не листается, перезапускаю " + self.app.title)
                    self.restarted = True
                    self.phone.close()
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
                self.rest(0.15, 0.4)
                self.next(post)
                continue
            if self.diary.seen_before(post.key):
                old += 1
                if old == 1:
                    self.log("%s: это уже видел раньше, листаю дальше" % name)
                if old > goal + 12:
                    self.log("%s: новых постов нет, посмотрел %d из %d" % (name, got, goal))
                    return False
                self.rest(0.1, 0.3)
                self.next(post)
                continue
            got += 1
            self.fresh(post)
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
            self.rest(*self.watching(score, post.words))
            # Each photo may have a description of its own, so from here on the post is what it is now.
            post = last = self.photos(post, score)
            if wanted:
                # The post is looked at again: in these seconds the screen may have moved.
                now = self.post(self.look())
                if now and now.same(post):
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

    def watching(self, score, words):
        return watching(score, words)

    def blank(self, place, times, nodes):
        """What to do when there is no post on the screen, for the first time or again."""
        if place == "reels" and times % 3:
            self.rest(0.8, 1.2)  # a reel is still loading
        else:
            self.reach(nodes)

    def reach(self, nodes):
        """Brings up the post whose buttons are still below the screen."""
        height = self.phone.size[1]
        found = [node for node in nodes if node.id in self.app.ids["author"]]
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
            self.rest(0.6, 0.9)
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
        offered = [node for node in nodes if node.id in self.app.ids["suggestion"] and wanted in node.words]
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
        named = [node for node in nodes if node.id in self.app.ids.get("tile", ())]
        found = [node for node in named or nodes
                 if (named or node.click) and node.top > height * 0.1 and node.bottom < height * 0.93
                 and width * 0.25 < node.right - node.left < width * 0.7
                 and height * 0.08 < node.bottom - node.top < height * 0.6]
        return sorted(found, key=lambda node: (node.top, node.left))

    # The whole

    def start(self):
        plan = self.plan
        self.log("старт: сам решаю, %d мин" % plan["minutes"] if plan["minutes"]
                 else "старт: " + ", ".join("%s %d" % (name, plan[place]) for place, name in self.app.places.items()))
        self.log("лайки по теме: %s, не больше %d" % (", ".join(plan["topic"]), plan["max_likes"]) if plan["by_topic"]
                 else "лайк на каждый третий, не больше %d" % plan["max_likes"])

    def remember(self):
        self.diary.finish(self.counts, self.liked)

    def check_vpn(self):
        if not self.plan["need_vpn"]:
            return
        self.since_check += 1
        if self.since_check >= 5:
            self.since_check = 0
            self.require_vpn()

    def enter(self):
        self.sure = False
        self.phone.open()
        self.rest(2.5, 3.2)

    def go(self):
        self.began = time.monotonic()
        self.phone.prepare()
        if self.plan["need_vpn"]:
            self.require_vpn()
            self.log("VPN на телефоне включён")
        left = self.plan["day_likes"] - self.diary.today()["liked"]
        if left < self.plan["max_likes"]:
            self.log("сегодня можно ещё лайков: %d" % max(0, left))
        self.log("открываю " + self.app.title)
        self.enter()
        whole = self.wander() if self.plan["minutes"] else self.by_numbers()
        self.leave()
        return whole

    def leave(self):
        # A reel left open keeps playing, so the run ends on the feed.
        self.tab("feed")
        self.log("ушёл на ленту")
        if self.plan.get("leave"):
            # Between the runs of the persistent mode nothing plays, and the screen can go dark.
            self.phone.key("HOME")

    def homes(self):
        """Where posts come by themselves."""
        return [place for place in self.app.places if place != "search"]

    def by_numbers(self):
        whole = True
        for place in self.homes():
            if self.plan[place]:
                self.log(self.app.places[place])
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
        can = set(self.homes()) | ({"search"} if self.plan["queries"] else set())
        blocks = {place: 0 for place in self.app.places}
        whole = True
        here = None
        while can and time.monotonic() < until:
            shares = {place: self.share(place) for place in self.homes()}
            place = split_time(shares, blocks, can)
            if place != here or place == "search":
                self.log("%s. Темы пока: %s" % (self.app.places[place], ", ".join(
                    "%s %d%%" % (self.app.places[home], share * 100) for home, share in shares.items())))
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
        parts = ["%s %d из %d" % (self.app.places[place], *count) for place, count in self.counts.items() if count[1]]
        if parts and self.plan["by_topic"]:
            self.log("по теме: " + ", ".join(parts))
        words = self.taste.learned()
        if words:
            self.log("слова, которые идут с темой: " + ", ".join(words[:8]))


class Hands:
    """What a run may do with the phone."""

    PATIENCE = 300  # seconds for the phone to come back after a broken connection

    def __init__(self, adb, serial, reader, user=None, app=INSTAGRAM, package=None, where=None, log=None, stop=None):
        """user is the number of the Android user where a clone of the app lives, None means the main one.

        where tells how adb calls the phone now, the state it is in, and whether two versions of adb quarrel.
        """
        self.adb, self.serial, self.reader, self.user = adb, serial, reader, user
        self.where, self.log, self.stop = where, log or (lambda line: None), stop or threading.Event()
        self.app, self.package = app, package or app.packages[0]
        self.whose = () if user is None else ("--user", user)
        self.main = 0
        self.explained = False  # whether the log already tells why the cable breaks
        self.size = self.density = None

    def shell(self, *words, **options):
        """Again after a broken connection. A press is repeated only if the phone never got it."""
        press = words[0] == "input"
        for wait in (2, 4, 0):
            try:
                return self.adb.shell(self.serial, *words, **options)
            except Problem as problem:
                if problem.lost and self.where and wait:
                    self.back(problem)
                    if press and not problem.unsent:
                        return ""  # it may have come through, and what is on the screen next will tell
                    continue
                if not (problem.unsent if press else problem.retry) or not wait:
                    raise
            time.sleep(wait)

    def back(self, problem):
        """Waits until the phone is back after a broken connection. It may come back under another address."""
        began, told = time.monotonic(), set()

        def tell(what, line):
            if what not in told:
                told.add(what)
                self.log(line)

        while time.monotonic() - began < self.PATIENCE:
            if self.stop.wait(1):
                raise Stopped
            address, condition, clash = self.where()
            if address and condition == "device":
                try:
                    self.adb.shell(address, "echo", "here", timeout=5)
                except Problem:
                    pass
                else:
                    cable = not re.search(r":|_adb-tls", self.serial + address)
                    self.serial = self.reader.serial = address
                    self.reader.close()
                    if told:
                        self.log("телефон снова на связи, продолжаю")
                    if cable and (told or not self.explained):
                        self.explained = True
                        # The break itself may have been noticed late.
                        lost = self.adb.outages(address, time.monotonic() - began + 45)
                        if lost:
                            self.log("у телефона пропадало и питание, раз: %d. Это кабель, разъём, разветвитель или порт. "
                                     "Без кабеля: «Подключить телефон», «На Wi-Fi»" % lost)
                        elif lost == 0:
                            self.log("связь по кабелю моргнула, а питание не пропадало. Если повторяется, перейди на Wi-Fi: "
                                     "«Подключить телефон», «На Wi-Fi»")
                    if told:
                        for words in (("input", "keyevent", "KEYCODE_WAKEUP"), ("wm", "dismiss-keyguard")):
                            try:
                                self.adb.shell(address, *words)
                            except Problem:
                                pass
                    return
            if time.monotonic() - began > 3:
                tell("lost", "связь с телефоном оборвалась, жду его до %d минут" % (self.PATIENCE // 60))
                if condition == "unauthorized":
                    tell("asks", "телефон заново просит разрешить отладку. Поставь галочку «Всегда разрешать отладку с этого "
                                 "компьютера» и нажми «Разрешить», тогда больше не спросит")
                if clash:
                    tell("clash", "связь рвёт вторая программа с другой версией adb на этом компьютере. Закрой её")
        if self.where()[1] == "unauthorized":
            raise explain("device unauthorized", "")
        raise Problem("Связь с телефоном оборвалась и за %d минут не вернулась" % (self.PATIENCE // 60), True, lost=True)

    def push(self, file, place, timeout=60):
        """Copies a file to the phone. A big one takes a while, so it can be stopped on the way."""
        for wait in (True, True, False):
            process = self.adb.start("push", str(file), place, serial=self.serial, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            limit = time.monotonic() + timeout
            said = None
            while said is None:
                try:
                    said = process.communicate(timeout=0.5)[0].decode("utf-8", "replace")
                except subprocess.TimeoutExpired:
                    if self.stop.is_set() or time.monotonic() > limit:
                        process.kill()
                        process.communicate()
                        if self.stop.is_set():
                            raise Stopped
                        raise Problem("Файл не скопировался на телефон за %d с" % timeout, True)
            if not process.returncode:
                return
            problem = explain(said, "Не смог передать файл на телефон")
            if not (problem.lost and self.where and wait):
                raise problem
            self.back(problem)

    def being_read(self):
        """Whether somebody already reads this phone's screen: a second reader would only kill the first."""
        try:
            return bool(re.search(r"app_process\S*\s+/\s+Reader\b", self.shell("ps", "-A", "-o", "ARGS")))
        except Problem as problem:
            if problem.retry and problem.unsent:
                raise
            return False  # an old phone whose ps knows nothing of this

    def prepare(self):
        found = re.findall(r"size: (\d+)x(\d+)", self.shell("wm", "size"))
        if not found:
            raise Problem("Телефон не сказал размер экрана")
        self.size = tuple(int(value) for value in found[-1])
        found = re.findall(r"density: (\d+)", self.shell("wm", "density"))
        self.density = int(found[-1]) if found else round(self.size[0] / 1080 * 420)
        try:
            self.main = int(self.shell("am", "get-current-user"))
        except ValueError:
            pass
        self.key("WAKEUP")
        try:
            self.adb.shell(self.serial, "wm", "dismiss-keyguard")
        except Problem:
            pass

    def read(self):
        for wait in (True, True, False):
            try:
                return self.reader.read()
            except Problem as problem:
                if not (problem.lost and self.where and wait):
                    raise
                self.back(problem)

    def type(self, text):
        try:
            return self.reader.type(text)
        except Problem as problem:
            if not (problem.lost and self.where):
                raise
            self.back(problem)
            return False

    def tap(self, x, y):
        self.shell("input", "tap", int(x), int(y))

    def swipe(self, x1, y1, x2, y2, long):
        self.shell("input", "swipe", int(x1), int(y1), int(x2), int(y2), long)

    def key(self, name):
        self.shell("input", "keyevent", "KEYCODE_" + name)

    def hide_keyboard(self):
        """Only when it is really there: otherwise the same key would leave the screen."""
        if re.search(r"mInputShown=true", self.shell("dumpsys", "input_method")):
            self.key("BACK")

    def open(self):
        try:
            found = self.shell("cmd", "package", "resolve-activity", "--brief", *self.whose, "-c", "android.intent.category.LAUNCHER", self.package)
        except Problem as problem:
            if problem.retry:
                raise
            found = ""
        activity = next((line.strip() for line in reversed(found.splitlines()) if line.strip().startswith(self.package + "/")), None)
        if not activity:
            raise NeedsPerson(("%s не установлен на этом телефоне" if self.user is None else "Этого клона %s на телефоне больше нет") % self.app.title)
        self.shell("am", "start", *self.whose, "-n", activity)

    def close(self):
        # Without a user Android would close every copy of the app.
        self.shell("am", "force-stop", *(self.whose or ("--user", "current")), self.package)

    def mine(self):
        """Whether what is in front runs in our Android user. None when the phone does not tell."""
        state = self.shell("dumpsys", "activity", "activities")
        for name in ("topResumedActivity", "ResumedActivity"):
            seen = re.search(name + r"[:=]\s*ActivityRecord\{\S+ u(\d+) ", state)
            if seen:
                return int(seen[1]) == (self.main if self.user is None else self.user)
        return None

    def locked(self):
        state = self.shell("dumpsys", "window")
        return bool(re.search(r"(mDreamingLockscreen|mShowingLockscreen|isKeyguardShowing|KeyguardShowing|mKeyguardShowing)=true", state))

    def vpn(self):
        """A VPN app always gets a tun interface, the built-in IPsec gets ipsec."""
        if self.user is not None:
            return self.vpn_covers()
        return bool(re.search(r"\b(tun|ppp|ipsec|wg)\d+\s+inet6? ", self.shell("ip", "-o", "addr", "show", "up")))

    def vpn_covers(self):
        """A VPN serves the Android users it was made for, so for a clone the routes are looked at."""
        said = self.shell("pm", "list", "packages", "-U", *self.whose, self.package)
        uid = next((int(number) for name, number in re.findall(r"package:(\S+) uid:(\d+)", said) if name == self.package), None)
        ranges = re.findall(r"uidrange (\d+)-(\d+) lookup (?:tun|ppp|ipsec|wg)\d", self.shell("ip", "rule"))
        return uid is not None and any(int(first) <= uid <= int(last) for first, last in ranges)
