"""
Reads crafting/gates/forge data straight out of the live game server's Lua
(and, for Forge, C++) source so the Systems pages can never drift from what
actually ships in-game -- there is no separate copy of this data to forget
to update after a balance change.

Not a general Lua parser: it only understands the specific, consistently
formatted table-literal style this codebase's game-data files use (see
data/lib/custom/professions/*.lua and data/lib/custom/gates.lua). If a file
is reformatted into something these regexes don't expect, the corresponding
page will come back with missing/empty fields rather than raising -- callers
should treat every field as optional.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings

GAME_SERVER_DIR = Path(getattr(settings, "GAME_SERVER_DIR", "/home/retrowar"))
PROFESSIONS_DIR = GAME_SERVER_DIR / "data" / "lib" / "custom" / "professions"
GATES_LUA = GAME_SERVER_DIR / "data" / "lib" / "custom" / "gates.lua"
GAME_CPP = GAME_SERVER_DIR / "src" / "game.cpp"
SEED_VENDOR_NPC = GAME_SERVER_DIR / "data" / "npc" / "seed_vendor.npc"
FORGE_ORB_LUA = GAME_SERVER_DIR / "data" / "actions" / "scripts" / "forge_ability_orb.lua"
REFINE_LUA = GAME_SERVER_DIR / "data" / "actions" / "scripts" / "refine_system.lua"
ITEMS_SRV = GAME_SERVER_DIR / "data" / "items" / "items.srv"
COOKING_FEAST_LUA = GAME_SERVER_DIR / "data" / "actions" / "scripts" / "misc" / "cooking_feast.lua"
FARMING_SPECIES_LUA = GAME_SERVER_DIR / "data" / "lib" / "custom" / "farming_species.lua"
SEED_BAG_LUA = GAME_SERVER_DIR / "data" / "actions" / "scripts" / "misc" / "seed_bag.lua"
PLAYERSHOP_MIGRATION = GAME_SERVER_DIR / "data" / "migrations" / "12.lua"
TALKACTIONS_XML = GAME_SERVER_DIR / "data" / "talkactions" / "talkactions.xml"
IOPLAYERSHOP_H = GAME_SERVER_DIR / "src" / "ioplayershop.h"

_LINE_COMMENT_RE = re.compile(r"--\[\[.*?\]\]|--[^\n]*", re.S)
_SCALAR_RE = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|(-?\d+(?:\.\d+)?))')
_KV_HEADER_RE = re.compile(r'\[?"?([A-Za-z0-9_ \'\.]+?)"?\]?\s*=\s*\{')


def _strip_comments(text: str) -> str:
    return _LINE_COMMENT_RE.sub("", text)


def _extract_balanced(text: str, open_brace_idx: int) -> tuple[str, int]:
    """text[open_brace_idx] must be '{'. Returns (inner_text, index_after_close)."""
    depth = 0
    for i in range(open_brace_idx, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : i], i + 1
    raise ValueError("unbalanced braces")


def _find_balanced_after(text: str, key: str) -> tuple[str | None, str]:
    """Finds `key = { ... }`, returns (inner_text, text_with_that_span_removed)."""
    m = re.search(re.escape(key) + r"\s*=\s*\{", text)
    if not m:
        return None, text
    inner, after = _extract_balanced(text, m.end() - 1)
    return inner, text[: m.start()] + text[after:]


def _split_top_level_objects(text: str) -> list[str]:
    """Splits a table body into its top-level `{ ... }` element chunks."""
    objs = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == "{":
            inner, after = _extract_balanced(text, i)
            objs.append(inner)
            i = after
        else:
            i += 1
    return objs


def _split_top_level_kv(text: str) -> list[tuple[str, str]]:
    """Splits a table body into (key, inner_text) pairs for entries shaped
    like `key = { ... }` or `["key"] = { ... }`, skipping non-table scalars."""
    results = []
    i, n = 0, len(text)
    while i < n:
        m = _KV_HEADER_RE.match(text, i)
        if m:
            inner, after = _extract_balanced(text, m.end() - 1)
            results.append((m.group(1).strip(), inner))
            i = after
        else:
            i += 1
    return results


def _parse_scalars(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for m in _SCALAR_RE.finditer(text):
        key = m.group(1)
        if m.group(2) is not None:
            out[key] = m.group(2)
        else:
            val = m.group(3)
            out[key] = float(val) if "." in val else int(val)
    return out


def _parse_recipe_chunk(chunk: str) -> dict[str, Any]:
    materials_inner, top_text = _find_balanced_after(chunk, "materials")
    recipe = _parse_scalars(top_text)
    recipe["materials"] = [
        _parse_scalars(m) for m in _split_top_level_objects(materials_inner or "")
    ]
    return recipe


def format_duration(seconds: Any) -> str:
    """Human-readable craft time -- these range from a few seconds
    (Blacksmith/Tailoring/Alchemy, low-rank Cooking) up to several hours
    (high-rank Cooking feast dishes), so plain seconds stops being readable
    fast."""
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return str(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        minutes = seconds / 60
        return f"{minutes:g}m"
    hours = seconds / 3600
    return f"{hours:g}h"


@lru_cache(maxsize=None)
def parse_profession(filename: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Returns (station_config, recipes) for a CraftingStation-based
    profession file (blacksmith.lua / cooking.lua / tailoring.lua /
    alchemy.lua)."""
    text = _strip_comments((PROFESSIONS_DIR / filename).read_text(encoding="utf-8"))

    recipes_inner, head = _find_balanced_after(text, "recipes")
    recipes = [_parse_recipe_chunk(c) for c in _split_top_level_objects(recipes_inner or "")]

    station = _parse_scalars(head)
    rank_match = re.search(r"rankOrder\s*=\s*\{([^}]*)\}", head)
    if rank_match:
        station["rankOrder"] = re.findall(r'"([^"]*)"', rank_match.group(1))

    return station, recipes


@lru_cache(maxsize=None)
def parse_farming() -> dict[str, Any]:
    """The seed-bag farming system: the species table from
    farming_species.lua (which bag plants what, its first and last growth
    stage, the room it needs and what harvesting it yields), the dirt ids you
    plant on, and how long a planted seed waits as a dirt pile before it
    sprouts (seed_bag.lua)."""
    text = _strip_comments(FARMING_SPECIES_LUA.read_text(encoding="utf-8"))
    body, _ = _find_balanced_after(text, "FarmingSpecies")
    species: list[dict[str, Any]] = []
    for chunk in _split_top_level_objects(body or ""):
        entry: dict[str, Any] = {}
        fm = re.search(r"footprint\s*=\s*\{\s*(\d+)\s*,\s*(\d+)\s*\}", chunk)
        if fm:
            entry["footprint"] = (int(fm.group(1)), int(fm.group(2)))
            chunk = chunk.replace(fm.group(0), "")
        ym = re.search(r"yieldCount\s*=\s*\{\s*(\d+)\s*,\s*(\d+)\s*\}", chunk)
        if ym:
            entry["yieldCount"] = (int(ym.group(1)), int(ym.group(2)))
            chunk = chunk.replace(ym.group(0), "")
        scalars = _parse_scalars(chunk)
        if "yieldCount" in scalars:  # a plain number means a fixed amount
            scalars["yieldCount"] = (scalars["yieldCount"], scalars["yieldCount"])
        entry.update(scalars)
        if entry.get("bagId") and entry.get("terminalId"):
            species.append(entry)

    dirt_ids: list[int] = []
    dm = re.search(r"FarmingSpecies\.dirtIds\s*=\s*\{([^}]*)\}", text)
    if dm:
        dirt_ids = [int(x) for x in re.findall(r"\d+", dm.group(1))]

    pile_delay = 0
    if SEED_BAG_LUA.exists():
        pm = re.search(r"PILE_DELAY_MS\s*=\s*([0-9*\s]+)", _strip_comments(SEED_BAG_LUA.read_text(encoding="utf-8")))
        if pm:
            product = 1
            for factor in pm.group(1).split("*"):
                if factor.strip():
                    product *= int(factor)
            pile_delay = product // 1000
    return {"species": species, "dirt_ids": dirt_ids, "pile_delay_seconds": pile_delay}


@lru_cache(maxsize=None)
def parse_item_decay() -> dict[int, tuple[int, int]]:
    """TypeID -> (TotalExpireTime seconds, ExpireTarget id) for every item
    that decays into another, read from items.srv. The farming growth stages
    are chained this way, so summing along a chain gives a plant's growth
    time."""
    if not ITEMS_SRV.exists():
        return {}
    out: dict[int, tuple[int, int]] = {}
    current_id = None
    for line in ITEMS_SRV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        m = re.match(r"TypeID\s*=\s*(\d+)", line)
        if m:
            current_id = int(m.group(1))
            continue
        if current_id is None or not line.startswith("Attributes"):
            continue
        t = re.search(r"TotalExpireTime\s*=\s*(\d+)", line)
        e = re.search(r"ExpireTarget\s*=\s*(\d+)", line)
        if t and e:
            out[current_id] = (int(t.group(1)), int(e.group(1)))
    return out


@lru_cache(maxsize=None)
def parse_seed_vendor_name() -> str:
    """The seed vendor NPC's display name (its `Name = "..."` line)."""
    if not SEED_VENDOR_NPC.exists():
        return ""
    m = re.search(r'^Name\s*=\s*"([^"]+)"', SEED_VENDOR_NPC.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else ""


@lru_cache(maxsize=None)
def parse_seed_prices() -> dict[int, int]:
    """Maps seed itemId -> gold price, read from the seed vendor NPC's
    keyword-purchase lines (e.g. `"tomato seeds" -> Type=5963, Amount=1,
    Price=5, ...`)."""
    if not SEED_VENDOR_NPC.exists():
        return {}
    text = SEED_VENDOR_NPC.read_text(encoding="utf-8")
    prices = {}
    for m in re.finditer(r"Type=(\d+),\s*Amount=\d+,\s*Price=(\d+)", text):
        prices[int(m.group(1))] = int(m.group(2))
    return prices


_GET_ITEM_ID_BY_NAME_RE = re.compile(r'id\s*=\s*getItemIdByName\("([^"]+)"\)')


def _resolve_reward(chunk: str) -> dict[str, Any]:
    """Same as _parse_scalars, but also resolves `id = getItemIdByName("Name")`
    -- most of gates.lua's rewards look up their item id by name at runtime
    instead of writing a literal TypeID, and _parse_scalars' regex (a bare
    number or a quoted string) never matches a function call, so those
    rewards were coming back with no `id` at all and no icon on the page."""
    reward = _parse_scalars(chunk)
    if "id" not in reward:
        m = _GET_ITEM_ID_BY_NAME_RE.search(chunk)
        if m:
            item_id = parse_item_names().get(m.group(1).lower())
            if item_id:
                reward["id"] = item_id
    return reward



SPAWN_XML = GAME_SERVER_DIR / "data" / "world" / "map-spawn.xml"
MONSTERS_DIR = GAME_SERVER_DIR / "data" / "monster"

# Same rule the autonomous player uses to decide what suits a level
# (src/bot_tasks.cpp: strongest monster XP <= 4 * level + 12, areas are
# 40-tile cells with at least 3 spawns) so the guide and the bot agree.
_HUNT_CELL = 40
_HUNT_MIN_SPAWNS = 3
HUNT_REGIONS_JSON = GAME_SERVER_DIR / "data" / "hunting_regions.json"
_LEVEL_BRACKETS = ((1, 10), (10, 20), (20, 35), (35, 50), (50, 80), (80, 9999))


@lru_cache(maxsize=None)
def _monster_stats() -> dict[str, tuple[int, int]]:
    """monster name (lowercase) -> (experience, max health)."""
    import xml.etree.ElementTree as ET

    out: dict[str, tuple[int, int]] = {}
    index = MONSTERS_DIR / "monsters.xml"
    if not index.exists():
        return out
    for node in ET.parse(index).getroot().iter("monster"):
        name, file = node.get("name"), node.get("file")
        if not name or not file or not (MONSTERS_DIR / file).exists():
            continue
        try:
            # The game's own parser (pugixml) is lenient about a stray BOM,
            # leading whitespace or a malformed XML declaration in these
            # files; ElementTree isn't, and silently skipped half of them.
            text = (MONSTERS_DIR / file).read_text(encoding="utf-8-sig", errors="replace").lstrip()
            text = re.sub(r"^<\?xml[^>]*\?>", "", text).lstrip()
            root = ET.fromstring(text)
            exp = int(root.get("experience", "0"))
            health = root.find("health")
            out[name.lower()] = (exp, int(health.get("max", "0")) if health is not None else 0)
        except (ET.ParseError, ValueError):
            continue
    return out


@lru_cache(maxsize=None)
def _hunt_regions() -> dict[str, Any]:
    """Towns (with temple positions) and which are still locked, from
    data/hunting_regions.json -- shared with the bot's task system."""
    import json

    return json.loads(HUNT_REGIONS_JSON.read_text(encoding="utf-8"))


def _nearest_town(x: int, y: int) -> str:
    """Same rule as src/bot_tasks.cpp: the town whose temple is closest by
    Chebyshev distance."""
    return min(_hunt_regions()["towns"], key=lambda t: max(abs(x - t["x"]), abs(y - t["y"])))["name"]


@lru_cache(maxsize=None)
def discover_hunting_areas() -> list[dict[str, Any]]:
    """Every hunting area discovered from the spawn file (uncapped)."""
    import xml.etree.ElementTree as ET

    if not SPAWN_XML.exists():
        return []

    stats = _monster_stats()
    cells: dict[tuple, dict] = {}
    for spawn in ET.parse(SPAWN_XML).getroot().iter("spawn"):
        try:
            cx, cy, cz = (int(spawn.get(k)) for k in ("centerx", "centery", "centerz"))
        except (TypeError, ValueError):
            continue
        cell = cells.setdefault((cx // _HUNT_CELL, cy // _HUNT_CELL, cz),
                                {"n": 0, "sx": 0, "sy": 0, "mon": {}})
        cell["n"] += 1
        cell["sx"] += cx
        cell["sy"] += cy
        for m in spawn.iter("monster"):
            name = (m.get("name") or "").lower()
            if name in stats:
                cell["mon"][name] = cell["mon"].get(name, 0) + 1

    areas = []
    for (_, _, z), c in cells.items():
        if c["n"] < _HUNT_MIN_SPAWNS or not c["mon"]:
            continue
        max_exp = max(stats[n][0] for n in c["mon"])
        if max_exp <= 0:
            continue
        x, y = c["sx"] // c["n"], c["sy"] // c["n"]
        town = _nearest_town(x, y)
        if town in _hunt_regions()["locked"]:
            continue
        premium = any(z["x1"] <= x <= z["x2"] and z["y1"] <= y <= z["y2"] for z in _hunt_regions().get("premium_zones", []))
        top = sorted(c["mon"], key=lambda n: stats[n][0], reverse=True)[:6]
        areas.append({
            "x": x, "y": y, "z": z,
            "city": town,
            "premium": premium,
            "min_level": max(1, -(-(max_exp - 12) // 4)),
            "max_exp": max_exp,
            "spawns": c["n"],
            "monsters": [{"name": n.title(), "exp": stats[n][0], "hp": stats[n][1]} for n in top],
        })

    return areas


@lru_cache(maxsize=None)
def parse_hunting_guide() -> dict[str, Any]:
    """The same areas grouped by the level they suit, for the website page."""
    areas = discover_hunting_areas()
    brackets = []
    for lo, hi in _LEVEL_BRACKETS:
        group = sorted((a for a in areas if lo <= a["min_level"] < hi),
                       key=lambda a: (a["min_level"], -a["spawns"]))
        if group:
            brackets.append({
                "from": lo, "to": hi if hi < 9999 else None,
                "areas": group[:40], "total": len(group),
            })
    return {"brackets": brackets}


@lru_cache(maxsize=None)
def parse_gates() -> dict[str, Any]:
    text = _strip_comments(GATES_LUA.read_text(encoding="utf-8"))

    levels_inner, _ = _find_balanced_after(text, "GATES_SYSTEM.rank_suggested_level")
    rank_levels: dict[str, dict[str, Any]] = {}
    if levels_inner:
        for tier, body in _split_top_level_kv(levels_inner):
            rank_levels[tier] = _parse_scalars(body)

    dungeons_inner, _ = _find_balanced_after(text, "GATES_SYSTEM.dungeons")
    tiers: dict[str, list[dict[str, Any]]] = {}
    if dungeons_inner:
        for tier, tier_body in _split_top_level_kv(dungeons_inner):
            dungeon_list = []
            for name, body in _split_top_level_kv(tier_body):
                theme_m = re.search(r'theme\s*=\s*"([^"]*)"', body)
                party_m = re.search(r"party_size\s*=\s*(\d+)", body)
                boss_inner, _ = _find_balanced_after(body, "boss")
                boss = _parse_scalars(boss_inner or "")
                rewards_inner, _ = _find_balanced_after(body, "rewards")
                rewards = [
                    _resolve_reward(r) for r in _split_top_level_objects(rewards_inner or "")
                ]
                dungeon_list.append(
                    {
                        "name": name,
                        "theme": theme_m.group(1) if theme_m else "",
                        "party_size": int(party_m.group(1)) if party_m else None,
                        "boss_name": boss.get("name", ""),
                        "rewards": rewards,
                        "suggested": rank_levels.get(tier, {}),
                    }
                )
            tiers[tier] = dungeon_list

    # Preserve a sensible tier ordering (E -> SS) rather than dict insertion
    # order from the source file, which may not match.
    tier_order = ["E", "D", "C", "B", "A", "S", "SS"]
    ordered_tiers = [(t, tiers[t]) for t in tier_order if t in tiers]
    ordered_tiers += [(t, d) for t, d in tiers.items() if t not in tier_order]

    return {"tiers": ordered_tiers, "rank_levels": rank_levels}


@lru_cache(maxsize=None)
def parse_forge_constants() -> dict[str, Any]:
    """Pulls the handful of Forge balance constants straight out of
    game.cpp -- see the `isForgeEligible`/fusion block in Game::playerForgeFusion."""
    text = GAME_CPP.read_text(encoding="utf-8")
    defaults = {
        "max_tier": 4,
        "dust_fusion": 100,
        "chance_base": 50,
        "tier_loss_base": 100,
        "bonus_chance": 5,
        "tier_prices": [5000, 15000, 35000, 75000],
    }

    def find_int(name: str) -> int | None:
        m = re.search(re.escape(name) + r"\s*=\s*(\d+)", text)
        return int(m.group(1)) if m else None

    max_tier = find_int("FORGE_MAX_TIER") or defaults["max_tier"]
    prices_m = re.search(
        r"FORGE_TIER_PRICES\[FORGE_MAX_TIER\]\s*=\s*\{([^}]*)\}", text
    )
    prices = (
        [int(p.strip()) for p in prices_m.group(1).split(",") if p.strip()]
        if prices_m
        else defaults["tier_prices"]
    )

    return {
        "max_tier": max_tier,
        "dust_fusion": find_int("FORGE_DUST_FUSION") or defaults["dust_fusion"],
        "chance_base": find_int("FORGE_CHANCE_BASE") or defaults["chance_base"],
        "tier_loss_base": find_int("FORGE_TIER_LOSS_BASE") or defaults["tier_loss_base"],
        "bonus_chance": find_int("FORGE_BONUS_CHANCE") or defaults["bonus_chance"],
        "tier_prices": prices,
        "tiers": list(range(max_tier)),
    }


@lru_cache(maxsize=None)
def parse_forge_ability_orbs() -> list[dict[str, Any]]:
    if not FORGE_ORB_LUA.exists():
        return []
    text = _strip_comments(FORGE_ORB_LUA.read_text(encoding="utf-8"))
    inner, _ = _find_balanced_after(text, "ORB_ABILITIES")
    orbs = []
    for orb_id, body in _split_top_level_kv(inner or ""):
        data = _parse_scalars(body)
        orbs.append({"id": orb_id, "label": data.get("label", ""), "value": data.get("value")})
    return orbs


def _parse_scalar_map(text: str) -> dict[int, Any]:
    """Parses a flat `[N] = value,` table (numeric keys, scalar values --
    not nested `{...}` entries) into {int: value}."""
    out: dict[int, Any] = {}
    for m in re.finditer(r"\[(\d+)\]\s*=\s*(-?\d+(?:\.\d+)?|\"[^\"]*\")", text):
        key = int(m.group(1))
        raw = m.group(2)
        if raw.startswith('"'):
            out[key] = raw.strip('"')
        else:
            out[key] = float(raw) if "." in raw else int(raw)
    return out


@lru_cache(maxsize=None)
def parse_item_names() -> dict[str, int]:
    """Maps a lowercased item name (article stripped: "a sword" -> "sword")
    to its TypeID, built once from items.srv. Refine's equipment table
    identifies items purely by name, so this is how the Refining page finds
    an icon/id for each. First definition of a name wins on duplicates."""
    if not ITEMS_SRV.exists():
        return {}
    text = ITEMS_SRV.read_text(encoding="utf-8")
    out: dict[str, int] = {}
    current_id = None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"TypeID\s*=\s*(\d+)", line)
        if m:
            current_id = int(m.group(1))
            continue
        m = re.match(r'Name\s*=\s*"([^"]*)"', line)
        if m and current_id is not None:
            name = m.group(1).strip()
            for article in ("an ", "a "):
                if name.startswith(article):
                    name = name[len(article):]
                    break
            out.setdefault(name.lower(), current_id)
    return out


@lru_cache(maxsize=None)
def parse_item_name_by_id() -> dict[int, str]:
    """Reverse of parse_item_names(): TypeID -> display name (article kept,
    e.g. "a platinum coin"). Used for the currencies referenced by id in
    refine_system.lua's paymentByTier/itemByTier."""
    if not ITEMS_SRV.exists():
        return {}
    text = ITEMS_SRV.read_text(encoding="utf-8")
    out: dict[int, str] = {}
    current_id = None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"TypeID\s*=\s*(\d+)", line)
        if m:
            current_id = int(m.group(1))
            continue
        m = re.match(r'Name\s*=\s*"([^"]*)"', line)
        if m and current_id is not None and current_id not in out:
            out[current_id] = m.group(1).strip()
    return out


@lru_cache(maxsize=None)
def parse_item_descriptions() -> dict[int, str]:
    """TypeID -> its items.srv Description line (empty items are left out)."""
    if not ITEMS_SRV.exists():
        return {}
    text = ITEMS_SRV.read_text(encoding="utf-8")
    out: dict[int, str] = {}
    current_id = None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"TypeID\s*=\s*(\d+)", line)
        if m:
            current_id = int(m.group(1))
            continue
        m = re.match(r'Description\s*=\s*"([^"]*)"', line)
        if m and current_id is not None and m.group(1).strip():
            out.setdefault(current_id, m.group(1).strip())
    return out


@lru_cache(maxsize=None)
def parse_feast_buffs() -> dict[int, dict[str, Any]]:
    """Cooking dish item id -> its buff, read from FEAST_BUFFS in
    cooking_feast.lua (the table the game itself applies when a dish is
    eaten). Items that aren't in it -- the seasonings -- have no buff."""
    if not COOKING_FEAST_LUA.exists():
        return {}
    text = _strip_comments(COOKING_FEAST_LUA.read_text(encoding="utf-8"))
    m = re.search(r"local\s+FEAST_BUFFS\s*=\s*\{", text)
    if not m:
        return {}
    body, _ = _extract_balanced(text, m.end() - 1)
    out: dict[int, dict[str, Any]] = {}
    for entry in re.finditer(r"\[(\d+)\]\s*=\s*\{", body):
        inner, _ = _extract_balanced(body, entry.end() - 1)
        buff: dict[str, Any] = {}
        # regen fields hold a nested { amount, tickMs } -- pull them out first
        for key in ("hpRegen", "manaRegen"):
            rm = re.search(key + r"\s*=\s*\{\s*(\d+)\s*,\s*(\d+)\s*\}", inner)
            if rm:
                buff[key] = (int(rm.group(1)), int(rm.group(2)))
                inner = inner.replace(rm.group(0), "")
        buff.update(_parse_scalars(inner))
        out[int(entry.group(1))] = buff
    return out


_SKILL_BONUS_LABELS = {
    "sword": "Sword fighting",
    "club": "Club fighting",
    "axe": "Axe fighting",
    "fist": "Fist fighting",
    "distance": "Distance fighting",
    "magic": "Magic level",
    "shield": "Shielding",
}


def _seconds(ms: int) -> str:
    seconds = ms / 1000
    return f"{seconds:g}s"


def format_feast_bonuses(buff: dict[str, Any]) -> list[dict[str, str]]:
    """A dish's buff as display chips: [{"kind": "skill", "text": "+2 Sword
    fighting"}, ...]. `kind` only picks the chip colour."""
    chips: list[dict[str, str]] = []
    for key, label in _SKILL_BONUS_LABELS.items():
        if key in buff:
            chips.append({"kind": "skill", "text": f"+{buff[key]} {label}"})
    if "maxHitPoints" in buff:
        chips.append({"kind": "health", "text": f"+{buff['maxHitPoints']} Max health"})
    if "maxHitPointsPercent" in buff:
        chips.append({"kind": "health", "text": f"+{buff['maxHitPointsPercent'] - 100}% Max health"})
    if "maxManaPoints" in buff:
        chips.append({"kind": "mana", "text": f"+{buff['maxManaPoints']} Max mana"})
    if "maxManaPointsPercent" in buff:
        chips.append({"kind": "mana", "text": f"+{buff['maxManaPointsPercent'] - 100}% Max mana"})
    if "speed" in buff:
        chips.append({"kind": "speed", "text": f"+{buff['speed']} Speed"})
    if "hpRegen" in buff:
        amount, ms = buff["hpRegen"]
        chips.append({"kind": "regen", "text": f"+{amount} Health every {_seconds(ms)}"})
    if "manaRegen" in buff:
        amount, ms = buff["manaRegen"]
        chips.append({"kind": "regen", "text": f"+{amount} Mana every {_seconds(ms)}"})
    return chips


def format_buff_duration(buff: dict[str, Any]) -> str:
    minutes = int(buff.get("ticks", 0)) // 60000
    return f"{minutes} min" if minutes else ""


@lru_cache(maxsize=None)
def parse_player_shop() -> dict[str, Any]:
    """The handful of facts about the in-world player vending shop system
    that actually live in the server source, rather than being pure
    documentation prose: the default listing fee (data/migrations/12.lua,
    the table that stores it), the talkaction words that open it
    (data/talkactions/talkactions.xml), and the header comment in
    src/ioplayershop.h describing the model, kept here mainly so a page
    reload notices if that comment -- and so the underlying design -- ever
    changes."""
    out: dict[str, Any] = {"fee_percent": 10, "shop_words": "!shop", "offline_words": "!offlineshop"}

    if PLAYERSHOP_MIGRATION.exists():
        m = re.search(r"fee_percent.*?DEFAULT\s+(\d+)", PLAYERSHOP_MIGRATION.read_text(encoding="utf-8"), re.S)
        if m:
            out["fee_percent"] = int(m.group(1))

    if TALKACTIONS_XML.exists():
        text = TALKACTIONS_XML.read_text(encoding="utf-8")
        m = re.search(r'words="([^"]+)"\s+script="playershop\.lua"', text)
        if m:
            out["shop_words"] = m.group(1)
        m = re.search(r'words="([^"]+)"\s+script="offlineshop\.lua"', text)
        if m:
            out["offline_words"] = m.group(1)

    return out


@lru_cache(maxsize=None)
def parse_refine() -> dict[str, Any]:
    text = _strip_comments(REFINE_LUA.read_text(encoding="utf-8"))

    levels_inner, _ = _find_balanced_after(text, "local refineLevel")
    if levels_inner is None:
        levels_inner, _ = _find_balanced_after(text, "refineLevel")
    tiers: dict[int, dict[int, dict[str, Any]]] = {}
    for tier_key, tier_body in _split_top_level_kv(levels_inner or ""):
        levels = {}
        for level_key, level_body in _split_top_level_kv(tier_body):
            levels[int(level_key)] = _parse_scalars(level_body)
        tiers[int(tier_key)] = levels

    payment_inner, _ = _find_balanced_after(text, "paymentByTier")
    payment_by_tier = _parse_scalar_map(payment_inner or "")

    item_inner, _ = _find_balanced_after(text, "itemByTier")
    item_by_tier = _parse_scalar_map(item_inner or "")

    equip_inner, _ = _find_balanced_after(text, "refineEquipments")
    equipment: dict[str, dict[str, Any]] = {}
    for name, body in _split_top_level_kv(equip_inner or ""):
        data = _parse_scalars(body)
        equipment[name] = {"tier": data.get("tier"), "type": data.get("type")}

    item_ids = parse_item_names()
    by_tier: dict[int, list[dict[str, Any]]] = {}
    for name, info in equipment.items():
        tier = info.get("tier")
        if tier is None:
            continue
        by_tier.setdefault(tier, []).append(
            {"name": name, "type": info.get("type"), "itemId": item_ids.get(name)}
        )
    for items in by_tier.values():
        items.sort(key=lambda i: (i["type"] or "", i["name"]))

    names_by_id = parse_item_name_by_id()
    tier_currency = {
        tier: {"id": item_id, "name": names_by_id.get(item_id, "?")}
        for tier, item_id in payment_by_tier.items()
    }
    tier_refine_item = {
        tier: {"id": item_id, "name": names_by_id.get(item_id, "?")}
        for tier, item_id in item_by_tier.items()
    }

    return {
        "tiers": tiers,
        "tier_currency": tier_currency,
        "tier_refine_item": tier_refine_item,
        "equipment_by_tier": dict(sorted(by_tier.items())),
    }


# ---- durability & repairs (src/item.h Item::hasDurability / smithValue) -------
ITEMS_SRV = GAME_SERVER_DIR / "data" / "items" / "items.srv"
BOT_SHOPS = GAME_SERVER_DIR / "data" / "bot_shops.json"
SPELLS_XML = GAME_SERVER_DIR / "data" / "spells" / "spells.xml"
ITEM_DURABILITY = 1000  # Item::ITEM_DURABILITY
REPAIR_TIER_LEVEL = {1: 1, 2: 21, 3: 41, 4: 61, 5: 81}  # blacksmith_anvil.lua TIER_LEVEL (where ranks E-A start)


def _items_srv():
    """{id: {"name", "attack", "defense", "armor", "durable"}} from items.srv."""
    import re
    out = {}
    text = ITEMS_SRV.read_text(encoding="latin-1")
    for m in re.finditer(r"TypeID\s*=\s*(\d+)\n(.*?)(?=\n\s*\n|\Z)", text, re.S):
        body = m.group(2)
        name = re.search(r'Name\s*=\s*"([^"]*)"', body)
        flags = re.search(r"Flags\s*=\s*\{([^}]*)\}", body)
        attrs = re.search(r"Attributes\s*=\s*\{([^}]*)\}", body)
        a = attrs.group(1) if attrs else ""
        f = flags.group(1) if flags else ""

        def num(key):
            k = re.search(key + r"=(-?\d+)", a)
            return int(k.group(1)) if k else 0
        wt = re.search(r"WeaponType=(\w+)", a)
        weapon = wt.group(1).lower() if wt else ""
        armor = num("ArmorValue")
        durable = "Cumulative" not in f and (armor > 0 or weapon in ("sword", "club", "axe", "shield", "distance"))
        out[int(m.group(1))] = {
            "name": name.group(1) if name else str(m.group(1)),
            "attack": num("Attack"), "defense": num("Defense"), "armor": armor,
            "weapon": weapon, "durable": durable,
        }
    return out


def _smith_value(it):
    stats = it["attack"] + it["defense"] + 4 * it["armor"]
    return max(20, stats * stats // 2)


def parse_durability():
    """Example repair prices for the gear the NPCs sell, and who repairs."""
    import json
    import math
    items = _items_srv()
    shops = json.loads(BOT_SHOPS.read_text())["npcs"]
    seen = {}
    for n in shops:
        for e in n.get("sells", []):
            it = items.get(e["id"])
            if it and it["durable"] and e["id"] not in seen:
                v = _smith_value(it)
                tier = min(5, 1 + v // 500)
                seen[e["id"]] = {
                    "id": e["id"], "name": it["name"].removeprefix("a ").removeprefix("an "),
                    "kind": "armor" if it["armor"] else (it["weapon"] or "weapon"),
                    "value": v, "tier": tier, "npc_full": v * 3 // 10,
                    "bars_full": max(1, math.ceil(tier * 2)), "level": REPAIR_TIER_LEVEL[tier],
                }
    smiths = sorted({n["name"] for n in shops if n.get("repair")})
    gear = sorted(seen.values(), key=lambda g: (g["tier"], g["value"]))
    return {"gear": gear, "smiths": smiths, "tier_levels": sorted(REPAIR_TIER_LEVEL.items())}


def parse_spells():
    """Spells that must be bought, with level, magic level, price and teachers."""
    import json
    import re
    xml = SPELLS_XML.read_text(encoding="latin-1")
    info = {}
    for m in re.finditer(r"<(instant|conjure)\b([^>]*)>", xml):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(2)))
        if attrs.get("needlearn") != "1":
            continue
        name = attrs.get("name", "")
        info[name.lower()] = {
            "name": name, "words": attrs.get("words", ""),
            "level": int(attrs.get("lvl", attrs.get("level", 0)) or 0),
            "maglv": int(attrs.get("maglv", 0) or 0),
            "rune": m.group(1) == "conjure",
        }
    shops = json.loads(BOT_SHOPS.read_text())["npcs"]
    for n in shops:
        for o in n.get("spells", []):
            s = info.get(o["name"].lower())
            if not s:
                continue
            s.setdefault("price", o["price"])
            s["price"] = min(s["price"], o["price"])
            s.setdefault("vocations", set()).add(o["voc"] or "All")
            s.setdefault("teachers", set()).add(n["name"])
    spells = []
    for s in info.values():
        if "price" not in s:
            continue
        s["premium"] = s["price"] // 2
        s["vocations"] = ", ".join(sorted(s["vocations"]))
        s["teachers"] = ", ".join(sorted(s["teachers"])[:6]) + ("…" if len(s["teachers"]) > 6 else "")
        spells.append(s)
    spells.sort(key=lambda s: (s["level"], s["maglv"], s["price"]))
    return {"spells": spells}
