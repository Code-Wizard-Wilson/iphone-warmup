#!/usr/bin/env python3
"""Draws Instagram carousels from the texts in promo/carousels: python3 promo/make.py [name ...]

Every slide is a page, Chrome takes its picture. Nothing to install besides Chrome.
"""

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
WIDE, TALL = 1080, 1350
# Instagram may cut a carousel down to a square. The middle one is from 135 to 1215, and everything that matters
# stays 54 pixels inside of it: from 189 at the top to 1161 at the bottom.
FIT = """<script>
document.fonts.ready.then(() => {
  const slide = document.querySelector('.slide'), rider = document.querySelector('.rider'), hero = document.querySelector('.hero');
  const lowest = () => slide.lastElementChild.getBoundingClientRect().bottom, floor = rider ? rider.offsetTop - 14 : 980;
  let size = 1;
  while (lowest() > floor && size > .72) {
    slide.style.zoom = size -= .02;
    slide.style.padding = 189 / size + 'px ' + 84 / size + 'px 0';
  }
  if (lowest() > floor) document.body.insertAdjacentHTML('beforeend', '<div style="position:absolute;inset:auto 0 0;padding:40px;background:#c00;color:#fff">Слишком много текста, сократи слайд</div>');
  if (hero) {
    // The figure stands on the line and takes the room that the text leaves; 58 of its 440 pixels are an empty edge below.
    const place = hero.getBoundingClientRect(), line = place.bottom - 58, side = Math.min(440, (line - lowest() - 26) / (1 - 58 / 440));
    Object.assign(hero.style, {width: side + 'px', height: side + 'px', top: line - side * (1 - 58 / 440) + 'px'});
  }
});
</script>"""
LINE = (1070, 1034)  # how high the line is at the edges of a slide
MOST = 10  # slides that the Instagram app has always taken

FONTS = "".join(
    '@font-face{font-family:"%s";font-weight:%d;src:url("%s") format("woff2");unicode-range:%s}'
    % (family, weight, (HERE / "assets" / ("%s-%s-%d-normal.woff2" % (file, script, weight))).as_uri(), letters)
    for family, file, weights in (("Plex", "ibm-plex-sans", (400, 500, 600)), ("Mono", "ibm-plex-mono", (500,)))
    for weight in weights
    for script, letters in (("cyrillic", "U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116"), ("latin", "U+0000-00FF,U+2000-206F,U+20AC,U+2122,U+2190-2193,U+2212")))

STYLE = FONTS + """
*{box-sizing:border-box;margin:0}
html,body{width:1080px;height:1350px;overflow:hidden;background:#fff}
body{position:relative;isolation:isolate;font:400 50px/1.34 Plex,sans-serif;color:#55555c}
p,li{text-wrap:pretty}
.sky,.route{position:absolute;z-index:-3;top:0;height:1350px;left:calc(var(--i) * -1080px);width:calc(var(--n) * 1080px)}
.sky{background:
  radial-gradient(900px 520px at 12% 104%,#ffb347 0,transparent 70%),radial-gradient(1000px 560px at 34% 108%,#ff9a7d 0,transparent 70%),
  radial-gradient(900px 480px at 56% 104%,#ffc067 0,transparent 70%),radial-gradient(1000px 560px at 77% 108%,#ff9a7d 0,transparent 70%),
  radial-gradient(900px 540px at 97% 104%,#ffb347 0,transparent 70%)}
.route{fill:none;stroke:#131316;stroke-width:5;stroke-linecap:round}
.slide{position:absolute;inset:0;padding:189px 84px 360px;display:flex;flex-direction:column;gap:34px}
h1{font:600 84px/1.08 Plex,sans-serif;color:#131316;letter-spacing:-.02em;text-wrap:balance}
.big h1{font-size:122px;line-height:1.04;letter-spacing:-.03em}
/* The colour stops short of the neighbouring lines, or it covers their letters. */
mark{position:relative;z-index:-1;background:linear-gradient(transparent 13%,#ffdfb3 13% 91%,transparent 91%);color:inherit;padding:0 .1em;margin:0 -.1em;box-decoration-break:clone;-webkit-box-decoration-break:clone}
.card{border:2px solid #e8e6e2;border-radius:36px;background:#fff;overflow:hidden;box-shadow:0 24px 60px rgba(80,40,0,.08)}
.row{display:flex;justify-content:space-between;align-items:center;gap:28px;padding:36px 42px;font-size:48px;line-height:1.25;color:#131316}
.row+.row{border-top:2px solid #efedea}
.row b{font:500 42px/1.25 Mono,monospace;text-align:right}
.yes,.no{flex:none;padding:8px 26px;border-radius:99px;font-size:40px;font-weight:500}
.yes{background:#ffdfb3;color:#7a3d00}.no{background:#f1f0ee;color:#55555c}
.note{padding:30px 42px;background:#fff4e5;color:#7a3d00;font-weight:500;font-size:44px;line-height:1.25}
.term{border:0;background:#131316;padding:40px 44px 46px}
.term i{display:block;height:20px;margin-bottom:34px;background:radial-gradient(circle 10px at 10px 10px,#ff5f57 95%,transparent),radial-gradient(circle 10px at 46px 10px,#febc2e 95%,transparent),radial-gradient(circle 10px at 82px 10px,#28c840 95%,transparent)}
.term p{font:500 38px/1.5 Mono,monospace;color:#f5f5f7;overflow-wrap:anywhere}
.term p+p{margin-top:22px}
.term .c::before{content:"$ ";color:#ff9d24}
.term .o{color:#9b9ba4}
ol{list-style:none;padding:0;display:grid;gap:42px;margin-top:10px;counter-reset:s}
li{display:grid;grid-template-columns:76px 1fr;gap:28px;align-items:start;color:#131316;font-size:52px;line-height:1.3;counter-increment:s}
li::before{content:counter(s);display:grid;place-items:center;width:76px;height:76px;margin-top:-8px;border-radius:50%;background:#131316;color:#fff;font-weight:600;font-size:40px}
.button{align-self:flex-start;padding:30px 48px;border-radius:26px;background:#131316;color:#fff;font-size:46px;font-weight:500}
.hero{position:absolute;z-index:-2;right:64px;width:440px;height:440px}
.rider{position:absolute;z-index:-2;width:170px;height:170px}
.photo{position:absolute;z-index:-3;inset:0;width:100%;height:100%;object-fit:cover}
.shade{position:absolute;z-index:-2;inset:0;background:linear-gradient(rgba(10,10,12,.35),rgba(10,10,12,.78))}
.onphoto h1,.onphoto p,.onphoto+footer{color:#fff}.onphoto mark{color:#131316;z-index:0}
footer{position:absolute;left:84px;right:84px;bottom:189px;display:flex;align-items:center;gap:18px;color:#131316;font-size:38px;font-weight:500}
footer img{width:60px;height:60px}
footer span{margin-left:auto;font:500 34px/1 Mono,monospace}
"""


class Wrong(Exception):
    """Nothing to do with it here: the person has to change something."""


def rich(text):
    """«[[words]]» are marked, a new line stays a new line. Short words do not hang at the end of a line."""
    text = html.escape(text)
    text = re.sub(r"(?<![\w-])(\w{1,2}) (?=\S)", "\\1\u00a0", text)
    return re.sub(r"\[\[(.+?)\]\]", r"<mark>\1</mark>", text).replace("\n", "<br>")


def rows(slide):
    parts = []
    for row in slide["rows"]:
        name, value = row[0], row[1]
        if value in ("через прокси", "via proxy", "через VPN", "via VPN", "не совпадает", "mismatch"):
            shown = '<span class="yes">%s</span>' % html.escape(value)
        elif value in ("напрямую", "direct"):
            shown = '<span class="no">%s</span>' % html.escape(value)
        else:
            shown = "<b>%s</b>" % html.escape(value)
        parts.append('<div class="row"><span>%s</span>%s</div>' % (rich(name), shown))
    if slide.get("note"):
        parts.append('<div class="note">%s</div>' % rich(slide["note"]))
    return '<div class="card">%s</div>' % "".join(parts)


def terminal(slide):
    lines = "".join('<p class="%s">%s</p>' % (("c", html.escape(line[2:])) if line.startswith("$ ") else ("o", html.escape(line)))
                    for line in slide["terminal"])
    return '<div class="card term"><i></i>%s</div>' % lines


def route(count):
    """One line through all the slides: it leaves a slide where it enters the next one."""
    path = ["M 0 %d" % LINE[0]]
    for number in range(count):
        left, right = number * WIDE, (number + 1) * WIDE
        start, end = LINE if number % 2 == 0 else LINE[::-1]
        path.append("C %d %d %d %d %d %d" % (left + 360, start - 40, right - 360, end + 40, right, end))
    return " ".join(path)


def height(number, x):
    """How high the line is on this slide, x pixels from its left edge."""
    start, end = LINE if number % 2 == 0 else LINE[::-1]
    low, high = 0.0, 1.0
    for _ in range(20):
        t = (low + high) / 2
        across = 3 * (1 - t) ** 2 * t * 360 + 3 * (1 - t) * t * t * (WIDE - 360) + t ** 3 * WIDE
        low, high = (t, high) if across < x else (low, t)
    return (1 - t) ** 3 * start + 3 * (1 - t) ** 2 * t * (start - 40) + 3 * (1 - t) * t * t * (end + 40) + t ** 3 * end


def figure(name, kind, style):
    if name == "globe":
        return '<img class="%s" style="%s" src="%s">' % (kind, style, (HERE / "assets" / "globe.png").as_uri())
    faces = (HERE / "assets" / "faces.svg").read_text(encoding="utf-8")
    if 'id="%s"' % name not in faces:
        raise ValueError("нет персонажа «%s»" % name)
    return ('<div style="position:absolute;width:0;height:0;overflow:hidden">%s</div><svg class="%s" style="%s" viewBox="0 0 240 240">%s</svg>'
            % (faces, kind, style, "".join('<use href="#%s%s"/>' % (name, part) for part in ("", "-eyes", "-gaze"))))


def page(carousel, number):
    slides = carousel["slides"]
    slide = slides[number]
    kind = "big" if number == 0 or slide.get("button") else ""
    body = "<h1>%s</h1>" % rich(slide["title"])
    if slide.get("text"):
        body += "<p>%s</p>" % rich(slide["text"])
    if slide.get("rows"):
        body += rows(slide)
    if slide.get("terminal"):
        body += terminal(slide)
    if slide.get("steps"):
        body += "<ol>%s</ol>" % "".join("<li><span>%s</span></li>" % rich(step) for step in slide["steps"])
    if slide.get("button"):
        body += '<div class="button">%s</div>' % rich(slide["button"])
    if slide.get("photo"):
        back = '<img class="photo" src="%s"><div class="shade"></div>' % (HERE / "photos" / slide["photo"]).resolve().as_uri()
        kind += " onphoto"
    else:
        back = '<div class="sky"></div><svg class="route" viewBox="0 0 %d %d"><path d="%s"/></svg>' % (len(slides) * WIDE, TALL, route(len(slides)))
        if kind:
            back += figure(slide.get("figure", "globe"), "hero", "top:%dpx" % (height(number, 800) - 440 + 58))
        else:
            # The planet rolls along the line from slide to slide.
            x = 200 + 680 * number / (len(slides) - 1)
            back += figure("globe", "rider", "left:%dpx;top:%dpx;transform:rotate(%ddeg)" % (x - 85, height(number, x) - 170 + 24, 14 * (number % 3 - 1)))
    return ('<!DOCTYPE html><meta charset="utf-8"><style>%s</style><body style="--i:%d;--n:%d">%s<div class="slide %s">%s</div>'
            '<footer><img src="%s">%s<span>%d/%d</span></footer>%s'
            % (STYLE, number, len(slides), back, kind, body, (HERE / "assets" / "logo.png").as_uri(),
               html.escape(carousel.get("site", "ipquay.com")), number + 1, len(slides), FIT))


def find_chrome(given):
    for path in (given, shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chrome"),
                 "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                 r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"):
        if path and os.path.isfile(path):
            return path
    raise Wrong("не нашёл Chrome. Укажи путь: --chrome ПУТЬ")


def crop(data, height):
    """Cuts a PNG from below. Chrome's window is taller than what fits into it, so the picture is taken with a reserve."""
    place, chunks = 8, []
    while place < len(data):
        size = struct.unpack(">I", data[place:place + 4])[0]
        chunks.append((data[place + 4:place + 8], data[place + 8:place + 8 + size]))
        place += size + 12
    header = chunks[0][1]
    wide, tall, depth, colour = struct.unpack(">IIBB", header[:10])
    if wide != WIDE or tall < height or header[12]:
        raise Wrong("Chrome снял картинку %dx%d вместо %dx%d" % (wide, tall, WIDE, height))
    line = 1 + wide * {2: 3, 6: 4}[colour] * depth // 8
    pixels = zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))[:line * height]
    out = data[:8]
    for kind, body in ((b"IHDR", header[:4] + struct.pack(">I", height) + header[8:]), (b"IDAT", zlib.compress(pixels, 9)), (b"IEND", b"")):
        out += struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return out


def shoot(chrome, source, target):
    with tempfile.TemporaryDirectory() as folder:
        file, shot = Path(folder, "slide.html"), Path(folder, "slide.png")
        file.write_text(source, encoding="utf-8")
        try:
            done = subprocess.run([chrome, "--headless", "--disable-gpu", "--no-first-run", "--hide-scrollbars", "--force-device-scale-factor=1",
                                   "--allow-file-access-from-files", "--user-data-dir=" + str(Path(folder, "chrome")),
                                   "--window-size=%d,%d" % (WIDE, TALL + 250), "--virtual-time-budget=3000", "--screenshot=" + str(shot),
                                   file.as_uri()] + (["--no-sandbox"] if hasattr(os, "geteuid") and os.geteuid() == 0 else []),
                                  capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as problem:
            raise Wrong("Chrome не снял слайд: %s" % str(problem)[-200:])
        if not shot.exists():
            raise Wrong("Chrome не снял слайд: %s" % done.stderr.decode("utf-8", "replace")[-300:])
        target.write_bytes(crop(shot.read_bytes(), TALL))


def choose(names):
    """The beginning of a name is enough: 1 is 1-proverka."""
    files = {file.stem: file for file in sorted((HERE / "carousels").glob("*.json"))}
    for name in files:
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise Wrong("имя файла %s.json: можно только маленькие латинские буквы, цифры и дефис" % name)
    chosen = {}
    for name in names or files:
        fit = [name] if name in files else [one for one in files if one.startswith(name)]
        if len(fit) != 1:
            raise Wrong("%s «%s». Есть: %s" % ("нет карусели" if not fit else "несколько каруселей на", name, ", ".join(files)))
        chosen[fit[0]] = files[fit[0]]
    return chosen


def load(file):
    try:
        carousel = json.loads(file.read_text(encoding="utf-8"))
        slides, caption = carousel["slides"], carousel["caption"].strip()
        if not 2 <= len(slides) <= MOST:
            raise Wrong("в «%s» слайдов %d, а нужно от 2 до %d" % (file.stem, len(slides), MOST))
        return carousel, caption
    except (ValueError, KeyError, AttributeError, TypeError) as problem:
        raise Wrong("ошибка в файле %s: %s" % (file.name, problem))


def mark(file):
    """Changes with everything that the slides are made of, this program included."""
    made = hashlib.sha1(Path(__file__).read_bytes() + file.read_bytes())
    for slide in load(file)[0]["slides"]:
        photo = HERE / "photos" / str(slide.get("photo") or "")
        if slide.get("photo") and photo.is_file():
            made.update(photo.read_bytes())
    return made.hexdigest()


def drawn(name, file):
    """The slides in their order when they are up to date, or None."""
    folder = HERE / "out" / name
    try:
        if (folder / "mark").read_text() == mark(file):
            return sorted(folder.glob("*.png"))
    except OSError:
        pass
    return None


def draw(files, chrome=None):
    chrome = find_chrome(chrome)
    work, folders = [], []
    for name, file in files.items():
        carousel, caption = load(file)
        try:
            pages = [page(carousel, number) for number in range(len(carousel["slides"]))]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as problem:
            raise Wrong("ошибка в файле %s: %s" % (file.name, problem))
        # The old slides stay until the new ones are all there.
        folder, draft = HERE / "out" / name, HERE / "out" / (name + ".new")
        shutil.rmtree(draft, ignore_errors=True)
        draft.mkdir(parents=True)
        (draft / "caption.txt").write_text(caption + "\n", encoding="utf-8")
        (draft / "mark").write_text(mark(file))
        folders.append((draft, folder))
        work += [(chrome, source, draft / ("%02d.png" % (number + 1))) for number, source in enumerate(pages)]
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda job: shoot(*job), work))
    for draft, folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
        draft.rename(folder)


def main():
    options = argparse.ArgumentParser(description="Рисует карусели для Instagram")
    options.add_argument("names", nargs="*", help="какие карусели, без имён рисует все")
    options.add_argument("--chrome", help="путь к Chrome")
    given = options.parse_args()
    try:
        draw(choose(given.names), given.chrome)
    except Wrong as problem:
        sys.exit("СТОП: %s" % problem)
    print("Нарисовал, лежат в %s" % (HERE / "out"))


if __name__ == "__main__":
    main()
