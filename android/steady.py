"""The persistent mode: runs one after another with pauses, in the given hours, until told to stop.

What to do and when is kept in memory.json, so it goes on after a restart of this program.
"""

import re
import time
from datetime import datetime, timedelta

from instagram import Limited, NeedsPerson
from phone import Problem

DAY = 24 * 3600


def clock(text):
    """«10:30» as minutes from midnight."""
    found = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(text or "").strip())
    if not found:
        raise Problem("Часы пишутся так: 10:00")
    return int(found[1]) * 60 + int(found[2])


def opening(moment, since, until):
    """The moment itself when it is within the hours, otherwise when they next begin."""
    day = datetime.fromtimestamp(moment)
    now = day.hour * 60 + day.minute
    if since == until or (since <= now < until if since < until else now >= since or now < until):
        return moment
    start = day.replace(hour=since // 60, minute=since % 60, second=0, microsecond=0)
    if start.timestamp() <= moment:
        start += timedelta(days=1)
    return start.timestamp()


def new(plan, pause, since, until):
    steady = {"on": True, "plan": dict(plan, leave=True), "pause": pause, "since": since, "until": until,
              "rounds": 0, "fails": 0, "note": ""}
    steady["next"] = opening(time.time(), since, until)
    return steady


def after(steady, state, result, problem):
    """Decides what comes after a run."""
    if state == "stopped" or not steady["on"]:
        return  # by the person, or this program is closing and goes on when it is opened again
    now = time.time()
    if state == "done":
        steady.update(rounds=steady["rounds"] + 1, fails=0, note="")
        wait = steady["pause"] * 60
    elif isinstance(problem, NeedsPerson):
        steady.update(on=False, note=result)
        return
    elif isinstance(problem, Limited):
        # Going on would only make it worse for the account.
        steady.update(fails=0, note=result + ". Жду сутки")
        wait = DAY
    else:
        steady.update(fails=steady["fails"] + 1, note=result)
        wait = min(60, 5 * 2 ** min(steady["fails"] - 1, 5)) * 60
    steady["next"] = opening(now + wait, steady["since"], steady["until"])


def about(steady):
    return {name: steady[name] for name in ("on", "next", "rounds", "note")} if steady else None
