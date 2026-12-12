"""Staff economy report: where gold and coins come from, where they go, who has them.

Sources
  /home/retrowar/data/logs/economy.jsonl  every movement of gold and coins, written by the
      game server (src/economy_log.cpp: NPC trades, bank, monster loot, player trades,
      player shops, market, forge, houses, scripts) and by Lua scripts
      (data/lib/core/economy.lua: coin shop, refine, character market, tokens...).
      One JSON object per line: t, k (kind), p, pid, acc, bot, g (gold), c (coins), ...
  /home/retrowar/recordings/bot/*.jsonl   the bots' own logs: gold looted and NPC errands
      from before the economy log existed (bots only).
  the game database                        who holds what now (bank, carried, depot, coins),
      donations (coin_tx, pix_claims), in-game shop history, player shop history.
"""
import json
import os
import pickle
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

from django.contrib.admin.views.decorators import staff_member_required
from django.db import connections
from django.shortcuts import render

from pages.views_bots import BOT_ACCOUNTS, GAME, item, live

ECON_LOG = GAME / "data/logs/economy.jsonl"
# The report starts at the fleet reset (every character and account but Dev's
# deleted, 200 new bots, last on 2026-10-06): nothing from before counts. Older
# logs: economy_before_*.jsonl, and data/bot_archive_<time>/logs for the last fleet.
ECONOMY_START = 1791292321  # 2026-10-06 13:12
BOT_LOGS = GAME / "recordings/bot"
COIN_VALUE = {3031: 1, 3035: 100, 3043: 10000}

PERIODS = [("day", "Last 24 hours", 86400), ("week", "Last 7 days", 7 * 86400),
           ("month", "Last 30 days", 30 * 86400), ("all", "Since the reset (%s)" % time.strftime("%d/%m %H:%M", time.localtime(ECONOMY_START)), None)]
WHO = [("all", "Everyone"), ("humans", "Players only"), ("bots", "Bots only")]

# Gold that enters the game ...
FAUCETS = {
    "loot": "Monster loot (gold coins dropped; what nobody picks up is under spending)",
    "npc_sell": "Items sold to NPCs",
    "npc_other_income": "Other NPC payouts",
    "starter_gold": "Starter gold (new characters)",
    "level_reward": "Level rewards",
    "script_give": "Given by scripts",
}
# ... gold that leaves it ...
SINKS = {
    "npc_buy": "Items bought from NPCs",
    "npc_travel": "Travel (boats, carpets)",
    "npc_spell": "Spells",
    "npc_blessing": "Blessings",
    "npc_promotion": "Promotions",
    "npc_service": "Other NPC services",
    "forge": "Forge",
    "house_rent": "House rent",
    "house_bid": "House auction bids",
    "script_take": "Taken by scripts",
    "loot_rotted": "Loot gold never picked up (rotted away with the corpse)",
    "newbie_reset": "Lost to the newbie reset (died at level 5 or less: sent back to Rookgaard, everything carried gone)",
}
# ... and gold that only changes hands.
MOVES = {
    "trade": "Player trades",
    "pshop_buy": "Player shop purchases",
    "market_buy": "Market: bought",
    "market_sell": "Market: sold",
    "house_buy": "Houses bought from players",
    "bank_deposit": "Deposited at banks",
    "bank_withdraw": "Withdrawn from banks",
    "bank_transfer": "Bank transfers",
}
COIN_KINDS = {
    "coin_shop": "In-game shop",
    "coin_shop_event": "In-game shop (event coins)",
    "coin_refine": "Refine protection",
    "coin_char_sale_fee": "Character market listing fee",
    "coin_bid": "Character market bids",
    "coin_bid_refund": "Character market bid refunds",
    "coin_char_sale": "Character market: paid to sellers",
    "coin_transfer": "Coin transfers",
    "coin_token": "Saylerium tokens",
}

# Things found in the server's code while building this report (2026-09-29).
FINDINGS = [
    ("fixed", "In-game shop history was never saved: the shop wrote to a shop_history table that didn't "
              "exist. The table has been created, so purchases are recorded from now on."),
    ("fixed", "Character market (2026-10-04): sellers were never paid -- the winning bid left the bidder "
              "and went nowhere -- and auctions never ended (the script was switched off, and read the name "
              "as a number). Now the seller gets the coins and the buyer the character, in game (!sellchar, "
              "!bidchar) and on the website bazaar, which also never handed the character over."),
    ("decide", "New characters created above level 8 get 10 crystal coins (100,000 gold) in their starter "
               "kit (firstitems.lua). That is a large amount of free gold per character."),
    ("info", "GM command /attr balance creates or removes bank gold. It is logged as \"script bank\"."),
    ("info", "!buyhouse costs 5x the house rent and needs level 50. Rent is taken from the depot every "
             "period."),
    ("info", "buyprem.lua sells premium for 1 gold a day, but it isn't registered as a command, so it can't "
             "be used. Keep it that way."),
    ("info", "Gold Converter (130 coins) changes coin denominations. It doesn't create gold."),
    ("info", "Level 20/50/80/100 rewards in advance.lua are switched off (commented out)."),
]


# ---- reading ---------------------------------------------------------------------

_econ = {"offset": 0, "events": [], "inode": None}
_econ_lock = threading.Lock()


def econ_events():
    """Every line of the economy log, read incrementally (only what was added since).

    One reader at a time: the staff pages refresh themselves, and requests that
    overlapped each read the whole log on top of each other -- the site grew to
    1.8 GB and the machine ran out of memory (2026-10-06, the game server killed)."""
    with _econ_lock:
        return _econ_events_locked()


def _econ_events_locked():
    try:
        st = os.stat(ECON_LOG)
    except OSError:
        return []
    if st.st_ino != _econ["inode"] or st.st_size < _econ["offset"]:
        _econ.update(offset=0, events=[], inode=st.st_ino)
    if st.st_size > _econ["offset"]:
        with open(ECON_LOG, "rb") as f:
            f.seek(_econ["offset"])
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1  # a line still being written waits for the next read
        for line in chunk[:end].splitlines():
            try:
                _econ["events"].append(json.loads(line))
            except ValueError:
                pass
        _econ["offset"] += end
    return _econ["events"]


_kinds = {}
_kinds_lock = threading.Lock()


def econ_events_of(kinds):
    """The economy log's lines of these kinds only, read incrementally and line by
    line: for pages that need a handful of events (runes made, coins moved) and must
    not hold the whole log -- 200,000 lines, most of them loot -- in memory."""
    key = tuple(sorted(kinds))
    # (the game server writes "k":"x", the Lua scripts "k": "x")
    needles = [(fmt % k).encode() for k in key for fmt in ('"k":"%s"', '"k": "%s"')]
    with _kinds_lock:
        state = _kinds.setdefault(key, {"offset": 0, "events": [], "inode": None})
        try:
            st = os.stat(ECON_LOG)
        except OSError:
            return []
        if st.st_ino != state["inode"] or st.st_size < state["offset"]:
            state.update(offset=0, events=[], inode=st.st_ino)
        if st.st_size > state["offset"]:
            with open(ECON_LOG, "rb") as f:
                f.seek(state["offset"])
                for line in f:
                    if not line.endswith(b"\n"):
                        break  # a line still being written waits for the next read
                    state["offset"] += len(line)
                    if any(n in line for n in needles):
                        try:
                            state["events"].append(json.loads(line))
                        except ValueError:
                            pass
        return state["events"]


CACHE = Path(__file__).resolve().parent.parent / "cache/economy_bot_history.pickle"
_bots = {"at": 0, "rows": [], "offsets": {}, "loaded": False}


def bot_history():
    """(time, bot, 'loot'|'npc', gold, npc) from the bots' own logs.

    Read incrementally -- only what each log gained since the last look (the logs are
    hundreds of MB) -- and kept on disk between restarts of the site.
    """
    if not _bots["loaded"]:
        _bots["loaded"] = True
        try:
            with open(CACHE, "rb") as f:
                saved = pickle.load(f)
            _bots.update(rows=saved["rows"], offsets=saved["offsets"])
        except (OSError, ValueError, KeyError, EOFError, pickle.UnpicklingError):
            pass
    if time.time() - _bots["at"] < 60:
        return _bots["rows"]
    grew = False
    for path in BOT_LOGS.glob("*.jsonl"):
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        offset = _bots["offsets"].get(key, 0)
        if size < offset:
            offset = 0  # the log was cut: start over (its old rows stay counted)
        if size == offset:
            continue
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1
        name = path.stem
        for line in chunk[:end].split(b"\n"):
            if b'"e":"loot"' not in line and b'"e":"errand_done"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t = e.get("wall_time", 0)
            if e.get("e") == "loot" and e.get("gold"):
                _bots["rows"].append((t, name, "loot", int(e["gold"]), ""))
            elif e.get("e") == "errand_done":
                diff = int(e.get("gold_after", 0)) - int(e.get("gold_before", 0))
                if diff:
                    _bots["rows"].append((t, name, "npc", diff, e.get("npc", "")))
        _bots["offsets"][key] = offset + end
        grew = True
    _bots["at"] = time.time()
    if grew:
        try:
            CACHE.parent.mkdir(exist_ok=True)
            tmp = CACHE.with_suffix(".tmp")
            with open(tmp, "wb") as f:
                pickle.dump({"rows": _bots["rows"], "offsets": _bots["offsets"]}, f)
            os.replace(tmp, CACHE)
        except OSError:
            pass
    return _bots["rows"]


def bankers():
    try:
        npcs = json.loads((GAME / "data/bot_shops.json").read_text())["npcs"]
    except (OSError, ValueError, KeyError):
        return set()
    return {n.get("name") for n in npcs if n.get("bank")}


def db_rows(sql, args=()):
    with connections["retrowar"].cursor() as cur:
        cur.execute(sql, list(args))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def wealth():
    """Gold each character holds now: bank, carried and in depots."""
    people = {r["id"]: {**r, "carried": 0, "depot": 0} for r in db_rows(
        "SELECT id, name, account_id, level, balance FROM players")}
    for table, key in (("player_items", "carried"), ("player_depotitems", "depot")):
        for r in db_rows(f"SELECT player_id, itemtype, SUM(count) AS n FROM {table} "
                         "WHERE itemtype IN (3031, 3035, 3043) GROUP BY player_id, itemtype"):
            if r["player_id"] in people:
                people[r["player_id"]][key] += int(r["n"]) * COIN_VALUE[int(r["itemtype"])]
    now_live = live()  # online bots: as of the last minute, not their last save
    for p in people.values():
        p["bot"] = BOT_ACCOUNTS[0] <= p["account_id"] <= BOT_ACCOUNTS[1]
        p["balance"] = int(p["balance"] or 0)
        b = now_live.get(p["name"])
        if b:
            p["balance"] = int(b["balance"])
            p["level"] = b["level"]
            p["carried"] = sum(int(r[3]) * COIN_VALUE[int(r[2])] for r in b["items"] if int(r[2]) in COIN_VALUE)
        p["total"] = p["balance"] + p["carried"] + p["depot"]
    return people


def pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else 0


def ranked(counter, total=None, limit=15):
    total = total if total is not None else sum(abs(v) for v in counter.values())
    return [{"name": k, "gold": v, "share": pct(abs(v), total)} for k, v in counter.most_common(limit)]


# ---- the report ------------------------------------------------------------------

@staff_member_required
def economy_report(request):
    now = time.time()
    period = request.GET.get("period", "week")
    seconds = dict((k, s) for k, _, s in PERIODS).get(period, 7 * 86400)
    since = max(now - seconds if seconds else 0, ECONOMY_START)
    who = request.GET.get("who", "all")

    def included(bot):
        return who == "all" or (who == "bots") == bool(bot)

    events = [e for e in econ_events() if e.get("t", 0) >= since and included(e.get("bot"))]
    log_start = econ_events()[0]["t"] if econ_events() else None

    faucets, sinks, moves = Counter(), Counter(), Counter()
    items_bought, items_bought_n, items_sold = Counter(), Counter(), Counter()
    services, npcs_paid, monsters = Counter(), Counter(), Counter()
    per = defaultdict(lambda: Counter())
    coins_by_kind, coin_items, coins_per = Counter(), Counter(), Counter()
    trades, shop_sales, market = [], [], []

    for e in events:
        k, g, name = e.get("k"), int(e.get("g", 0) or 0), e.get("p", "?")
        if k in FAUCETS:
            faucets[k] += g
            per[name]["earned"] += g
            if k == "loot":
                per[name]["looted"] += g
                monsters[e.get("monster", "?")] += g
            if k == "npc_sell":
                per[name]["sold_npc"] += g
                items_sold[e.get("name") or item(e.get("item"))] += g
        elif k in SINKS:
            sinks[k] += -g
            per[name]["spent"] += -g
            npcs_paid[e.get("npc", SINKS[k])] += -g
            if k == "npc_buy":
                label = e.get("name") or item(e.get("item"))
                items_bought[label] += -g
                items_bought_n[label] += int(e.get("n", 1) or 1)
            else:
                services[SINKS[k]] += -g
        elif k == "script_bank":
            (faucets if g > 0 else sinks)["script_give" if g > 0 else "script_take"] += abs(g)
        elif k in MOVES:
            moves[k] += abs(g) if k != "trade" else int(e.get("gold_gave", 0)) + int(e.get("gold_got", 0))
            if k == "trade":
                per[name]["traded"] += abs(g)
                if len(trades) < 400:
                    trades.append(e)
            elif k == "pshop_buy":
                per[name]["shop_bought"] += -g
                per[e.get("other", "?")]["shop_sold"] += -g
                shop_sales.append(e)
            elif k in ("market_buy", "market_sell"):
                market.append(e)
        if k and k.startswith("coin_"):
            c = int(e.get("c", 0) or 0)
            coins_by_kind[k] += c
            if c < 0:
                coins_per[name] += -c
                if k in ("coin_shop", "coin_shop_event"):
                    coin_items[e.get("name", "?")] += -c

    # Bots before the economy log existed: their own logs.
    history = []
    if who != "humans":
        bank_npcs = bankers()
        hist_loot, hist_spent, hist_earned = Counter(), Counter(), Counter()
        hist_npc = Counter()
        cutoff = log_start or now + 1
        for t, bot, kind, gold, npc in bot_history():
            if t < since or t >= cutoff:
                continue
            if kind == "loot":
                hist_loot[bot] += gold
            elif npc not in bank_npcs:
                if gold < 0:
                    hist_spent[bot] += -gold
                    hist_npc[npc] += -gold
                else:
                    hist_earned[bot] += gold
        if hist_loot or hist_spent:
            history = {
                "loot": sum(hist_loot.values()), "spent": sum(hist_spent.values()),
                "earned": sum(hist_earned.values()),
                "npcs": ranked(hist_npc, limit=12),
                "bots": sorted(({"name": b, "looted": hist_loot[b], "earned": hist_earned[b], "spent": hist_spent[b]}
                                for b in set(hist_loot) | set(hist_spent)), key=lambda r: -r["looted"])[:40],
                "until": cutoff if log_start else None,
            }

    # Who holds the gold now.
    people = [p for p in wealth().values() if included(p["bot"])]
    held = {"bank": sum(p["balance"] for p in people), "carried": sum(p["carried"] for p in people),
            "depot": sum(p["depot"] for p in people)}
    held["total"] = sum(held.values())
    richest = sorted(people, key=lambda p: -p["total"])[:25]
    top10 = sum(p["total"] for p in sorted(people, key=lambda p: -p["total"])[:10])
    everyone = wealth().values()
    bots_hold = sum(p["total"] for p in everyone if p["bot"])
    all_hold = sum(p["total"] for p in everyone)

    characters = []
    by_name = {p["name"]: p for p in people}
    for name, c in per.items():
        if name in by_name or who == "all":
            p = by_name.get(name, {})
            characters.append({"name": name, "bot": p.get("bot"), "level": p.get("level"), "looted": c["looted"],
                               "sold_npc": c["sold_npc"], "earned": c["earned"], "spent": c["spent"],
                               "shop_sold": c["shop_sold"], "shop_bought": c["shop_bought"],
                               "net": c["earned"] + c["shop_sold"] - c["spent"] - c["shop_bought"],
                               "holds": p.get("total")})
    sort = request.GET.get("sort", "earned")
    characters.sort(key=lambda r: -(r.get(sort) or 0) if sort != "name" else r["name"].lower())

    # Coins.
    coin_accounts = db_rows("SELECT id, coins, event_coins FROM accounts")
    coins_now = {"held": sum(int(a["coins"] or 0) for a in coin_accounts if not BOT_ACCOUNTS[0] <= a["id"] <= BOT_ACCOUNTS[1]),
                 "event": sum(int(a["event_coins"] or 0) for a in coin_accounts),
                 "accounts": sum(1 for a in coin_accounts if (a["coins"] or 0) > 0)}
    donations = db_rows("SELECT method, COUNT(*) AS n, SUM(coins) AS coins FROM coin_tx WHERE created_at >= %s "
                        "GROUP BY method ORDER BY coins DESC", [int(since)])
    donated = sum(int(d["coins"] or 0) for d in donations)
    try:
        pix_waiting = db_rows("SELECT COUNT(*) AS n FROM pix_claims WHERE status = 'pending'")[0]["n"]
    except Exception:
        pix_waiting = None
    try:
        shop_history = db_rows("SELECT h.date, h.title, h.price, h.costSecond, p.name FROM shop_history h "
                               "LEFT JOIN players p ON p.id = h.player WHERE h.date >= FROM_UNIXTIME(%s) "
                               "ORDER BY h.id DESC LIMIT 30", [int(since)])
    except Exception:
        shop_history = []
    pshop_history = db_rows(
        "SELECT h.created_at, h.item_id, h.amount, h.price, s.name AS seller, b.name AS buyer FROM player_shop_history h "
        "LEFT JOIN players s ON s.id = h.player_id LEFT JOIN players b ON b.id = h.buyer_id "
        "WHERE h.created_at >= %s ORDER BY h.id DESC LIMIT 50", [int(since)])
    for r in pshop_history:
        r["item"] = item(r["item_id"])
        r["total"] = int(r["amount"]) * int(r["price"])
    listed = db_rows("SELECT COUNT(*) AS n, SUM(amount * price) AS worth FROM player_shop_items")[0]

    for e in trades + shop_sales + market:
        e["when"] = time.strftime("%d/%m %H:%M", time.localtime(e.get("t", 0)))

    created, destroyed = sum(faucets.values()), sum(sinks.values())
    summary = {"created": created, "destroyed": destroyed, "net": created - destroyed,
               "ratio": round(created / destroyed, 2) if destroyed else None,
               "moved": sum(moves.values())}

    context = {
        "title": "Economy", "periods": PERIODS, "period": period, "whos": WHO, "who": who, "sort": sort,
        "log_start": log_start,
        "log_start_text": time.strftime("%d/%m/%Y %H:%M", time.localtime(log_start)) if log_start else "",
        "summary": summary, "held": held,
        "faucets": [{"name": FAUCETS[k], "gold": v, "share": pct(v, created)} for k, v in faucets.most_common()],
        "sinks": [{"name": SINKS[k], "gold": v, "share": pct(v, destroyed)} for k, v in sinks.most_common()],
        "moves": [{"name": MOVES[k], "gold": v} for k, v in moves.most_common()],
        "items_bought": [{**r, "n": items_bought_n[r["name"]]} for r in ranked(items_bought, limit=20)],
        "items_sold": ranked(items_sold, limit=20), "services": ranked(services), "npcs_paid": ranked(npcs_paid),
        "monsters": ranked(monsters, limit=20), "characters": characters[:200], "richest": richest,
        "trades": list(reversed(trades))[:40], "shop_sales": list(reversed(shop_sales))[:40],
        "market": list(reversed(market))[:40], "pshop_history": pshop_history, "listed": listed,
        "history": history,
        "coins_now": coins_now, "donations": donations, "donated": donated, "pix_waiting": pix_waiting,
        "coins_spent": [{"name": COIN_KINDS.get(k, k), "coins": -v} for k, v in coins_by_kind.most_common() if v < 0],
        "coins_in": [{"name": COIN_KINDS.get(k, k), "coins": v} for k, v in coins_by_kind.most_common() if v > 0],
        "coin_items": [{"name": k, "coins": v} for k, v in coin_items.most_common(15)],
        "coin_spenders": [{"name": k, "coins": v} for k, v in coins_per.most_common(15)],
        "shop_history": shop_history, "findings": FINDINGS,
        "suggestions": suggestions(summary, faucets, sinks, held, top10, bots_hold, all_hold, items_sold,
                                   coins_now, donated, coins_by_kind, log_start, services, history),
    }
    return render(request, "admin/economy.html", context)


def suggestions(summary, faucets, sinks, held, top10, bots_hold, all_hold, items_sold, coins_now, donated,
                coins_by_kind, log_start, services, history):
    """Plain advice from the numbers above."""
    out = []
    if not log_start:
        out.append(("info", "The economy log starts once the game server runs the new build (restart pending). "
                            "Until then only the bots' own history and the current balances are shown."))
    created, destroyed = summary["created"], summary["destroyed"]
    if created and destroyed:
        r = created / destroyed
        if r > 1.5:
            out.append(("warn", f"{r:.1f}x more gold is entering the game than leaving it. Prices will "
                                "inflate over time. Add or raise gold sinks: travel fares, blessings, house "
                                "rent, forge costs, a fee on player shop and market sales, or item decay and "
                                "repair costs."))
        elif r < 0.7:
            out.append(("warn", f"More gold is leaving than entering (only {r:.1f}x). Players will feel "
                                "poor. Raise NPC buy prices or monster gold drops, or lower costs."))
        else:
            out.append(("good", f"Gold in and gold out are roughly balanced ({r:.1f}x)."))
    if created:
        loot = faucets.get("loot", 0)
        sold = faucets.get("npc_sell", 0)
        if sold > loot * 1.5:
            top = ", ".join(n for n, _ in items_sold.most_common(3))
            out.append(("info", f"Selling items to NPCs creates more gold than monster drops ({sold:,} vs "
                                f"{loot:,}). The items that bring in the most: {top}. To slow inflation, lower "
                                "what NPCs pay for these rather than touching drops."))
        free = faucets.get("starter_gold", 0) + faucets.get("script_give", 0) + faucets.get("level_reward", 0)
        if free > 0.2 * created:
            out.append(("warn", f"{pct(free, created)}% of new gold is handed out for free (starter kits, "
                                "rewards, scripts), not earned. Consider lowering it."))
    if all_hold:
        share = pct(bots_hold, all_hold)
        if share > 50:
            out.append(("info", f"Bots hold {share}% of all gold. They spend it on gear, food and travel, so "
                                "it keeps moving. If you want real players to buy from them, keep the bots' "
                                "player shops cheap. If bot gold ever gets out of hand, a bank fee or a gear "
                                "upkeep cost would work."))
    if held["total"]:
        if pct(top10, held["total"]) > 60:
            out.append(("info", f"The 10 richest characters hold {pct(top10, held['total'])}% of the gold. "
                                "Expensive, prestige-only items (outfits, mounts, house decorations sold for "
                                "gold) take gold from the top without hurting new players."))
        if pct(held["bank"], held["total"]) > 80:
            out.append(("info", "Most gold sits in banks, unused. Things worth buying with it (houses, rare "
                                "NPC items, gold-priced services) would get it moving."))
    travel = services.get(SINKS["npc_travel"], 0)
    if destroyed and pct(travel, destroyed) > 40:
        out.append(("info", f"Travel is {pct(travel, destroyed)}% of all gold spent. If new players complain "
                            "about fares, this is where it goes."))
    if history and history.get("loot"):
        out.append(("info", f"Bots looted {history['loot']:,} gold and spent {history['spent']:,} at NPCs "
                            "in the part of this period before the economy log existed."))
    spent_coins = -sum(v for v in coins_by_kind.values() if v < 0)
    if coins_now["held"] and spent_coins == 0 and log_start:
        out.append(("info", f"{coins_now['held']:,} coins are sitting unused on {coins_now['accounts']} "
                            "accounts. Advertising the shop or running a limited-time offer would help."))
    if donated == 0:
        out.append(("info", "No donations in this period. Since this is a new server, starter packs "
                            "(premium plus an outfit at a small price) and a first-purchase bonus usually "
                            "convert better than large packs."))
    return out
