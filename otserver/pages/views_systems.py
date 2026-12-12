from django.conf import settings
from functools import lru_cache
"""
"Systems" documentation pages: crafting professions, Farming, Forge and
Gates. All recipe/dungeon/constant data is read live off the game server's
own source files (see systems_data.py) rather than duplicated here, so
these pages can't go stale after a balance update.
"""
from django.http import Http404
from django.shortcuts import render

from . import systems_data as sysdata

# key -> (display title, lua filename, the item you use to open the station)
PROFESSIONS = {
    "blacksmith": ("Blacksmith", "blacksmith.lua", "an anvil"),
    "tailoring": ("Tailoring", "tailoring.lua", "a dresser"),
    "alchemy": ("Alchemy", "alchemy.lua", "a cauldron"),
}


def systems_index(request):
    return render(request, "pages/systems_index.html", {})


# Professions not open in game yet (data/lib/lib.lua PROFESSIONS_OPEN): their pages
# are hidden until they are released -- take a name out of here to show it again.
HIDDEN_PROFESSIONS = {"blacksmith", "tailoring", "alchemy"}


def profession_detail(request, key):
    info = PROFESSIONS.get(key)
    if not info or key in HIDDEN_PROFESSIONS:
        raise Http404("Unknown profession")
    title, filename, station_item = info
    station, recipes = sysdata.parse_profession(filename)
    recipes = sorted(recipes, key=lambda r: r.get("levelRequired", 0))
    for r in recipes:
        r["timeDisplay"] = sysdata.format_duration(r.get("craftTime"))

    # A profession with ranks (blacksmith) is laid out like Cooking: one
    # section per rank, the station upgrade closing each. What a forged item
    # is (attack, defense, armor) stands where a dish's bonus does; a recipe
    # that makes neither a weapon nor armor is a material for the others.
    ranks = []
    rank_order = station.get("rankOrder")
    if rank_order:
        items = sysdata._items_srv()
        descriptions = sysdata.parse_item_descriptions()
        used_as_material = {m.get("id") for r in recipes for m in r.get("materials", [])}
        by_rank: dict[str, list] = {letter: [] for letter in rank_order}
        upgrade_by_target = {}
        for r in recipes:
            it = items.get(r.get("resultItem"), {})
            r["stats"] = [
                {"kind": kind, "text": f"{label} {it[field]}"}
                for field, label, kind in (("attack", "Attack", "skill"), ("defense", "Defense", "mana"), ("armor", "Armor", "health"))
                if it.get(field)
            ]
            # A material is what another recipe here uses (bars, thread, cloth);
            # anything else without stats (a potion, a bag) gets its description.
            r["isMaterial"] = r.get("resultItem") in used_as_material
            r["note"] = "" if r["stats"] or r["isMaterial"] else descriptions.get(r.get("resultItem"), "")
            if r.get("unlocksRank"):
                upgrade_by_target[r["unlocksRank"]] = r
            elif r.get("rank") in by_rank:
                by_rank[r["rank"]].append(r)
        for i, letter in enumerate(rank_order):
            made = by_rank[letter]
            next_letter = rank_order[i + 1] if i + 1 < len(rank_order) else None
            levels = [m.get("levelRequired", 0) for m in made]
            ranks.append(
                {
                    "letter": letter,
                    "recipes": made,
                    "level_range": f"levels {min(levels)}-{max(levels)}" if levels else "",
                    "upgrade_to_next": upgrade_by_target.get(next_letter),
                }
            )
    return render(
        request,
        "pages/systems_profession.html",
        {
            "title": title,
            "key": key,
            "station": station,
            "station_item": station_item,
            "station_name": station.get("stationName", "station"),
            "recipes": recipes,
            "ranks": ranks,
        },
    )


def cooking_detail(request):
    station, recipes = sysdata.parse_profession("cooking.lua")
    rank_order = station.get("rankOrder", ["E", "D", "C", "B", "A"])

    # Feast dishes (have a rank) grouped for display; the oven-upgrade
    # recipes and any rankless utility recipe (Chef's Hourglass) are called
    # out on their own instead of hiding inside a rank's dish list.
    by_rank: dict[str, list] = {r: [] for r in rank_order}
    upgrades = []
    utility = []
    buffs = sysdata.parse_feast_buffs()
    descriptions = sysdata.parse_item_descriptions()
    for r in sorted(recipes, key=lambda r: r.get("levelRequired", 0)):
        r["timeDisplay"] = sysdata.format_duration(r.get("craftTime"))
        # What eating the dish gives (read from the same table the game uses).
        # A ranked recipe with no buff is a seasoning, an ingredient for the
        # next rank's dishes rather than something you eat.
        buff = buffs.get(r.get("resultItem"))
        if buff:
            r["bonuses"] = sysdata.format_feast_bonuses(buff)
            r["buffDuration"] = sysdata.format_buff_duration(buff)
        elif r.get("rank") and not r.get("unlocksRank"):
            r["isSeasoning"] = True
            r["seasoningNote"] = descriptions.get(r.get("resultItem"), "")
        if r.get("unlocksRank"):
            upgrades.append(r)
        elif r.get("rank") in by_rank:
            by_rank[r["rank"]].append(r)
        else:
            utility.append(r)

    upgrade_by_target = {u["unlocksRank"]: u for u in upgrades}
    ranks = []
    for i, letter in enumerate(rank_order):
        dishes = by_rank.get(letter, [])
        next_letter = rank_order[i + 1] if i + 1 < len(rank_order) else None
        levels = [d.get("levelRequired", 0) for d in dishes]
        ranks.append(
            {
                "letter": letter,
                "dishes": dishes,
                "level_range": f"levels {min(levels)}-{max(levels)}" if levels else "",
                "upgrade_to_next": upgrade_by_target.get(next_letter),
            }
        )

    return render(
        request,
        "pages/systems_cooking.html",
        {
            "station": station,
            "ranks": ranks,
            "utility": utility,
        },
    )


def _strip_article(name: str) -> str:
    for article in ("an ", "a "):
        if name.startswith(article):
            return name[len(article):]
    return name


def farming_detail(request):
    if "farming" in HIDDEN_PROFESSIONS:
        raise Http404("Not open yet")
    farming = sysdata.parse_farming()
    prices = sysdata.parse_seed_prices()
    names = sysdata.parse_item_name_by_id()
    decay = sysdata.parse_item_decay()
    pile_delay = farming["pile_delay_seconds"]

    plants = []
    for sp in farming["species"]:
        # Growth is the engine's own item decay: each stage turns into the
        # next after its TotalExpireTime, until the fully grown item.
        stage_seconds = []
        current, seen = sp["headId"], set()
        while current != sp["terminalId"] and current in decay and current not in seen:
            seen.add(current)
            seconds, target = decay[current]
            stage_seconds.append(seconds)
            current = target
        grow = sum(stage_seconds)
        w, h = max(1, sp["footprint"][0]), max(1, sp["footprint"][1])
        lo, hi = sp["yieldCount"]
        plants.append(
            {
                "name": sp["name"].capitalize(),
                "plantName": _strip_article(names.get(sp["terminalId"], sp["name"])),
                "terminalId": sp["terminalId"],
                "bagId": sp["bagId"],
                "bagName": _strip_article(names.get(sp["bagId"], "")),
                "bagPrice": prices.get(sp["bagId"]),
                "space": f"{w}\u00d7{h}",
                "spaceTiles": w * h,
                "stages": len(stage_seconds),
                "growSeconds": pile_delay + grow,
                "growDisplay": sysdata.format_duration(pile_delay + grow),
                "yieldId": sp["yieldId"],
                "yieldName": _strip_article(names.get(sp["yieldId"], "")),
                "yieldRange": f"{lo}" if lo == hi else f"{lo}-{hi}",
            }
        )
    plants.sort(key=lambda p: (p["growSeconds"], p["name"]))
    return render(
        request,
        "pages/systems_farming.html",
        {
            "plants": plants,
            # Only worth a column (and a paragraph) when plants really differ in size.
            "show_space": any(p["spaceTiles"] > 1 for p in plants),
            "pile_delay": sysdata.format_duration(pile_delay) if pile_delay else "",
            "dirt_count": len(farming["dirt_ids"]),
            "vendor": sysdata.parse_seed_vendor_name(),
        },
    )


def forge_detail(request):
    forge = sysdata.parse_forge_constants()
    orbs = sysdata.parse_forge_ability_orbs()
    return render(request, "pages/systems_forge.html", {"forge": forge, "orbs": orbs})


def _floor(z):
    if z == 7:
        return "Surface"
    return f"{z - 7} below" if z > 7 else f"{7 - z} up"


def _hunting_grounds(areas):
    """The areas of one level bracket as hunting grounds: spots near the same city with the
    same monsters are one ground (the map has dozens of near-identical small spawns), its
    biggest spot giving the coordinates. Creatures worth no experience are left out."""
    import re
    grounds = {}
    for a in areas:
        worth = [m for m in a["monsters"] if m["exp"] > 0]
        if not worth:
            continue
        key = (a["city"], tuple(sorted(m["name"] for m in worth)))
        g = grounds.get(key)
        if g is None:
            g = grounds[key] = {
                "city": a["city"],
                "monsters": [dict(m, slug=re.sub(r"[^a-z0-9]+", "-", m["name"].lower()).strip("-"))
                             for m in sorted(worth, key=lambda m: -m["exp"])],
                "spots": 0, "spawns": 0, "min_level": a["min_level"], "premium": False, "best": a,
            }
        g["spots"] += 1
        g["spawns"] += a["spawns"]
        g["min_level"] = min(g["min_level"], a["min_level"])
        g["premium"] = g["premium"] or (a["premium"] and a["city"] != "Rookgaard")
        if a["spawns"] > g["best"]["spawns"]:
            g["best"] = a
    out = []
    for g in grounds.values():
        b = g.pop("best")
        g.update(x=b["x"], y=b["y"], z=b["z"], floor=_floor(b["z"]),
                 top_exp=g["monsters"][0]["exp"],
                 title=" & ".join(m["name"] for m in g["monsters"][:2]) + (" +" if len(g["monsters"]) > 2 else ""),
                 search=" ".join([g["city"]] + [m["name"] for m in g["monsters"]]).lower())
        out.append(g)
    out.sort(key=lambda g: (g["min_level"], -g["spawns"]))
    return out


GROUNDS_PER_TAB = 60  # the most substantial ones: a thousand cards made a 2 MB page


@lru_cache(maxsize=None)
def _guide_brackets():
    data = sysdata.parse_hunting_guide()
    areas = sysdata.discover_hunting_areas()
    brackets = []
    for b in data["brackets"]:
        lo, hi = b["from"], b["to"] or 9999
        grounds = _hunting_grounds([a for a in areas if lo <= a["min_level"] < hi])
        total = len(grounds)
        grounds = sorted(sorted(grounds, key=lambda g: -g["spawns"])[:GROUNDS_PER_TAB],
                         key=lambda g: (g["min_level"], -g["spawns"]))
        for g in grounds:
            for m in g["monsters"]:
                m["img"] = settings.STATIC_URL.rstrip("/") + "/assets/img/monsters/" + m["slug"] + ".png?v=2"
            g["monsters_shown"] = g["monsters"][:6]
            g["monsters_more"] = max(0, len(g["monsters"]) - 6)
        if grounds:
            brackets.append({"from": b["from"], "to": b["to"], "grounds": grounds, "total": total,
                             "cities": sorted({g["city"] for g in grounds})})
    return brackets


def hunting_guide(request):
    gates = sysdata.parse_gates()
    return render(request, "pages/hunting_guide.html", {"brackets": _guide_brackets(), "gate_tiers": gates.get("tiers", [])})


def gates_detail(request):
    data = sysdata.parse_gates()
    return render(request, "pages/systems_gates.html", data)


def refine_detail(request):
    data = sysdata.parse_refine()
    tiers = []
    for tier in sorted(data["tiers"]):
        levels = [
            {"level": lvl, **data["tiers"][tier][lvl]}
            for lvl in sorted(data["tiers"][tier])
        ]
        tiers.append(
            {
                "tier": tier,
                "currency": data["tier_currency"].get(tier),
                "refine_item": data["tier_refine_item"].get(tier),
                "levels": levels,
                "equipment": data["equipment_by_tier"].get(tier, []),
            }
        )
    return render(request, "pages/systems_refine.html", {"tiers": tiers})


def player_shop_detail(request):
    return render(request, "pages/systems_playershop.html", sysdata.parse_player_shop())


def durability_detail(request):
    return render(request, "pages/systems_durability.html", sysdata.parse_durability())


def spells_detail(request):
    return render(request, "pages/systems_spells.html", sysdata.parse_spells())


def char_market_detail(request):
    return render(request, "pages/systems_charmarket.html", {})
