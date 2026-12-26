"""The apps that can be warmed up. What their buttons are called is in instagram.json and tiktok.json."""

import json
import os

from phone import HERE, plain


class App:
    def __init__(self, name):
        with open(os.path.join(HERE, name + ".json"), encoding="utf-8") as file:
            known = json.load(file)
        self.name, self.title = name, known["title"]
        self.packages = known["packages"]  # one app may be published under several, by country
        self.places = known["places"]  # where posts are looked through, search is always the last
        self.ids = {what: set(values) for what, values in known["ids"].items()}
        self.words = {what: [plain(value) for value in values] for what, values in known["words"].items()}
        self.sheets = known["sheets"]  # where Android itself asks which app to share with
        self.share = known.get("share", "")  # the part of the app that takes shared files, when its name is known


INSTAGRAM, TIKTOK = App("instagram"), App("tiktok")
APPS = {app.name: app for app in (INSTAGRAM, TIKTOK)}
