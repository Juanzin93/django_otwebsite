"""Staff page: the player stalls -- where each one stands, who opened it and what it sells.

Sources
  the game database: player_shops (its sign, open or not), player_shop_items (one row per
      listing: item, amount, price each; a listed container keeps what is in it in
      `contents`, written by IOPlayerShop::serializeContainerContents in the game server),
      players / players_online.
  /home/retrowar/data/bot_state/_live.json: where each bot stands right now (the database
      only knows where a character was when it last logged out, so for a real player the
      place shown is that one).
"""
import struct
import time
from collections import Counter

from django.contrib.admin.views.decorators import staff_member_required
from django.db import connections
from django.shortcuts import render

from pages.views_bots import BOT_ACCOUNTS, item, live, near_town
from pages.views_runes import rune_spells

WHO = [("all", "Everyone"), ("humans", "Players only"), ("bots", "Bots only")]
SHOW = [("open", "Open now"), ("all", "Every stall with something listed")]


def db_rows(sql, args=()):
    with connections["retrowar"].cursor() as cur:
        cur.execute(sql, list(args))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def rune_names():
    """Item id -> the rune's name (in items.srv every rune is just "a spell rune")."""
    return {s["item"]: s["name"] for s in rune_spells().values()}


def name_of(item_id):
    return rune_names().get(int(item_id)) and rune_names()[int(item_id)] + " rune" or item(item_id)


def contents_of(blob):
    """What a listed container holds: Counter of (item id, charges/count). Nested bags included."""
    found = Counter()
    data = bytes(blob or b"")

    def read(at):
        if at + 2 > len(data):
            raise ValueError
        (n,) = struct.unpack_from("<H", data, at)
        at += 2
        for _ in range(n):
            item_id, sub = struct.unpack_from("<HH", data, at)
            at += 4
            for _ in range(2):  # its attributes, its abilities: a length and that many bytes each
                (size,) = struct.unpack_from("<H", data, at)
                at += 2 + size
            found[(item_id, sub)] += 1
            at = read(at)
        return at

    try:
        if data:
            read(0)
    except (struct.error, ValueError):
        return None  # not a layout we know: say so rather than guess
    return found


def describe_contents(found):
    if found is None:
        return "contents unreadable"
    by_item = Counter()
    charges = {}
    for (item_id, sub), n in found.items():
        by_item[item_id] += n
        charges.setdefault(item_id, set()).add(sub)
    parts = []
    for item_id, n in by_item.most_common():
        text = f"{n} {name_of(item_id)}"
        subs = charges[item_id]
        if item_id in rune_names() and len(subs) == 1 and next(iter(subs)) > 1:
            text += f" ({next(iter(subs))} charges each)"
        parts.append(text)
    return ", ".join(parts)


@staff_member_required
def stalls_report(request):
    who = request.GET.get("who", "all")
    show = request.GET.get("show", "open")
    shops = db_rows(
        "SELECT s.player_id, s.description, s.active, p.name, p.level, p.vocation, p.account_id, p.posx, p.posy, p.posz, "
        "(SELECT COUNT(*) FROM players_online o WHERE o.player_id = p.id) AS online "
        "FROM player_shops s JOIN players p ON p.id = s.player_id")
    listings = db_rows("SELECT id, player_id, item_id, amount, price, contents FROM player_shop_items ORDER BY id")
    by_owner = {}
    for row in listings:
        by_owner.setdefault(row["player_id"], []).append(row)
    bots_now = live()

    stalls, total_listings, total_value = [], 0, 0
    kinds = Counter()
    for shop in shops:
        is_bot = BOT_ACCOUNTS[0] <= shop["account_id"] <= BOT_ACCOUNTS[1]
        is_open = bool(shop["active"]) and bool(shop["online"])
        rows = by_owner.get(shop["player_id"], [])
        if not rows or (show == "open" and not is_open) or (who != "all" and (who == "bots") != is_bot):
            continue
        here = bots_now.get(shop["name"])
        x, y, z = (here["x"], here["y"], here["z"]) if here else (shop["posx"], shop["posy"], shop["posz"])
        items, value = [], 0
        for row in rows:
            inside = contents_of(row["contents"]) if row["contents"] else None
            what = name_of(row["item_id"])
            if row["contents"]:
                what += " holding " + describe_contents(inside)
                for (item_id, _), n in (inside or {}).items():
                    kinds[name_of(item_id)] += n
            else:
                kinds[what] += row["amount"]
            items.append({"what": what, "amount": row["amount"], "price": row["price"], "total": row["price"] * row["amount"]})
            value += row["price"] * row["amount"]
        stalls.append({
            "name": shop["name"], "bot": is_bot, "level": shop["level"], "open": is_open, "sign": shop["description"],
            "x": x, "y": y, "z": z, "near": near_town(x, y), "exact": bool(here) or not shop["online"],
            "listed": items, "value": value,
        })
        total_listings += len(items)
        total_value += value
    stalls.sort(key=lambda s: (not s["open"], s["near"], s["name"]))
    by_town = Counter(s["near"] for s in stalls if s["open"])

    return render(request, "admin/stalls.html", {
        "title": "Stalls",
        "whos": WHO, "who": who, "shows": SHOW, "show": show,
        "stalls": stalls, "open_count": sum(1 for s in stalls if s["open"]),
        "total_listings": total_listings, "total_value": total_value,
        "by_town": sorted(by_town.items(), key=lambda kv: -kv[1]),
        "kinds": kinds.most_common(12),
        "now": time.strftime("%d/%m %H:%M"),
    })
