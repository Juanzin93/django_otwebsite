"""Staff runes report: how many runes were made, of which kind and by whom, and who is
making them right now.

Sources
  /home/retrowar/data/logs/economy.jsonl  kind "rune_made", written by the game server for
      every rune anyone conjures (src/spells.cpp ConjureSpell::conjureItem), since 05/10:
      t, p, pid, acc, bot, item, name, n (runes), charges (in each), spell, ml, lv.
  /home/retrowar/recordings/bot/*.jsonl   the bots' own "rune_made" events (spell words only),
      for what they made before the server kept count. Bots only.
  the game database                        who is online now.
"""
import json
import os
import re
import threading
import time
from collections import defaultdict

from django.contrib.admin.views.decorators import staff_member_required
from django.db import connections
from django.shortcuts import render

from pages.views_bots import BOT_ACCOUNTS, GAME
from pages.views_economy import econ_events_of

BOT_LOGS = GAME / "recordings/bot"
SPELLS_XML = GAME / "data/spells/spells.xml"
ITEMS_SRV = GAME / "data/items/items.srv"
PERIODS = [("hour", "Last hour", 3600), ("day", "Last 24 hours", 86400), ("week", "Last 7 days", 7 * 86400),
           ("all", "Everything", None)]
WHO = [("all", "Everyone"), ("humans", "Players only"), ("bots", "Bots only")]
MAKING_NOW_SECONDS = 30 * 60   # made a rune this recently: "making runes now"

_spells = {}
_bot_log = {"offsets": {}, "events": []}
_bot_log_lock = threading.Lock()


def db_rows(sql, args=()):
    with connections["retrowar"].cursor() as cur:
        cur.execute(sql, list(args))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def rune_spells():
    """Spell words -> {item, name, charges}: the conjure spells that take a blank rune."""
    if _spells:
        return _spells
    names = {}
    try:
        text = ITEMS_SRV.read_text(encoding="latin-1")
        for m in re.finditer(r'TypeID\s*=\s*(\d+)\nName\s*=\s*"([^"]*)"', text):
            names[int(m.group(1))] = m.group(2)
        xml = SPELLS_XML.read_text(encoding="latin-1")
    except OSError:
        return _spells
    for m in re.finditer(r"<conjure\b([^>]*)>", xml):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        if attrs.get("reagentId") in (None, "", "0") or not attrs.get("conjureId"):
            continue
        item = int(attrs["conjureId"])
        # (by the spell's name: in items.srv every rune is just "a spell rune")
        _spells[attrs.get("words", "").lower()] = {"item": item, "name": attrs.get("name") or names.get(item, str(item)),
                                                    "charges": int(attrs.get("conjureCount", 1) or 1)}
    return _spells


def bot_log_events():
    """The bots' own rune_made events, read incrementally from their logs.

    Line by line, one reader at a time: the logs are 870 MB, and reading each
    file whole -- by several requests at once, the page refreshing itself --
    was part of what ran the machine out of memory on 2026-10-06."""
    with _bot_log_lock:
        try:
            paths = list(BOT_LOGS.glob("*.jsonl"))
        except OSError:
            return _bot_log["events"]
        for path in paths:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            start = _bot_log["offsets"].get(path.name, 0)
            if size < start:
                start = 0
            if size == start:
                continue
            with open(path, "rb") as f:
                f.seek(start)
                for line in f:
                    if not line.endswith(b"\n"):
                        break
                    start += len(line)
                    if b'"rune_made"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    _bot_log["events"].append({"t": d.get("wall_time", 0), "p": path.stem, "spell": d.get("spell", ""),
                                               "ml": d.get("magic_level", 0)})
            _bot_log["offsets"][path.name] = start
        return _bot_log["events"]


def rune_events():
    """Every rune made, newest source first: the server's count, and before it the bots' logs."""
    server = econ_events_of(["rune_made"])
    counted_from = min((e["t"] for e in server), default=float("inf"))
    spells = rune_spells()
    out = [{"t": e["t"], "p": e.get("p", "?"), "bot": bool(e.get("bot")), "item": e.get("item"),
            "name": spells.get(str(e.get("spell", "")).lower(), {}).get("name") or e.get("name", "?"),
            "n": e.get("n", 1), "charges": e.get("charges", 1), "ml": e.get("ml", 0), "lv": e.get("lv", 0)} for e in server]
    for e in bot_log_events():
        if e["t"] >= counted_from:
            continue  # the server has it
        s = spells.get(e["spell"].lower())
        out.append({"t": e["t"], "p": e["p"], "bot": True, "item": s["item"] if s else 0,
                    "name": s["name"] if s else e["spell"], "n": 1, "charges": s["charges"] if s else 1, "ml": e["ml"], "lv": 0})
    return out, (None if counted_from == float("inf") else counted_from)


def when(t):
    return time.strftime("%d/%m %H:%M", time.localtime(t))


def ago(t, now):
    m = int((now - t) / 60)
    return "just now" if m < 1 else f"{m} min ago"


@staff_member_required
def runes_report(request):
    period = request.GET.get("period", "day")
    who = request.GET.get("who", "all")
    seconds = dict((k, s) for k, _, s in PERIODS).get(period, 86400)
    now = time.time()
    since = now - seconds if seconds else 0
    events, counted_from = rune_events()

    def wanted(e):
        return who == "all" or (who == "bots") == e["bot"]

    by_kind = defaultdict(lambda: {"runes": 0, "charges": 0, "makers": set()})
    by_maker = {}
    for e in events:
        if e["t"] < since or not wanted(e):
            continue
        k = by_kind[e["name"]]
        k["runes"] += e["n"]
        k["charges"] += e["n"] * e["charges"]
        k["makers"].add(e["p"])
        k["item"] = e["item"]
        m = by_maker.setdefault(e["p"], {"name": e["p"], "bot": e["bot"], "runes": 0, "charges": 0, "kinds": defaultdict(int),
                                         "last": 0, "ml": 0, "lv": 0})
        m["runes"] += e["n"]
        m["charges"] += e["n"] * e["charges"]
        m["kinds"][e["name"]] += e["n"]
        if e["t"] >= m["last"]:
            m["last"], m["ml"], m["lv"] = e["t"], e["ml"] or m["ml"], e["lv"] or m["lv"]
    kinds = sorted(({"name": n, "item": v.get("item"), "runes": v["runes"], "charges": v["charges"], "makers": len(v["makers"])}
                    for n, v in by_kind.items()), key=lambda r: -r["runes"])
    makers = sorted(by_maker.values(), key=lambda m: -m["runes"])
    for m in makers:
        m["kinds_text"] = ", ".join(f"{n} {name}" for name, n in sorted(m["kinds"].items(), key=lambda kv: -kv[1]))
        m["last_text"] = when(m["last"])

    # Making runes now: whoever made one in the last half hour (any period, the "who" filter applies).
    online = {r["name"] for r in db_rows("SELECT p.name FROM players_online o JOIN players p ON p.id = o.player_id")}
    recent = {}
    for e in events:
        if e["t"] < now - 3600 or not wanted(e):
            continue
        r = recent.setdefault(e["p"], {"name": e["p"], "bot": e["bot"], "hour": 0, "last": 0, "rune": "", "ml": 0, "lv": 0})
        r["hour"] += e["n"]
        if e["t"] >= r["last"]:
            r["last"], r["rune"], r["ml"], r["lv"] = e["t"], e["name"], e["ml"] or r["ml"], e["lv"] or r["lv"]
    making = sorted((r for r in recent.values() if r["last"] >= now - MAKING_NOW_SECONDS), key=lambda r: -r["last"])
    for r in making:
        r["ago"] = ago(r["last"], now)
        r["online"] = r["name"] in online

    return render(request, "admin/runes.html", {
        "title": "Runes made",
        "periods": PERIODS, "period": period, "whos": WHO, "who": who,
        "kinds": kinds, "makers": makers, "making": making,
        "total_runes": sum(k["runes"] for k in kinds), "total_charges": sum(k["charges"] for k in kinds),
        "total_makers": len(makers),
        "counted_from": when(counted_from) if counted_from else None,
        "making_minutes": MAKING_NOW_SECONDS // 60,
    })
