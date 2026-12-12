"""Staff trail report: where real players' items and gold go, to spot them being sold
outside the game (real-money trading).

Sources
  /home/retrowar/data/logs/item_trail.jsonl  written by the game server (src/item_trail.cpp):
      trade, handover (dropped by one account, picked up by another within 30 minutes),
      mail, drop, pickup, loot, depot_in, depot_out, login, logout. Each line: t, k,
      from/to {p, pid, acc, ip, lv, bot}, items [{item, name, n, v}], v (worth in gold
      at NPC prices), where {x, y, z}; trades also back / v_back.
  /home/retrowar/data/logs/economy.jsonl     coins (the paid currency) changing accounts:
      coin_transfer (one account sends coins to another) and coin_char_sale (a character
      sold on the character market: coins one way, the character the other).
  the game database                            account ages, current levels.

Coins: account coins are counted as coins and, for the score, as COIN_GOLD gold each (an
assumed rate: nothing in the game sells coins for gold). The item "a bestserver coin"
(5939) costs 7 account coins in the game shop and is counted as that many.

What it flags (a pair is one account giving to another; the score adds up):
  one-way      worth given with little or nothing back (under a fifth)
  new          the receiver's account is under a week old
  low level    the receiver is low level for what it got
  many givers  the receiver got things from three or more accounts
  logged off   the giver logged out within two minutes of giving
  same IP      both on one connection: most likely one person moving its own things
               (lowers the score instead)
"""
import json
import os
import threading
import time
from collections import defaultdict

from django.contrib.admin.views.decorators import staff_member_required
from django.db import connections
from django.shortcuts import render

from pages.views_bots import BOT_ACCOUNTS, GAME
from pages.views_economy import econ_events_of

TRAIL_LOG = GAME / "data/logs/item_trail.jsonl"
GIVING = ("trade", "handover", "mail", "coin_transfer", "coin_char_sale")
PERIODS = [("day", "Last 24 hours", 86400), ("week", "Last 7 days", 7 * 86400),
           ("month", "Last 30 days", 30 * 86400), ("all", "Everything", None)]
WORTH_MIN = 300          # pairs worth less than this are not listed
COIN_GOLD = 1000         # what one account coin counts as, in gold, for the score (assumed)
COIN_ITEM = 5939         # "a bestserver coin": 7 account coins each in the game shop
COIN_ITEM_COINS = 7
ONE_WAY_SHARE = 0.2      # back less than this share of what was given: one-way
NEW_ACCOUNT_DAYS = 7
LOGOUT_SECONDS = 120
MANY_GIVERS = 3

_trail = {"offset": 0, "events": [], "inode": None}
_trail_lock = threading.Lock()


def trail_events():
    """Every line of the trail log, read incrementally (only what was added since)."""
    with _trail_lock:
        return _trail_events_locked()


def _trail_events_locked():
    try:
        st = os.stat(TRAIL_LOG)
    except OSError:
        return []
    if st.st_ino != _trail["inode"] or st.st_size < _trail["offset"]:
        _trail.update(offset=0, events=[], inode=st.st_ino)
    if st.st_size > _trail["offset"]:
        with open(TRAIL_LOG, "rb") as f:
            f.seek(_trail["offset"])
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1  # a line still being written waits for the next read
        for line in chunk[:end].splitlines():
            try:
                _trail["events"].append(json.loads(line))
            except ValueError:
                pass
        _trail["offset"] += end
    return _trail["events"]


def db_rows(sql, args=()):
    with connections["retrowar"].cursor() as cur:
        cur.execute(sql, list(args))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def when(t):
    return time.strftime("%d/%m %H:%M", time.localtime(t))


def items_text(items, limit=6):
    parts = [f"{i.get('n', 1)}x {i.get('name', i.get('item'))}" for i in items[:limit]]
    if len(items) > limit:
        parts.append(f"+{len(items) - limit} more")
    return ", ".join(parts)


def account_faces():
    """Account -> its highest character, to show for coin movements (which name accounts)."""
    faces = {}
    for r in db_rows("SELECT account_id, name, level, id FROM players ORDER BY level"):
        faces[r["account_id"]] = {"p": r["name"], "pid": r["id"], "acc": r["account_id"], "ip": "", "lv": r["level"],
                                  "bot": 1 if BOT_ACCOUNTS[0] <= r["account_id"] <= BOT_ACCOUNTS[1] else 0}
    return faces


def coin_events():
    """Coins changing accounts (economy log), in the trail's own shape."""
    out, faces = [], None
    for d in econ_events_of(["coin_transfer", "coin_char_sale"]):
        k = d.get("k")
        if k not in ("coin_transfer", "coin_char_sale"):
            continue
        if faces is None:
            faces = account_faces()
        coins = abs(int(d.get("c", 0) or 0))
        if k == "coin_transfer":
            giver_acc, getter_acc = d.get("acc"), d.get("other_acc")
        else:  # the buyer's coins go to the seller, the character the other way
            giver_acc, getter_acc = d.get("other"), d.get("acc")
        giver, getter = faces.get(giver_acc), faces.get(getter_acc)
        if not coins or not giver or not getter:
            continue
        if k == "coin_transfer" and d.get("p"):
            giver = {**giver, "p": d["p"], "pid": d.get("pid", giver["pid"])}
        e = {"t": d["t"], "k": k, "from": giver, "to": getter, "coins": coins, "v": coins * COIN_GOLD,
             "items": [{"item": 0, "name": "coin" + ("s" if coins != 1 else ""), "n": coins, "v": coins * COIN_GOLD}]}
        if k == "coin_char_sale":
            e["back"] = [{"item": 0, "name": f"character {d.get('name', '?')}", "n": 1, "v": coins * COIN_GOLD}]
            e["v_back"] = coins * COIN_GOLD
        out.append(e)
    return out


def with_coin_items(e):
    """The event with its coin items (5939) counted: (worth given, worth back, coins given, coins back)."""
    def side(items, worth):
        coins = sum(i.get("n", 1) * COIN_ITEM_COINS for i in items if i.get("item") == COIN_ITEM)
        return worth + coins * COIN_GOLD, coins
    given, coins = side(e.get("items", []), e.get("v", 0))
    back, coins_back = side(e.get("back", []), e.get("v_back", 0))
    if e.get("coins"):
        coins += e["coins"]
    return given, back, coins, coins_back


def flagged_pairs(events, since):
    """Giver account -> receiver account, with what went each way and the warning signs."""
    pairs = {}
    logouts = defaultdict(list)    # account -> logout times
    givers_of = defaultdict(set)   # receiving account -> accounts that gave to it
    for e in events:
        if e.get("t", 0) < since:
            continue
        if e.get("k") == "logout":
            logouts[e["from"]["acc"]].append(e["t"])
            continue
        if e.get("k") not in GIVING or not e.get("from") or not e.get("to"):
            continue
        a, b = e["from"], e["to"]
        if a["acc"] == b["acc"] or (a.get("bot") and b.get("bot")):
            continue
        given, back, coins, coins_back = with_coin_items(e)
        for giver, getter, worth, items, c in ((a, b, given, e.get("items", []), coins), (b, a, back, e.get("back", []), coins_back)):
            if worth <= 0:
                continue
            key = (giver["acc"], getter["acc"])
            p = pairs.setdefault(key, {"giver": giver, "getter": getter, "given": 0, "coins": 0, "events": [], "ips": set()})
            p["given"] += worth
            p["coins"] += c
            p["giver"], p["getter"] = giver, getter  # latest names and levels
            p["events"].append({"t": e["t"], "when": when(e["t"]), "k": e["k"], "v": worth, "items": items_text(items),
                                "from": giver["p"], "to": getter["p"]})
            p["ips"].add((giver.get("ip"), getter.get("ip")))
            givers_of[getter["acc"]].add(giver["acc"])

    accounts = {r["id"]: r for r in db_rows("SELECT id, created FROM accounts")}
    now = time.time()
    out = []
    for (ga, ra), p in pairs.items():
        back = pairs.get((ra, ga), {}).get("given", 0)
        if p["given"] < WORTH_MIN:
            continue
        flags, score = [], 0
        if back < p["given"] * ONE_WAY_SHARE:
            flags.append(("warn", f"one-way: {p['given']:,} given, {back:,} back"))
            score += 3
            if p["coins"]:
                flags.append(("warn", f"{p['coins']:,} coin{'s' if p['coins'] != 1 else ''} given for nothing in the game"))
                score += 1
        created = accounts.get(ra, {}).get("created") or 0
        if created and now - created < NEW_ACCOUNT_DAYS * 86400:
            flags.append(("warn", f"receiver's account is {int((now - created) / 86400)} days old"))
            score += 2
        level = p["getter"].get("lv", 0)
        if level and p["given"] > level * 200:
            flags.append(("warn", f"level {level} got {p['given']:,} gold's worth"))
            score += 2
        if len(givers_of[ra]) >= MANY_GIVERS:
            flags.append(("warn", f"receiver got things from {len(givers_of[ra])} accounts"))
            score += 2
        if any(0 <= lo - ev["t"] <= LOGOUT_SECONDS for ev in p["events"] for lo in logouts.get(ga, [])):
            flags.append(("warn", "giver logged out within 2 minutes of giving"))
            score += 1
        if any(gi and gi == ri for gi, ri in p["ips"]):
            flags.append(("good", "same IP: most likely one person's own characters"))
            score -= 3
        out.append({"giver": p["giver"], "getter": p["getter"], "given": p["given"], "back": back, "coins": p["coins"],
                    "flags": flags,
                    "score": score, "events": sorted(p["events"], key=lambda x: -x["t"])[:20]})
    out.sort(key=lambda x: (-x["score"], -x["given"]))
    return out


def player_trail(events, name, since):
    """Everything one character did with items, newest first."""
    rows = []
    low = name.lower()
    for e in events:
        if e.get("t", 0) < since:
            continue
        a, b = e.get("from") or {}, e.get("to") or {}
        if a.get("p", "").lower() != low and b.get("p", "").lower() != low and e.get("to_name", "").lower() != low:
            continue
        other = b.get("p") if a.get("p", "").lower() == low else a.get("p")
        rows.append({"when": when(e["t"]), "t": e["t"], "k": e["k"], "v": e.get("v", 0), "v_back": e.get("v_back", 0),
                     "items": items_text(e.get("items", [])), "back": items_text(e.get("back", [])),
                     "other": other or e.get("to_name", ""), "corpse": e.get("corpse", ""),
                     "ip": (a if a.get("p", "").lower() == low else b).get("ip", ""), "where": e.get("where")})
    rows.sort(key=lambda r: -r["t"])
    return rows[:500]


def item_history(events, item_id, since):
    """Who held this kind of item, in order: every time it changed hands or was looted."""
    rows = []
    for e in events:
        if e.get("t", 0) < since or e.get("k") in ("login", "logout"):
            continue
        for side, giver, getter in (("items", e.get("from"), e.get("to")), ("back", e.get("to"), e.get("from"))):
            for i in e.get(side, []):
                if i.get("item") == item_id:
                    rows.append({"when": when(e["t"]), "t": e["t"], "k": e["k"], "n": i.get("n", 1), "v": i.get("v", 0),
                                 "from": (giver or {}).get("p", e.get("corpse", "")), "to": (getter or {}).get("p", e.get("to_name", "")),
                                 "name": i.get("name", "")})
    rows.sort(key=lambda r: r["t"])
    return rows[-500:]


@staff_member_required
def trail_report(request):
    period = request.GET.get("period", "week")
    seconds = dict((k, s) for k, _, s in PERIODS).get(period, 7 * 86400)
    since = time.time() - seconds if seconds else 0
    events = sorted(trail_events() + coin_events(), key=lambda e: e.get("t", 0))
    name = request.GET.get("player", "").strip()
    item_id = request.GET.get("item", "").strip()
    context = {
        "title": "Item trail",
        "periods": PERIODS, "period": period, "player": name, "item": item_id,
        "logging_since": when(events[0]["t"]) if events else None,
        "counts": {k: sum(1 for e in events if e.get("t", 0) >= since and e.get("k") == k)
                   for k in ("trade", "handover", "mail", "drop", "pickup", "loot", "coin_transfer", "coin_char_sale")},
        "coin_gold": COIN_GOLD,
    }
    if name:
        context.update(mode="player", rows=player_trail(events, name, since))
    elif item_id.isdigit():
        context.update(mode="item", history=item_history(events, int(item_id), since))
    else:
        context.update(mode="pairs", pairs=flagged_pairs(events, since))
    return render(request, "admin/trail.html", context)
