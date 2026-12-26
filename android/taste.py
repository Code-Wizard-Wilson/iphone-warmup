"""What stays between runs: posts already seen, likes of the day, and words learned about the topic.

Everything is on this computer, in memory.json. Nothing here knows about the phone's screen.
"""

import hashlib
import json
import math
import os
import re
import threading
import time

from phone import Problem, plain

# Words that never make a topic.
SMALL = set("""и в во на с со к ко о об по из за для от до не ни как что это или но а же бы ли то так там тут где когда
если уже еще все всё вот мы вы ты он она они мой моя мои твой ваш наш его ее их меня тебя вам нам мне себя свой который
the and for of to in a an how with is are you your my we it this that be on at from or not do can just all so if by""".split())
# Words that are under any post, so they say nothing about it.
EMPTY = SMALL | set("""рек реки рекомендации reels reel viral fyp explore trending instagram insta tiktok тикток fyp foryou foryoupage врек хочуврек подпишись подписывайтесь
подписка ссылка профиль профиле шапке директ сохрани сохраняй лайк комментарий комментарии комментариях follow link bio
save share комментировать отправить поделиться нравится оригинальное аудио original audio фото видео рилс photo video
more перевод показать сегодня новый новая новое очень просто можно нужно будет было есть
назад ago мин час часа часов дня дней день недели недель неделю месяц месяца просмотров просмотра views hours days weeks бесплатно
бесплатный бесплатная бесплатные бесплатных free""".split())
ENDINGS = sorted("""иями ями ами ого его ому ему ыми ими ов ев ей ой ый ий ая яя ое ее ые ие ым им ом ем ам ям ах ях ых их
ую юю ью у ю а я о е ы и ь й""".split(), key=len, reverse=True)
SURE, MAYBE = 0.6, 0.3


def words_of(text):
    return re.findall(r"[^\W_]+", plain(text))


def topic_words(text):
    return list(dict.fromkeys(word for word in words_of(text) if word not in SMALL))


def phrases(text):
    """Searches are separated by commas."""
    return list(dict.fromkeys(part for part in (" ".join(one.split()) for one in re.split(r"[,;\n]", text)) if part))


def root(word):
    """Enough of a word to tell «промпты» and «промптов» are the same."""
    if re.fullmatch(r"[a-z]+", word):
        return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word
    for ending in ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 4:
            return word[:-len(ending)]
    return word


def match(words, topic):
    """Topic words that are there. Endings may differ: «нейросети» finds «нейросетью»."""
    found = []
    for word in topic:
        slack = 2 if len(word) >= 7 else 1 if len(word) >= 5 else 0
        for seen in words:
            if seen == word or (len(word) >= 4 and len(seen) <= len(word) + 4
                                and len(os.path.commonprefix([seen, word])) >= len(word) - slack):
                found.append(word)
                break
    return found


class Taste:
    """Tells how close a post is to the topic, and gets better at it with every post."""

    def __init__(self, record, topic, skip=()):
        """record is a dict from the memory, changed in place."""
        self.record, self.topic, self.skip = record, topic, list(skip)
        record.setdefault("on", 0)
        record.setdefault("off", 0)
        words = record.setdefault("words", {})  # root: [posts on the topic, posts off it, authors, how it was written]
        for key in [key for key, entry in words.items() if entry[3] in EMPTY]:
            del words[key]  # learned before the word was known to say nothing

    def weight(self, key):
        """How much a learned word says by itself: 0, a little or enough."""
        on, off, authors, _ = self.record["words"].get(key, (0, 0, (), ""))
        # One author repeats the same tags, so it takes several to believe a word.
        if on < 3 or len(authors) < 3 or self.record["on"] < 5 or self.record["off"] < 5:
            return 0
        lift = (on / self.record["on"]) / ((off + 0.5) / (self.record["off"] + 1))
        if on >= 5 and len(authors) >= 4 and lift >= 8 and off * 5 <= on:
            return SURE
        return 0.35 if lift >= 4 and off * 3 <= on else 0

    def judge(self, words, close=0.0):
        """(score, reason). From 0.6 the post is on the topic. close is a head start for search results."""
        unwanted = match(words, self.skip)
        if unwanted:
            return 0, "есть «%s»" % unwanted[0]
        named = match(words, self.topic)
        hints = {}
        for word in words:
            key = root(word)
            if key not in hints and not match([word], self.topic):
                hints[key] = (self.weight(key), word)
        hints = sorted((hint for hint in hints.values() if hint[0]), reverse=True)[:3]
        extra = sum(weight for weight, _ in hints)
        if named:
            return 1 + 0.25 * (len(named) - 1 + extra), "по теме «%s»" % "», «".join(named[:3])
        if hints:
            return close + extra, "похоже: «%s»" % "», «".join(word for _, word in hints)
        return close, "не по теме"

    def learn(self, words, author, search):
        """Only posts that name the topic teach what goes with it, so mistakes do not feed themselves."""
        if match(words, self.skip):
            return
        named = bool(match(words, self.topic))
        # A search result without the topic in its caption is still about it: no lesson either way.
        if not named and (search or self.judge(words)[0] >= SURE):
            return
        self.record["on" if named else "off"] += 1
        mark = hashlib.sha1(author.encode("utf-8")).hexdigest()[:6]
        own = set(words_of(author))
        for key, word in {root(word): word for word in words}.items():
            if len(word) < 3 or word in EMPTY or word in own or word.isdigit() or match([word], self.topic):
                continue
            entry = self.record["words"].setdefault(key, [0, 0, [], word])
            entry[0 if named else 1] += 1
            if named:
                entry[3] = word
                if author and mark not in entry[2]:
                    entry[2] = (entry[2] + [mark])[-6:]
        if len(self.record["words"]) > 4000:
            keep = sorted(self.record["words"].items(), key=lambda item: (item[1][0], item[1][1]), reverse=True)[:3000]
            self.record["words"] = dict(keep)

    def learned(self, least=0.35):
        """Learned words, the surest first."""
        found = [(self.weight(key), entry[0], entry[3]) for key, entry in self.record["words"].items() if entry[0] >= 3]
        return [word for weight, _, word in sorted(found, reverse=True) if weight >= least]


class Memory:
    """memory.json: one record for each phone."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.phones = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as file:
                    self.phones = json.load(file)["phones"]
                if not isinstance(self.phones, dict):
                    raise ValueError
            except (OSError, ValueError, KeyError, TypeError):
                raise Problem("Файл памяти испорчен: %s. Удали его, программа начнёт учиться заново" % path)

    def save(self):
        with self.lock:
            draft = self.path + ".new"
            with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
                json.dump({"phones": self.phones}, file, ensure_ascii=False)
            os.replace(draft, self.path)

    def diary(self, phone):
        with self.lock:
            return Diary(self, self.phones.setdefault(phone, {}))


class Diary:
    """What is remembered about one phone."""

    AUTHOR = 2  # likes for one author in a day

    def __init__(self, memory, record):
        self.memory, self.lock, self.record = memory, memory.lock, record
        for name, empty in (("posts", []), ("days", {}), ("runs", []), ("topics", {})):
            record.setdefault(name, empty)
        self.known = set(record["posts"])

    def taste(self, topic, skip):
        with self.lock:
            name = " ".join(sorted(topic))
            self.record["topic"] = name
            topics = self.record["topics"]
            taste = Taste(topics.setdefault(name, {}), topic, skip)
            taste.record["used"] = time.time()
            for old in sorted(topics, key=lambda one: topics[one].get("used", 0))[:-10]:
                del topics[old]
            return taste

    def today(self):
        with self.lock:
            days = self.record["days"]
            date = time.strftime("%Y-%m-%d")
            if date not in days:
                days[date] = {"liked": 0, "seen": 0, "authors": {}}
                for old in sorted(days)[:-60]:
                    del days[old]
            return days[date]

    def seen_before(self, key):
        """Whether this post was already dealt with. Remembers it either way."""
        name, texts = key
        # Too little text to tell one post from another.
        if len(name) + sum(len(text) for text in texts) < 16:
            return False
        mark = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:12]
        with self.lock:
            if mark in self.known:
                return True
            self.known.add(mark)
            self.record["posts"].append(mark)
            for old in self.record["posts"][:-3000]:
                self.known.discard(old)
            del self.record["posts"][:-3000]
            return False

    def may_like(self, author):
        return self.today()["authors"].get(author, 0) < self.AUTHOR

    def liked(self, author):
        with self.lock:
            day = self.today()
            day["liked"] += 1
            if author:
                day["authors"][author] = day["authors"].get(author, 0) + 1

    def share(self, place):
        """How often the topic came up here in the last runs, 0..1, or None."""
        on = seen = 0
        for run in self.record["runs"][-3:]:
            if run.get("topic") == self.record.get("topic"):
                on += run.get(place, [0, 0])[0]
                seen += run.get(place, [0, 0])[1]
        return on / seen if seen >= 5 else None

    def turn(self, count):
        """Which search comes next. Goes round between runs too."""
        with self.lock:
            now = self.record.get("turn", 0)
            self.record["turn"] = now + 1
            return now % count

    def finish(self, counts, liked):
        with self.lock:
            if sum(seen for _, seen in counts.values()):
                self.record["runs"].append(dict(counts, at=int(time.time()), liked=liked, topic=self.record.get("topic")))
                del self.record["runs"][:-100]

    def keep(self):
        """Saves in the middle of a run. A full disk is not a reason to stop it: the end of the run tells about it."""
        try:
            self.memory.save()
        except OSError:
            pass

    def forget(self):
        """Starts learning again. The likes of the day stay: their limit protects the account."""
        with self.lock:
            self.record.update(posts=[], runs=[], topics={})
            self.known.clear()

    def about(self):
        with self.lock:
            name = self.record.get("topic")
            history = []
            for run in self.record["runs"]:
                on, seen = (sum(run.get(place, [0, 0])[i] for place in ("feed", "reels")) for i in (0, 1))
                if run.get("topic") == name and seen >= 5:
                    history.append(round(100 * on / seen))
            words = Taste(self.record["topics"][name], (name or "").split()).learned() if name in self.record["topics"] else []
            return {"liked_today": self.record["days"].get(time.strftime("%Y-%m-%d"), {}).get("liked", 0),
                    "history": history[-8:], "learned": words[:20], "topic": name}


def watching(score, words):
    """Seconds for a post: the closer to the topic and the more there is to read, the longer."""
    if score >= SURE:
        more = min(2, (score - SURE) * 2) + min(2, len(words) / 40)
        return 2 + more, 3.2 + more
    return (1, 1.8) if score >= MAYBE else (0.35, 0.8)


def split_time(shares, blocks, can):
    """Where to go next. The less the topic shows up at home, the more is left to search. shares are of every place but it."""
    home = sum(shares.values()) / len(shares)
    search = max(0.1, min(0.5, 0.6 - home))
    want = dict({place: (1 - search) / len(shares) for place in shares}, search=search)
    total = sum(blocks.values()) + 1
    return max((place for place in want if place in can),
               key=lambda place: want[place] / math.fsum(want[one] for one in can) * total - blocks[place])
