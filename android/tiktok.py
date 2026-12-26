"""One run through TikTok on Android: the recommendations and search, likes on the topic.

TikTok renames its ids from version to version, and its names of buttons differ between languages. So buttons are found by
where they stand, and what the like button is called is taken from the phone's own screen: see Heart. tiktok.json has the
names that are known beforehand, they only make it quicker.
"""

import re

from apps import TIKTOK
from instagram import Post, Run
from phone import Problem, plain
from taste import MAYBE, SURE

COUNT = re.compile(r"\d[\d.,\s]*(?:(?:[kmb]|тыс|тис|млн|млрд)\b\.?)?")  # «12,3 тыс.» under a button


def label(node):
    """The name of a button without its counter: «Like video. 12.3K likes» is «like video»."""
    before, *after = COUNT.split(plain(node.desc or ""), maxsplit=1)
    # What stands after a number changes with it: «1 лайк», «5 лайков».
    return (before.strip(" .,:;·-") or re.split(r"[.,;]\s", after[0])[-1].strip(" .,:;·-")) if after else before.strip(" .,:;·-")


class Heart:
    """What the like button is called on this phone, before and after a like. Kept in the memory.

    Nearly every video comes without our like, so the name seen under three authors in a row is the one before it.
    """

    ENOUGH, AGAIN = 3, 8  # for the first time, and to believe that it has changed

    def __init__(self, record):
        self.record = record
        for name, empty in (("off", None), ("on", []), ("seen", ["", []])):
            record.setdefault(name, empty)

    def meet(self, name, author):
        """Another video with a button of this name. True when that has settled what the button is called."""
        if name == self.record["off"] or name in self.record["on"]:
            self.record["seen"] = ["", []]
            return False
        seen, authors = self.record["seen"]
        if name != seen:
            authors = []
        if author not in authors:
            authors = authors + [author]
        self.record["seen"] = [name, authors]
        if len(authors) < (self.AGAIN if self.record["off"] is not None else self.ENOUGH):
            return False
        # The first time, or TikTok was updated or changed its language.
        self.record.update(off=name, on=[], seen=["", []])
        return True

    def doubt(self):
        """The button turned out to do something else, so it is learned anew."""
        self.record.update(off=None, on=[], seen=["", []])

    def about(self, name):
        """True: with a like, False: without, None: not known yet."""
        words = TIKTOK.words
        if name in words["liked"] or name in self.record["on"]:
            return True
        if name in words["like"]:
            return False
        if self.record["off"] is None:
            return None
        return name != self.record["off"]


class Video(Post):
    def __init__(self, nodes, like, author, name, caption, liked):
        super().__init__(TIKTOK, nodes, like, author, True)
        self.label, self.count = name, ""
        self.known = liked is not None
        self.liked = like.on or bool(liked)
        # Subtitles and hints come and go, the author and the caption stay.
        letters = re.sub(r"[\d\W_]+", " ", plain(caption)).strip()
        self.key = (self.name, (letters,) if letters else ())

    def same(self, other):
        return self.name == other.name if self.name else self.key == other.key


class Scroll(Run):
    """A warm-up of TikTok."""

    app = TIKTOK

    def __init__(self, phone, plan, log, stop, diary):
        super().__init__(phone, plan, log, stop, diary)
        self.heart = Heart(diary.record.setdefault("heart", {}))
        self.name = None  # of the like button that was seen last
        self.doubtful = False  # whether that one may be another button

    # What is where

    def buttons(self, nodes):
        """The buttons with counters along the right edge, from the top: likes, comments, favourites, shares."""
        width, height = self.phone.size
        edge = [node for node in nodes if node.middle[0] > width * 0.8 and node.right - node.left < width * 0.3
                and height * 0.25 < node.middle[1] < height * 0.92 and node.bottom - node.top < height * 0.16]
        found = []
        for count in sorted((node for node in edge if COUNT.fullmatch(plain(node.text or ""))), key=lambda node: node.top):
            if found and count.top < found[-1][1].bottom:
                continue
            others = [node for node in edge if node is not count and (node.click or node.desc)]
            around = [node for node in others if node.left <= count.middle[0] <= node.right and node.top < count.top
                      and node.bottom >= count.bottom - 2]
            above = [node for node in others if node.left <= count.middle[0] <= node.right
                     and -height * 0.01 <= count.top - node.bottom < height * 0.03]
            # The whole button when there is one, otherwise the picture over the number.
            near = sorted(around, key=lambda node: (not node.desc, node.bottom - node.top)) or sorted(above, key=lambda node: (not node.desc, -node.bottom))
            if near:
                found.append((near[0], count))
        return found

    def like_button(self, nodes):
        """The node to press, or None when this is not a video with its buttons."""
        words = self.app.words
        named = [node for node in nodes if node.middle[0] > self.phone.size[0] * 0.8 and label(node) in words["like"] + words["liked"]]
        if named:
            return named[0]
        found = self.buttons(nodes)
        # A video without likes may have no number there, and then the first number belongs to the comments. Its name tells
        # that. A button without a name tells nothing, so all four must be in place.
        if len(found) >= (2 if found and label(found[0][0]) else 4):
            return found[0][0]
        return None

    def unsure(self, nodes, like):
        """Whether there is a button with a word instead of a number above: that would be the like button with no likes."""
        name = label(like)
        if name and (name in self.app.words["like"] + self.app.words["liked"] + self.heart.record["on"] or name == self.heart.record["off"]):
            return False
        width, height = self.phone.size
        return any(node.text and not COUNT.fullmatch(plain(node.text)) and node.middle[0] > width * 0.8 and node.right - node.left < width * 0.3
                   and height * 0.25 < node.middle[1] < like.top for node in nodes)

    def tabs(self, nodes):
        """The row at the bottom, from the left: home, friends or shop, new video, inbox, profile."""
        width, height = self.phone.size
        low = sorted((node for node in nodes if node.click and node.middle[1] > height * 0.86 and node.right - node.left < width * 0.3),
                     key=lambda node: node.middle[0])
        for first in low:
            row = []
            for node in low:
                if abs(node.middle[1] - first.middle[1]) < height * 0.025 and (not row or node.middle[0] - row[-1].middle[0] > width * 0.1):
                    row.append(node)
            # Under a video opened from search there is a line for comments with a few buttons on the right.
            if len(row) >= 4 and row[0].middle[0] < width * 0.2 and row[1].middle[0] < width * 0.45 and row[-1].middle[0] > width * 0.8:
                return row
        return []

    def find(self, nodes, what):
        width, height = self.phone.size
        if what == "like":
            like = self.like_button(nodes)
            return [like] if like else []
        if what == "feed":
            return self.tabs(nodes)[:1] or super().find(nodes, what)
        if what == "search":
            corner = [node for node in nodes if node.middle[0] > width * 0.8 and height * 0.02 < node.middle[1] < height * 0.13
                      and node.right - node.left < width * 0.25]
            named = [node for node in corner if any(word in self.app.words["search"] for word in node.words)]
            return named or sorted((node for node in corner if node.click), key=lambda node: -node.middle[0])
        if what == "field":
            return [node for node in nodes if node.edit and node.middle[1] < height * 0.2]
        return super().find(nodes, what)

    # Videos

    def post(self, nodes):
        like = self.like_button(nodes)
        if not like:
            return None
        width, height = self.phone.size
        self.name = label(like)
        inside = [node for node in nodes if node.middle[0] < width * 0.8 and height * 0.12 < node.middle[1] < height * 0.93
                  and node.bottom - node.top < height * 0.5]
        author = next((node for node in inside if node.id in self.app.ids["author"] and node.words), None)
        if not author:
            # The picture of the author is over the like button.
            over = [node for node in nodes if node.middle[0] > width * 0.8 and node.desc and node.bottom <= like.top + height * 0.02
                    and like.top - node.bottom < height * 0.15]
            author = max(over, key=lambda node: len(node.desc), default=None)
        captions = [node.text or node.desc for node in inside if node.id in self.app.ids["caption"]]
        if not captions:
            captions = [node.text or node.desc for node in inside if node.middle[1] > height * 0.6 and node is not author and node.words]
        self.doubtful = self.unsure(nodes, like)
        video = Video(inside, like, author, self.name, max(captions, key=len, default=""),
                      None if self.doubtful else self.heart.about(self.name))
        video.count = next((plain(count.text) for button, count in self.buttons(nodes)[:1] if button is like), "")
        return video

    def fresh(self, post):
        """Learns the name of the like button from every new video."""
        if post.like.on or self.doubtful:
            return
        with self.diary.lock:
            if self.heart.meet(post.label, post.name) and not post.known:
                self.log("кнопку лайка узнал по месту на экране, у неё %s" % ("подпись «%s»" % post.label if post.label else "нет подписи"))

    def why_not(self, post, score):
        # Pressing a like that is already there would take it back.
        return super().why_not(post, score) if post.known or post.liked else "без лайка, пока присматриваюсь к кнопке"

    def took(self, before, after):
        # A button may change only in colour, and then the number under it still tells.
        numbers = before.count.isdigit() and after.count.isdigit()
        return after.liked or (numbers and int(after.count) == int(before.count) + 1)

    def like(self, name, post, why, score):
        liked, missed = self.liked, self.missed
        super().like(name, post, why, score)
        if self.liked > liked:
            if self.name != post.label and self.name not in self.app.words["liked"] + self.heart.record["on"]:
                with self.diary.lock:
                    self.heart.record["on"] = (self.heart.record["on"] + [self.name])[-4:]
        elif self.missed > missed:
            now = self.post(self.look())
            if not now or not now.same(post):
                self.likes_off = True
                with self.diary.lock:
                    self.heart.doubt()
                self.log("вместо лайка открылось другое, дальше только смотрю. Проверь на телефоне, что в TikTok выполнен вход")
                self.phone.key("BACK")
                self.rest(1)

    def watching(self, score, words):
        """How long a video is watched means more to TikTok than likes, so the topic gets the time and the rest does not."""
        if score >= SURE:
            return 6, 13
        return (2.5, 5) if score >= MAYBE else (0.6, 1.4)

    def photos(self, post, score):
        return post  # TikTok goes through the photos itself

    # Around

    def blank(self, place, times, nodes):
        live = any(node.id in self.app.ids["live"] or any(word in self.app.words["live"] for word in node.words)
                   for node in nodes if node.middle[1] > self.phone.size[1] * 0.12)
        if not self.seen and times >= 9:
            says = [text for node in nodes for text in (node.text or node.desc,) if text][:6]
            raise Problem("Не вижу в TikTok видео с кнопками. На экране: «%s». Открой TikTok на телефоне и убери то, что поверх "
                          "видео. Если там обычное видео, нажми «Что видит программа» и пришли файл" % "», «".join(says)[:300])
        if times % 3 == 1 and not live:
            self.rest(0.8, 1.2)  # still loading
        elif times % 5 == 0 and not live:
            self.phone.key("BACK")  # a window over the video
            self.rest(0.9)
        else:
            if times <= 2:
                self.log("эфир, пропускаю" if live else "видео без кнопок, похоже на эфир или вставку, листаю дальше")
            self.swipe(0.78, 0.22)
            self.rest(0.8, 1.2)

    def home(self):
        """The screen with the tabs. It is under everything else, so «back» leads there."""
        for _ in range(7):
            nodes = self.look()
            if self.find(nodes, "feed"):
                return nodes
            self.phone.key("BACK")
            self.rest(0.9)
        raise Problem("Не добрался до главного экрана TikTok. Нажми «Что видит программа» и пришли файл")

    def tab(self, name):
        found = self.find(self.home(), name)
        if not found:
            raise Problem("Не нашёл «%s» в TikTok. Нажми «Что видит программа» и пришли файл" % self.app.places[name])
        self.tap(found[0])
        self.rest(1, 1.5)

    def leave(self):
        # TikTok plays for as long as it is open.
        self.phone.key("HOME")
        self.log("вышел на рабочий стол, чтобы видео не играло")

    def open_search(self):
        query = self.query()
        self.log("поиск: " + query)
        glass = self.find(self.home(), "search")
        if not glass:
            self.log("поиск пропускаю: не нашёл лупу")
            return False
        self.tap(glass[0])
        self.rest(1.2)
        field = self.find(self.look(), "field")
        if not field:
            self.log("поиск пропускаю: не нашёл поле поиска")
            return False
        if not field[0].focus:
            self.tap(field[0])
            self.rest(0.6)
        if not self.phone.type(query):
            self.log("поиск пропускаю: слова не набрались")
            return False
        self.rest(1.2)
        nodes = self.look()
        field = self.find(nodes, "field")
        offered = [node for node in nodes if not node.edit and plain(query) in node.words and field and node.top >= field[0].bottom]
        if offered:
            self.tap(offered[0])
        else:
            self.phone.key("ENTER")
        self.rest(2.2, 2.8)
        nodes = self.look()
        field = self.find(nodes, "field")
        if field and not self.tiles(nodes):
            # Not every keyboard sends a search by Enter. The button for it is at the end of the same line.
            beside = [node for node in nodes if node.click and node.left >= field[0].right - 5
                      and field[0].top - 20 <= node.middle[1] <= field[0].bottom + 20]
            if beside:
                self.tap(max(beside, key=lambda node: node.middle[0]))
                self.rest(2.2, 2.8)
                nodes = self.look()
        # The common results begin with people and hashtags, and those do not open as videos.
        videos = [node for node in nodes if any(word in self.app.words["videos"] for word in node.words) and node.middle[1] < self.phone.size[1] * 0.25]
        if videos:
            self.tap(videos[0])
            self.rest(1.5, 2)
        for number in range(4):
            tiles = self.tiles(self.look())
            if not tiles:
                self.rest(1.2)
                continue
            self.tap(tiles[min(number, len(tiles) - 1)])
            self.rest(1.8, 2.4)
            nodes = self.look()
            if self.find(nodes, "like"):
                self.log("поиск: слова набраны, видео открыто")
                return True
            if not self.tiles(nodes):
                self.phone.key("BACK")
                self.rest(1)
        self.log("поиск пропускаю: ни один результат не открылся")
        return False
