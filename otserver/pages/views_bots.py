"""Staff pages that tell what the autonomous bots are doing, in plain words.

/admin/bots/          every bot: what it is doing now, how its last hour went, warnings
/admin/bots/<name>/   one bot: right now, its day as a timeline, its gear, life story

The game server writes each bot's events to /home/retrowar/recordings/bot/<name>.jsonl
and its memory to /home/retrowar/data/bot_state/<name>.json; these pages read the end
of those files and turn the events into sentences.
"""
import json
import os
import re
import time
from pathlib import Path

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.db import connections
from django.http import Http404
from django.shortcuts import render

GAME = Path(settings.GAME_SERVER_DIR)
LOGS = GAME / "recordings/bot"
STATE = GAME / "data/bot_state"
BOT_ACCOUNTS = (999900001, 999999999)
TAIL_OVERVIEW = 24 * 1024
TAIL_DETAIL = 400 * 1024

VOCATIONS = {0: "No vocation", 1: "Sorcerer", 2: "Druid", 3: "Paladin", 4: "Knight",
             5: "Master Sorcerer", 6: "Elder Druid", 7: "Royal Paladin", 8: "Elite Knight"}
SLOTS = {1: "Head", 2: "Necklace", 3: "Backpack", 4: "Armor", 5: "Right hand", 6: "Left hand",
         7: "Legs", 8: "Feet", 9: "Ring", 10: "Ammo"}
LANDS = {0: "the mainland", 1: "Darama", 5: "Edron", 7: "Rookgaard", 11: "Folda", 38: "Vega", 40: "Cormaya", 67: "Senja"}

# ---- reference data (cached until the file changes) ---------------------------------

_cache = {}


def _cached(path, loader):
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return loader(None)
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    value = loader(path)
    _cache[path] = (mtime, value)
    return value


def item_names():
    def load(path):
        names = {}
        if not path:
            return names
        cur = None
        with open(path, errors="replace") as f:
            for line in f:
                m = re.match(r"\s*TypeID\s*=\s*(\d+)", line)
                if m:
                    cur = int(m.group(1))
                    continue
                m = re.match(r'\s*Name\s*=\s*"([^"]*)"', line)
                if m and cur is not None:
                    names[cur] = re.sub(r"^(a|an) ", "", m.group(1))
        return names
    return _cached(str(GAME / "data/items/items.srv"), load)


def item(i):
    return item_names().get(int(i), f"item {i}") if i is not None else "something"


def towns():
    def load(path):
        if not path:
            return []
        return json.load(open(path)).get("towns", [])
    return _cached(str(GAME / "data/hunting_regions.json"), load)


def near_town(x, y):
    best, dist = None, None
    for t in towns():
        d = max(abs(x - t["x"]), abs(y - t["y"]))
        if dist is None or d < dist:
            best, dist = t["name"], d
    return best or "somewhere"


def areas():
    def load(path):
        if not path:
            return {}
        return {a["id"]: a for a in json.load(open(path))}
    return _cached(str(STATE / "_areas.json"), load)


def plural(name):
    if name.endswith("f"):
        return name[:-1] + "ves"
    if name.endswith(("s", "x", "ch", "sh")):
        return name + "es"
    if name.endswith("y") and not name.endswith(("ay", "ey", "oy")):
        return name[:-1] + "ies"
    return name + "s"


def area_name(area_id):
    a = areas().get(area_id)
    if not a:
        return f"hunting area #{area_id}"
    mons = sorted(a["monsters"].items(), key=lambda kv: -kv[1])[:3]
    what = ", ".join(plural(m) for m, _ in mons) or "monsters"
    floor = "" if a["z"] == 7 else (" (underground)" if a["z"] > 7 else " (upstairs)")
    return f"{what} near {a['town']}{floor}"


def where(e):
    if "x" in e and "y" in e:
        z = e.get("z", 7)
        floor = "" if z == 7 else (" underground" if z > 7 else " upstairs")
        return f"near {near_town(e['x'], e['y'])}{floor}"
    return ""


# ---- events -> sentences ----------------------------------------------------------

def describe(e):
    """(kind, sentence) for an event worth showing, or None for noise.
    kind: good / bad / info / travel / trade / social / fight"""
    k = e.get("e")
    g = e.get
    if k == "order":
        return "info", f"Order from {g('from')}: {g('order')}."
    if k == "order_done":
        return "info", f"Order ({g('order')}) over: {g('result')}."
    if k == "task_resume" and g("dropped"):
        return "info", f"After the restart, dropped its old trip to {area_name(g('resuming_area'))}: it no longer fits the rules."
    if k == "online":
        return "info", f"Logged in (level {g('level')})."
    if k == "revived":
        return "info", "Came back to life at the temple."
    if k == "task_start":
        if "x" in e and "distance" in e:
            return "travel", f"Set off from {where(e)} to hunt {area_name(g('area'))}, {g('distance')} tiles away."
        return "travel", f"Set off to hunt {area_name(g('area'))}."
    if k == "task_arrived":
        return "good", f"Arrived at the hunting spot ({area_name(g('area'))})."
    if k == "task_end":
        if g("unreachable"):
            return "bad", f"Gave up on {area_name(g('area'))}: couldn't find the way there."
        r = g("reward") or 0
        if r <= -50:
            return None  # a death, told by "died"
        return "info", f"Finished hunting {area_name(g('area'))} ({r:.0f} experience a minute)."
    if k == "trip_gave_up":
        return "bad", f"Gave up the trip to {area_name(g('area'))} after {g('minutes')} minutes of walking in circles."
    if k == "task_dropped_hurt":
        return "bad", f"Badly hurt ({g('health_percent')}% health): stopped to recover."
    if k == "gearing_up":
        return "info", f"Broke ({g('gold')} gold) and missing gear: went to farm gold at {area_name(g('area'))}."
    if k == "area_outgrown":
        return "info", f"Outgrew {area_name(g('area'))} at level {g('level')}."
    if k == "died":
        killer = g("killed_by") or "something"
        who = "the player " if g("killer_is_player") else "a "
        return "bad", f"Died at level {g('level')}, killed by {who}{killer} {where(e)}."
    if k == "flee":
        return "fight", f"Ran from a {g('from')} with {g('health_percent')}% health" + (", still fighting back." if g("still_attacking") else ".")
    if k == "surrounded":
        return "fight", f"Was surrounded by {g('monsters_on_it')} monsters and stepped out of the middle."
    if k == "pack_kiting":
        return "fight", f"{g('monsters_coming')} monsters came for it: backed away from the pack while fighting the nearest ({g('fighting')})."
    if k == "retreat":
        return "fight", f"Backed off to recover ({g('health_percent')}% health)."
    if k == "loot":
        if not g("gold") and not g("items"):
            return None
        parts = []
        if g("gold"):
            parts.append(f"{g('gold')} gold")
        if g("items"):
            parts.append(f"{g('items')} item{'s' if g('items') != 1 else ''}")
        return "good", "Looted " + " and ".join(parts) + "."
    if k == "equip":
        return "good", f"Put on a better {item(g('item'))}."
    if k == "backpack_upgraded":
        return "good", f"Switched to a bigger bag ({g('slots')} slots)."
    if k == "drop_junk":
        names = ", ".join(item(i) for i in (g("items") or [])[:5])
        return "info", f"Threw away junk: {names}."
    if k == "drop_for_better_loot":
        names = ", ".join(item(i) for i in (g("items") or [])[:5])
        what = item(g("for_item")) if g("for_item") else "better loot"
        if g("needed") or (g("for_gold_per_oz") or 0) >= 1_000_000_000:
            return "info", f"Dropped {names} to make room for {what}, which it needs."
        return "info", f"Dropped {names} to make room for {what} (worth about {g('for_gold_per_oz')} gold per ounce)."
    if k == "magic_training":
        rune = {3191: "great fireball runes", 3160: "ultimate healing runes"}.get(g("rune"), "spells only (runes from magic level 9)")
        return "info", f"Training magic in the temple (magic level {g('magic_level')}): {rune}, {g('blanks')} blank runes left."
    if k == "runes_to_depot":
        return "trade", f"Took the {g('runes')} runes it made to the depot."
    if k == "depot_first":
        return "trade", "Went to the depot to empty its bag first, to have room for the scale armor."
    if k == "kit_no_room":
        return "info", f"Too much loot to carry {item(g('piece'))} ({g('free_cap_oz')} oz free): selling or storing first."
    if k == "inventory_full":
        return "bad", "Backpack full (or too heavy)."
    if k == "errand_start":
        return "trade", f"Went to {g('npc')} to {'buy things' if g('buying') else 'sell loot'}."
    if k == "errand_done":
        before, after = g("gold_before") or 0, g("gold_after") or 0
        if after > before:
            return "trade", f"Sold loot to {g('npc')} for {after - before} gold."
        if after < before:
            return "trade", f"Spent {before - after} gold at {g('npc')}."
        return "info", f"Talked to {g('npc')}, but nothing changed hands."
    if k == "errand_failed":
        return "bad", f"Couldn't reach {g('npc')}."
    if k == "errand_by_boat":
        return "travel", f"Heading across the water to shop at {g('npc')}."
    if k == "kit_trip":
        where_ = f"{g('shop')}" if g("shop") else "Edron"
        fare = f" including {g('fare')} gold of boat fares" if g("fare") else ""
        return "trade", f"Off to {where_} for its basic set: {g('pieces')} piece(s), {g('cost')} gold{fare}."
    if k == "depot":
        return "trade", f"Used the depot (stored {g('stored')}, took out {g('fetched')})."
    if k == "depot_failed":
        return "bad", "Couldn't get to the depot."
    if k == "stall_open":
        return "trade", "Opened a stall in the player shop."
    if k == "stall_close":
        return "trade", "Closed its player shop stall."
    if k == "stall_buy":
        return "trade", f"Bought {item(g('item'))} from another player's stall."
    if k == "stall_abandoned":
        return None
    if k == "boat_start":
        price = g("price") or 0
        return "travel", f"Taking {g('npc')}'s boat to {str(g('to')).title()}" + (f" ({price} gold)." if price else " (free).")
    if k == "boat_arrived":
        return "good", f"Sailed to {str(g('to')).title()}."
    if k == "boat_failed":
        return "bad", f"Couldn't get a passage from {g('npc')}."
    if k == "oracle_start":
        return "travel", "Reached level 8: off to the Oracle to leave Rookgaard."
    if k == "oracle_talk":
        return "info", f"The Oracle: “{g('heard')}” — answered “{g('said')}”."
    if k == "vocation_reset":
        return None
    if k == "party_invite":
        return "social", f"{g('leader')} invited {g('invited')} to hunt together."
    if k == "party_join":
        return "social", f"Joined {g('leader')}'s party."
    if k == "party_follow":
        return "social", f"Following party leader {g('leader')} to {area_name(g('area'))}."
    if k == "party_left":
        return "social", f"Left the party: {g('reason')}."
    if k == "guild_joined":
        return "social", f"Joined the guild {g('guild')} as {g('rank')}."
    if k == "guild_founded":
        return "social", f"Founded the guild {g('guild')}."
    if k == "chat_reply":
        return "social", f"Chatted: “{g('reply') or g('text') or ''}”"
    if k in ("pk_attack", "pk_kill"):
        return "fight", f"{'Attacked' if k == 'pk_attack' else 'Killed'} {'the bot' if g('other_is_bot') else 'the player'} {g('other')} (level {g('other_level')})."
    if k in ("defend_player", "flee_player"):
        return "fight", f"{'Fought back against' if k == 'defend_player' else 'Ran from'} {g('other')} (level {g('other_level')})."
    if k == "pk_backed_off":
        return "fight", f"Backed off from a fight with {g('other')}."
    if k == "spell_heal":
        return None
    if k == "rune_made":
        return "info", f"Made runes ({g('spell')})."
    if k == "spar_wait":
        return "social", "Waiting outside the temple for another knight to spar with."
    if k == "spar_start":
        return "social", f"Sparring with {g('partner')} (training weapons, full defense)."
    if k == "spar_end":
        return "social", f"Stopped sparring ({g('reason')}); melee skill {g('skill')}, shielding {g('shielding')}."
    if k == "quest_start":
        q = g("quest") or "brass legs"
        who = f" with {g('group')}" if g("group") else ""
        by = f" (sent by {g('by')})" if g("by") and g("by") != "themselves" else ""
        return "travel", f"Off to the {q} quest chest{who}{by}."
    if k == "quest_done":
        return "good", f"Opened the quest chest and got the {g('quest') or 'brass legs'}!"
    if k == "quest_failed":
        return "bad", f"Gave up on the {g('quest') or 'brass legs'} quest ({g('reason')})."
    if k == "stall_shopping":
        return "trade", f"Off to {g('seller')}'s stall to buy an upgrade ({g('price')} gold)."
    if k == "moved_city":
        return "travel", f"{g('from')} is crowded: moving to {g('to')} ({g('citizens_there')} bots live there) and becoming a citizen."
    if k == "repair_trip":
        return "trade", f"Off to {g('npc')} to have its worn equipment repaired ({g('cost')} gold)."
    if k == "spell_buy":
        return "trade", f"Off to {g('npc')} to learn the spell {g('spell')} ({g('price')} gold)."
    if k == "scale_too_heavy":
        return "info", f"Not enough room for the scale armor ({g('free_cap_oz')} of {g('need_oz')} oz free): hunting first, the box later."
    if k == "errand_retry":
        return "travel", f"Couldn't get through to {g('npc')}: trying again by another way (try {g('try')} of 3)."
    if k == "quest_retry":
        return "travel", f"Lost the way to the {g('quest')} quest chest: trying again with a fresh route (try {g('try')})."
    if k == "open_container":
        if g("quest_chest"):
            return "good", "Opened a quest chest."
        return None
    if k == "rescued":
        return "bad", "Was stuck underground and got rescued back to town."
    if k == "lever_pull":
        return "info", "Pulled a lever to open the way."
    if k == "directive_set":
        return "info", f"Was ordered to hunt {g('monster') or g('directive')}."
    return None  # engage, outcome, travel, link_unreachable, eat, ... : details, not news


NOISE_FOR_NOW = {"engage", "outcome", "travel", "link_unreachable", "eat", "slow_plan", "route_learned",
                 "detour", "use_link", "tidy_equipment", "spell_train", "potion", "loot", "surrounded",
                 "equip", "chat_reply", "party_invite", "tool_given", "tool_duplicates_removed",
                 "online", "party_join", "party_left", "guild_joined", "oracle_talk", "drop_junk", "drop_for_better_loot", "flee",
                 "retreat", "open_container", "lever_pull", "backpack_upgraded", "rune_made"}

# What the latest activity event means it is doing now (overrides describe()).
NOW = {
    "task_start": lambda e: ("travel", f"On the way to hunt {area_name(e.get('area'))}."),
    "task_arrived": lambda e: ("good", f"Hunting {area_name(e.get('area'))}."),
    "party_follow": lambda e: ("social", f"Following {e.get('leader')} to hunt {area_name(e.get('area'))}."),
    "errand_start": lambda e: ("trade", f"On the way to {e.get('npc')} to {'buy things' if e.get('buying') else 'sell loot'}."),
    "boat_start": lambda e: ("travel", f"On the way to {e.get('npc')}'s boat, to sail to {str(e.get('to')).title()}."),
    "spar_wait": lambda e: ("social", "Waiting outside the temple for a knight to spar with."),
    "spar_start": lambda e: ("social", f"Sparring with {e.get('partner')}."),
    "quest_start": lambda e: ("travel", f"On the way to the {e.get('quest') or 'brass legs'} quest chest" + (f" with {e.get('group')}" if e.get('group') else "") + "."),
    "oracle_start": lambda e: ("travel", "On the way to the Oracle to leave Rookgaard."),
    "stall_open": lambda e: ("trade", "Selling things at its player shop stall."),
    "gearing_up": lambda e: ("info", f"Farming gold for gear at {area_name(e.get('area'))}."),
    "task_end": lambda e: ("info", "Choosing where to go next."),
    "errand_done": lambda e: ("info", "Choosing what to do next."),
    "revived": lambda e: ("bad", "Just died and came back at the temple."),
    "order": lambda e: ("info", f"Following an order from {e.get('from')}: {e.get('order')}."),
}


def read_tail(path, size):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - size))
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if end > size:
        lines = lines[1:]  # the first one is cut
    out = []
    for raw in lines:
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def ago(t, now):
    s = int(now - t)
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min ago"
    return f"{s // 86400} days ago"


def right_now(events, now):
    """One sentence for what it is doing: the latest event that says so."""
    for e in reversed(events):
        k = e.get("e")
        if k in NOISE_FOR_NOW:
            continue
        d = NOW[k](e) if k in NOW else describe(e)
        if not d:
            continue
        kind, text = d
        t = e.get("wall_time", now)
        return kind, text, ago(t, now)
    return "info", "Nothing logged recently.", ""


def last_hour(events, now):
    s = {"kills": 0, "deaths": 0, "gold": 0, "trips": 0, "arrived": 0, "failed": 0}
    streak = 0
    for e in events:
        if now - e.get("wall_time", 0) > 3600:
            continue
        k = e.get("e")
        if k == "outcome" and e.get("won"):
            s["kills"] += 1
        elif k == "died":
            s["deaths"] += 1
        elif k == "loot":
            s["gold"] += e.get("gold") or 0
        elif k == "task_start":
            s["trips"] += 1
        elif k == "task_arrived":
            s["arrived"] += 1
            streak = 0
        elif k == "task_end" and e.get("unreachable"):
            s["failed"] += 1
            streak += 1
    s["fail_streak"] = streak
    return s


def warnings_for(hour, events, now):
    w = []
    if hour["deaths"] >= 3:
        w.append(f"died {hour['deaths']} times in the last hour")
    if hour["fail_streak"] >= 5:
        w.append(f"{hour['fail_streak']} trips in a row it couldn't reach")
    if hour["trips"] >= 3 and hour["arrived"] == 0:
        w.append("started trips but reached none this hour")
    recent = [e for e in events if now - e.get("wall_time", 0) < 900]
    if sum(1 for e in recent if e.get("e") == "link_unreachable") > 40:
        w.append("seems lost (keeps failing to reach stairs)")
    if sum(1 for e in recent if e.get("e") == "equip") > 30:
        w.append("keeps swapping equipment")
    if recent and all(e.get("e") in ("engage", "outcome") for e in recent[-30:]) and len(recent) >= 30:
        pass  # just fighting: fine
    return w


# ---- the game database ---------------------------------------------------------

# What each online bot wears and carries right now: written by the game server
# every minute (autonomous_players.cpp saveLiveSnapshot). The database only has
# it as of the bot's last save, which can be hours old.
LIVE_FRESH = 300


def live():
    def load(path):
        try:
            data = json.load(open(path))
        except (OSError, ValueError, TypeError):
            return {}
        return data if time.time() - data.get("t", 0) < LIVE_FRESH else {}
    data = _cached(str(STATE / "_live.json"), load)
    if data and time.time() - data.get("t", 0) >= LIVE_FRESH:
        return {}
    return data.get("bots", {}) if data else {}


def live_rows(name):
    b = live().get(name)
    return [tuple(r) for r in b["items"]] if b else None


def bot_rows(name=None):
    sql = ("SELECT p.id, p.name, p.level, p.vocation, p.town_id, p.posx, p.posy, p.posz, p.balance, p.lastlogin, "
           "(SELECT COUNT(*) FROM players_online o WHERE o.player_id = p.id) AS online "
           "FROM players p WHERE p.account_id BETWEEN %s AND %s")
    args = list(BOT_ACCOUNTS)
    if name:
        sql += " AND p.name = %s"
        args.append(name)
    sql += " ORDER BY p.name"
    with connections["retrowar"].cursor() as cur:
        cur.execute(sql, args)
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    now_live = live()
    for r in rows:
        b = now_live.get(r["name"])
        if b:  # fresher than the last save
            r.update(level=b["level"], town_id=b.get("town", r["town_id"]), posx=b["x"], posy=b["y"], posz=b["z"],
                     balance=b["balance"], online=1)
    return rows


def carried_rows(player_id, name=None):
    """(pid, sid, itemtype, count) of everything worn and carried: live if the server has it, else as last saved."""
    rows = live_rows(name) if name else None
    if rows is not None:
        return rows
    with connections["retrowar"].cursor() as cur:
        cur.execute("SELECT pid, sid, itemtype, count FROM player_items WHERE player_id = %s", [player_id])
        return cur.fetchall()


def equipment(player_id, name=None):
    rows = sorted((pid, t, c) for pid, sid, t, c in carried_rows(player_id, name) if 1 <= pid <= 10)
    return [{"slot": SLOTS.get(pid, pid), "item": item(t), "count": c} for pid, t, c in rows]


# Depot lockers and the depot chest inside them: shown as "Depot", not as items.
DEPOT_WRAPPERS = {3497, 3498, 3499, 3500, 3502}


def _tree(rows, top):
    """Nested items: rows are (pid, sid, itemtype, count); `top` the pids to start from.
    Stacks of the same item in one container are added up."""
    kids = {}
    for pid, sid, t, c in rows:
        kids.setdefault(pid, []).append((sid, int(t), c))

    def build(parent, depth=0):
        out = []
        merged = {}
        for sid, t, c in sorted(kids.get(parent, [])):
            sub = build(sid, depth + 1) if depth < 8 else []
            if sub or t in DEPOT_WRAPPERS:
                out.append({"item": item(t), "count": c, "children": sub, "wrapper": t in DEPOT_WRAPPERS})
            elif t in merged:
                merged[t]["count"] += max(1, c)
            else:
                merged[t] = {"item": item(t), "count": max(1, c), "children": []}
                out.append(merged[t])
        return out

    return {p: build(p) for p in top}


def _flatten_wrappers(nodes):
    out = []
    for n in nodes:
        if n.get("wrapper"):
            out.extend(_flatten_wrappers(n["children"]))
        else:
            out.append(n)
    return out


def _count(nodes):
    return sum(1 + _count(n["children"]) for n in nodes)


def backpack(player_id, name=None):
    rows = carried_rows(player_id, name)
    bag = [(pid, sid, t, c) for pid, sid, t, c in rows if pid == 3]
    if not bag:
        return None, []
    tree = _tree(rows, [bag[0][1]])[bag[0][1]]
    return item(bag[0][2]), tree


def depot(player_id):
    with connections["retrowar"].cursor() as cur:
        cur.execute("SELECT pid, sid, itemtype, count FROM player_depotitems WHERE player_id = %s", [player_id])
        rows = cur.fetchall()
    tops = sorted({pid for pid, sid, t, c in rows if pid < 100})
    tree = _tree(rows, tops)
    out = []
    for depot_id in tops:
        items = _flatten_wrappers(tree[depot_id])
        out.append({"id": depot_id, "town": TOWN_NAMES.get(depot_id, f"depot {depot_id}"), "items": items,
                    "total": _count(items)})
    return out


def town_names():
    try:
        with connections["retrowar"].cursor() as cur:
            cur.execute("SELECT id, name FROM towns")
            return {int(i): n for i, n in cur.fetchall()}
    except Exception:
        return {11: "Rookgaard"}


# Town ids from the map (data/world/map.otbm); a depot's number is its town's id.
TOWN_NAMES = {1: "Thais", 2: "Carlin", 3: "Kazordoon", 4: "Ab'Dendriel", 5: "Edron", 6: "Darashia", 7: "Venore",
              8: "Ankrahmun", 9: "Port Hope", 10: "Home", 11: "Rookgaard", 12: "Liberty Bay", 13: "Svargrond", 14: "Yalahar"}


def gold_carried(player_id, name=None):
    return sum(int(c) * {3031: 1, 3035: 100, 3043: 10000}[int(t)]
               for pid, sid, t, c in carried_rows(player_id, name) if int(t) in (3031, 3035, 3043))


def place(row):
    if not row.get("posx"):
        return ""
    z = row["posz"]
    floor = "" if z == 7 else (" (underground)" if z > 7 else " (upstairs)")
    return f"near {near_town(row['posx'], row['posy'])}{floor}"


# ---- views ------------------------------------------------------------------------

@staff_member_required
def bots_overview(request):
    now = time.time()
    rows = []
    fleet = {"bots": 0, "online": 0, "deaths": 0, "kills": 0, "gold": 0, "warnings": 0, "levels": 0}
    for r in bot_rows():
        events = read_tail(LOGS / f"{r['name']}.jsonl", TAIL_OVERVIEW)
        kind, text, when = right_now(events, now)
        hour = last_hour(events, now)
        warn = warnings_for(hour, events, now)
        if events and now - events[-1].get("wall_time", 0) < 180:
            r["online"] = 1  # logging right now (players_online is only filled while the server runs)
        rows.append({**r, "vocation_name": VOCATIONS.get(r["vocation"], "?"), "where": place(r),
                     "now_kind": kind, "now_text": text, "now_when": when, "hour": hour, "warnings": warn})
        fleet["bots"] += 1
        fleet["online"] += 1 if r["online"] else 0
        fleet["deaths"] += hour["deaths"]
        fleet["kills"] += hour["kills"]
        fleet["gold"] += hour["gold"]
        fleet["warnings"] += 1 if warn else 0
        fleet["levels"] += r["level"]
    if fleet["bots"]:
        fleet["avg_level"] = round(fleet["levels"] / fleet["bots"], 1)
    sort = request.GET.get("sort", "warnings")
    if sort == "level":
        rows.sort(key=lambda r: -r["level"])
    elif sort == "name":
        rows.sort(key=lambda r: r["name"].lower())
    else:
        rows.sort(key=lambda r: (-len(r["warnings"]), -r["online"], r["name"].lower()))
    only = request.GET.get("show", "")
    if only == "online":
        rows = [r for r in rows if r["online"]]
    elif only == "problems":
        rows = [r for r in rows if r["warnings"]]
    return render(request, "admin/bots/overview.html", {
        "title": "Bots", "rows": rows, "fleet": fleet, "sort": sort, "show": only,
        "areas_known": bool(areas()),
    })


@staff_member_required
def bot_detail(request, name):
    found = bot_rows(name)
    if not found:
        raise Http404("No such bot")
    r = found[0]
    now = time.time()
    events = read_tail(LOGS / f"{name}.jsonl", TAIL_DETAIL)
    if events and now - events[-1].get("wall_time", 0) < 180:
        r["online"] = 1
    kind, text, when = right_now(events, now)
    hour = last_hour(events, now)

    # timeline: newest first, repeats folded ("x5")
    timeline = []
    for e in reversed(events):
        d = describe(e)
        if not d:
            continue
        t = e.get("wall_time", 0)
        if timeline and timeline[-1]["text"] == d[1]:
            timeline[-1]["times"] += 1
            timeline[-1]["first"] = time.strftime("%H:%M", time.localtime(t))
            continue
        timeline.append({"kind": d[0], "text": d[1], "at": time.strftime("%d/%m %H:%M", time.localtime(t)),
                         "first": None, "times": 1})
        if len(timeline) >= 300:
            break

    state = {}
    try:
        state = json.load(open(STATE / f"{name}.json"))
    except (OSError, ValueError):
        pass
    story = [{"at": time.strftime("%d/%m %H:%M", time.localtime(t)), "text": s} for t, s in reversed(state.get("story", []))][:40]
    fears = []
    for monster, (t, level, gear) in sorted(state.get("fear", {}).items(), key=lambda kv: -kv[1][0]):
        fears.append({"monster": monster, "when": ago(t, now), "level": level})
    partners = sorted(state.get("partners", {}).items(), key=lambda kv: -kv[1])[:10]
    bag_name, bag_items = backpack(r["id"], name)
    depots = depot(r["id"])
    people = len(state.get("people", {}))

    return render(request, "admin/bots/detail.html", {
        "title": f"Bot: {name}", "bot": r, "vocation": VOCATIONS.get(r["vocation"], "?"), "where": place(r),
        "now_kind": kind, "now_text": text, "now_when": when, "hour": hour,
        "warnings": warnings_for(hour, events, now), "timeline": timeline,
        "equipment": equipment(r["id"], name), "gold": gold_carried(r["id"], name), "story": story, "fears": fears,
        "partners": partners, "people": people, "directive": state.get("directive") or "",
        "bag_name": bag_name, "bag_items": bag_items, "bag_total": _count(bag_items), "depots": depots,
    })
