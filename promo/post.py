#!/usr/bin/env python3
"""Hands a carousel over to Instagram on an Android phone: python3 promo/post.py 1

Copies the slides to the phone, opens them in Instagram all together and puts the caption in.
The last button, "Share", is never pressed here: a post goes out only by the owner's hand.
"""

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import make

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "android"))
from instagram import Hands, PACKAGE  # noqa: E402
from phone import Adb, Problem, Reader, explain, find_adb, plain  # noqa: E402

ALBUM = "/sdcard/Pictures/ipquay"
JAR = "/data/local/tmp/promo-share.jar"
IMAGES = "content://media/external/images/media"


def choose_phone(adb, wanted):
    phones = adb.devices()
    if wanted:
        phones = [phone for phone in phones if phone["serial"] == wanted]
    if not phones:
        raise Problem("Телефон не подключён. Подключи кабель и проверь отладку по USB")
    if len(phones) > 1:
        raise Problem("Телефонов несколько, выбери один ключом --phone: " + ", ".join(phone["serial"] for phone in phones))
    if phones[0]["state"] != "device":
        raise explain("device " + phones[0]["state"], "Телефон не готов")
    return phones[0]["serial"]


def reading(hands):
    """Two programs cannot read the screen at once, and a warm-up would press its own buttons meanwhile."""
    try:
        return bool(re.search(r"app_process\s+/\s+Reader\b", hands.shell("ps", "-A", "-o", "ARGS")))
    except Problem:
        return False


def copy(hands, name, slides):
    """Puts the slides into the gallery and returns their addresses there, in the order of the slides."""
    hands.shell("mkdir", "-p", ALBUM)
    hands.adb.shell(hands.serial, "sh", "-c", "rm -f %s/%s-*.png" % (ALBUM, name))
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
        time.sleep(1.1)  # the gallery sorts by whole seconds
    limit = time.time() + 15
    while True:
        rows = hands.shell("content", "query", "--uri", IMAGES, "--projection", "_id:_data",
                           "--where", "_data LIKE '%%/Pictures/ipquay/%s-%%'" % name)
        found = {path.rsplit("-", 1)[-1]: number for number, path in re.findall(r"_id=(\d+), _data=(\S+)", rows)}
        if all(slide.name in found for slide in slides):
            return ["%s/%s" % (IMAGES, found[slide.name]) for slide in slides]
        if time.time() > limit:
            return None
        time.sleep(1)


def share(hands, pictures):
    hands.adb.run("push", str(HERE / "phone" / "share.jar"), JAR, serial=hands.serial, timeout=60,
                  failure="Не смог передать программу на телефон")
    said = hands.adb.run("shell", "CLASSPATH=%s app_process / Share %s %s" % (JAR, PACKAGE, " ".join(pictures)),
                         serial=hands.serial, timeout=30)
    return "opened" in said.split(), said.strip().replace("failed: ", "")[-200:]


def caption_field(nodes):
    for node in nodes:
        if node.edit and ("caption" in node.id or re.search(r"подпис|caption", plain(node.text + " " + node.desc))):
            return node
    return None


def put_caption(hands, caption, minutes):
    """Waits until the person gets to the screen with the caption, and types it there."""
    start = plain(caption)[:30]
    limit = time.time() + minutes * 60
    tries = 0
    while time.time() < limit and tries < 3:
        time.sleep(1)
        package, nodes = hands.read()
        field = caption_field(nodes) if package == PACKAGE else None
        if not field:
            continue
        tries += 1
        hands.tap(*field.middle)
        time.sleep(1.2)
        if hands.type(caption):
            time.sleep(1)
            if any(node.edit and plain(node.text).startswith(start) for node in hands.read()[1]):
                return True
    return False


def to_clipboard(text):
    for words in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["clip"]):
        if shutil.which(words[0]):
            try:
                return subprocess.run(words, input=text.encode("utf-16" if words[0] == "clip" else "utf-8"), timeout=5).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                pass
    return False


def post(given):
    (name, source), = make.choose([given.name]).items()
    folder = HERE / "out" / name
    slides = sorted(folder.glob("*.png"))
    if not slides or min(slide.stat().st_mtime for slide in slides) < source.stat().st_mtime:
        make.draw({name: source}, given.chrome)
        slides = sorted(folder.glob("*.png"))
    caption = (folder / "caption.txt").read_text(encoding="utf-8").strip()

    adb = Adb(find_adb(given.adb))
    serial = choose_phone(adb, given.phone)
    reader = Reader(adb, serial)
    hands = Hands(adb, serial, reader)
    try:
        if reading(hands):
            raise Problem("На телефоне идёт прогрев. Останови его на странице и запусти ещё раз")
        hands.prepare()
        if hands.locked():
            raise Problem("Телефон заблокирован. Разблокируй его и запусти ещё раз")
        print("Копирую слайды на телефон: %d" % len(slides))
        pictures = copy(hands, name, slides)
        opened, reason = share(hands, pictures) if pictures else (False, "галерея их ещё не показала")
        copied = to_clipboard(caption)
        if opened:
            print("Передал слайды в Instagram. Теперь на телефоне:\n"
                  "  1. Если Instagram спросит куда, выбери ленту, не историю.\n"
                  "  2. Проверь порядок слайдов и что края не обрезаны.\n"
                  "  3. Жми «Далее» до экрана с подписью.")
        else:
            print("Instagram не принял слайды сразу все (%s). Выбери их руками:\n"
                  "  1. В Instagram нажми «+», потом «Публикация» и выбор нескольких фото.\n"
                  "  2. Альбом ipquay, слайды по порядку: первый слайд стоит первым.\n"
                  "  3. Проверь, что края не обрезаны, и жми «Далее» до экрана с подписью." % reason)
            hands.open(PACKAGE)
        print("Подпись вставлю сам, жду до %d минут." % given.wait)
        try:
            done = put_caption(hands, caption, given.wait)
        except Problem as problem:
            print("Не вижу экран: %s" % problem)
            done = False
        if done:
            print("Подпись на месте. Проверь её и нажми «Поделиться» сам: эту кнопку программа не трогает.")
        else:
            print("Подпись вставить не вышло. " + ("Она в буфере обмена компьютера." if copied else "Она в файле %s" % (folder / "caption.txt")))
        return 0 if done else 1
    finally:
        reader.close()


def main():
    options = argparse.ArgumentParser(description="Передаёт карусель в Instagram на телефоне, публикуешь ты сам")
    options.add_argument("name", help="какая карусель, хватит начала имени: 1")
    options.add_argument("--phone", help="номер телефона из adb devices, если их несколько")
    options.add_argument("--wait", type=int, default=5, help="сколько минут ждать экран с подписью")
    options.add_argument("--adb", help="путь к adb")
    options.add_argument("--chrome", help="путь к Chrome")
    try:
        sys.exit(post(options.parse_args()))
    except Problem as problem:
        sys.exit("СТОП: %s" % problem)
    except KeyboardInterrupt:
        sys.exit("\nОстановлено. Слайды остались в галерее телефона, альбом ipquay.")


if __name__ == "__main__":
    main()
