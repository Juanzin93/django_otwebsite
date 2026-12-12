import os
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_GET
from django.contrib import messages
from django.shortcuts import render, redirect
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse, Http404, HttpResponseBadRequest
from django.utils.html import escape
from django.urls import reverse
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.template.loader import render_to_string
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.core.mail import EmailMultiAlternatives
from django.db.models import F
from django.utils.timezone import now
from . import ot_worlds  # per-world highscores / online (website_worlds.py)

import re
import time
from typing import Dict, List, Optional
from .forms import EmailUpdateForm, SignUpForm
from .server_status import query_ot_status, query_ot_players
from .db import DB
from .items_service import SLOT_NAMES
from urllib.parse import urlencode

db = DB(retries=2)
OT_DB_ALIAS = getattr(settings, "OT_DB_ALIAS", "retrowar")  # or "otserv" if you use a 2nd DB

SKILL_COLUMNS = {
    "level": "p.experience",  # ranking shown as "Level" but sorted by real experience (avoids GM-set levels with 0 exp ranking above genuine players)
    "magic": "p.maglevel",
    "shielding": "p.skill_shielding",
    "distance": "p.skill_dist",
    "club": "p.skill_club",
    "sword": "p.skill_sword",
    "axe": "p.skill_axe",
    "fist": "p.skill_fist",
    "fishing": "p.skill_fishing",
    "online time": "p.onlinetime",
    "best exp day": "p.dailyExp",
    "best exp week": "p.weeklyExp",
    "best exp month": "p.monthlyExp",
}

SKILLS = list(SKILL_COLUMNS.keys())

# vocation groups (with promotions)
VOC_GROUPS = {
    "all": None,
    "sorcerer": [1, 5],
    "druid":    [2, 6],
    "paladin":  [3, 7],
    "knight":   [4, 8],
}
VOCATIONS = list(VOC_GROUPS.keys())

@login_required
def account_manage(request):
    # Email update
    email_form = EmailUpdateForm(request.POST or None, initial={"email": request.user.email})
    if request.method == "POST" and request.POST.get("update_email") and email_form.is_valid():
        request.user.email = email_form.cleaned_data["email"]
        request.user.save(update_fields=["email"])
        messages.success(request, "Email updated.")
        return redirect("account_manage")

    # Pull characters by linked OT account id on the user profile
    acc_id = request.user.username
    characters = []
    if acc_id:
        characters = db.run("select", """
            SELECT id, name, level, vocation
                FROM players
                WHERE account_id = %s
            ORDER BY name ASC
        """, [acc_id])
        for c in characters:
            c["online"] = 0

    coins = db.run("select", """
            SELECT coins
                FROM accounts
                WHERE id = %s
        """, [acc_id])
    from .views_register import invite_box
    return render(request, "pages/account_manage.html", {
        "email_form": email_form,
        "characters": characters,
        "acc_coins": coins[0]["coins"] if coins else 0,
        "invite": invite_box(request, acc_id, characters) if acc_id else None,
    })

def home(request):
    return render(request, "pages/index.html")

def news(request):
    return render(request, "pages/news.html", {})

def gallery(request):
    yt_ids = ["78n9H3Pxt8s", "-4n3egV13GE"]
    return render(request, "pages/gallery.html", {"yt_ids": yt_ids})

def signup(request):
    # Placeholder for signup view logic
    return render(request, "accounts/signup.html", {})

def dictfetchall(cur):
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]

def highscores(request):
    # pagination
    try:
        page = int(request.GET.get("page", 1) or 1)
    except ValueError:
        page = 1
    page = max(1, page)

    # filters
    selected_skill = (request.GET.get("skill") or "level").lower()
    if selected_skill not in SKILLS:
        selected_skill = "level"

    selected_vocation = (request.GET.get("vocation") or "all").lower()
    if selected_vocation not in VOCATIONS:
        selected_vocation = "all"

    # base query
    base_sql = """
        SELECT p.*, a.country
          FROM players p
     LEFT JOIN accounts a ON a.id = p.account_id
    """

    # each world has its own highscores (?world=, default BestServerRetro); Lucera's AI characters are left out
    selected_world = ot_worlds.world_from(request)
    params = [selected_world]
    # characters on admin accounts (game master and above) are not ranked
    conditions = ["COALESCE(a.type, 1) < 4", "p.world_id = %s", ot_worlds.NOT_AI_SQL]
    if VOC_GROUPS[selected_vocation]:
        ids = VOC_GROUPS[selected_vocation]
        # turn IN list into placeholders
        ph = ", ".join(["%s"] * len(ids))
        conditions.append(f"p.vocation IN ({ph})")
        params.extend(ids)
    base_sql += " WHERE " + " AND ".join(conditions)

    # order
    order_by = f"{SKILL_COLUMNS[selected_skill]} DESC, p.name ASC"

    rows, meta = db.run(
        "paginate",
        base_sql,
        params,
        order_by=order_by,
        page=page,
        per_page=25,
    )

    # pager window
    window = 2
    start = max(1, meta["page"] - window)
    end = min(meta["total_pages"], meta["page"] + window)
    page_range = range(start, end + 1)

    # build querystring minus page (so your pager links can append &page=)
    q = request.GET.copy()
    q.pop("page", None)
    querystring = q.urlencode()

    return render(request, "pages/highscores.html", {
        "players": rows,

        # pager
        "page": meta["page"],
        "total_pages": meta["total_pages"],
        "page_range": page_range,
        "has_prev": meta["has_prev"],
        "has_next": meta["has_next"],
        "start_index": meta["start_index"],
        "querystring": querystring,

        # filters panel
        "skills": SKILLS,
        "vocations": VOCATIONS,
        "selected_skill": selected_skill,
        "selected_vocation": selected_vocation,
        "worlds": ot_worlds.worlds(),
        "selected_world": selected_world,
        "world_name": ot_worlds.world(selected_world)["name"],
    })


@require_GET
def server_status(request):
    host = settings.OT_STATUS_HOST
    world_id = ot_worlds.world_from(request)  # each world answers on its own status port
    port = int(ot_worlds.status_port(world_id))
    timeout = float(getattr(settings, "OT_STATUS_TIMEOUT", 3.0))
    min_interval = int(getattr(settings, "OT_STATUS_MIN_INTERVAL", 15))  # seconds
    retries = int(getattr(settings, "OT_STATUS_RETRIES", 1))
    backoff = float(getattr(settings, "OT_STATUS_RETRY_DELAY", 1.0))

    now = time.time()
    last_ts = cache.get(f"ot_status_last_ts_{world_id}", 0.0)
    cached = cache.get(f"ot_status_json_{world_id}")

    if cached and (now - last_ts) < min_interval:
        return JsonResponse(cached)

    # single-flight guard (5s)
    if not cache.add(f"ot_status_lock_{world_id}", "1", timeout=5):
        # someone else is querying, serve whatever we have
        if cached:
            return JsonResponse(cached)

    try:
        try:
            data = query_ot_status(host, port, timeout=timeout, retries=retries, backoff=backoff)
        except Exception as e:
            data = {"online": False, "error": str(e)}
        cache.set(f"ot_status_json_{world_id}", data, 120)
        cache.set(f"ot_status_last_ts_{world_id}", time.time(), 120)
        return JsonResponse(data)
    finally:
        cache.delete(f"ot_status_lock_{world_id}")



def _fmt_uptime(secs: int) -> str:
    secs = int(secs or 0)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d: return f"{d}d {h}h {m}m"
    if h: return f"{h}h {m}m"
    return f"{m}m"

def server_info(request):
    try:
        data = query_ot_status(
            settings.OT_STATUS_HOST,
            settings.OT_STATUS_PORT,
            getattr(settings, "OT_STATUS_TIMEOUT", 5.0),
            retries=1, backoff=1.2,
        )
        uptime_human = _fmt_uptime(data["server"].get("uptime_sec", 0))
    except Exception as e:
        data = {"online": False, "error": str(e), "players": {"online": 0, "max": 0, "peak": 0},
                "server": {"uptime_sec": 0}, "rates": {}, "map": {}, "motd": ""}
        uptime_human = "—"

    return render(request, "pages/server_info.html", {
        "status": data,
        "uptime_human": uptime_human,
    })


def server_players(request):
    data = query_ot_players(
        settings.OT_STATUS_HOST,
        ot_worlds.status_port(ot_worlds.world_from(request)),  # ?world=
        getattr(settings, "OT_STATUS_TIMEOUT", 5.0),
        retries=1, backoff=1.0,
    )
    
    names = [p.get("name") for p in data.get("list", []) if p.get("name")]
    if names:
        # Dedup
        uniq = list({n: None for n in names}.keys())

        # Detect FK to accounts (account_id vs accountid)
        acc_fk = "account_id" if db._has_column("players", "account_id") else ("accountid" if db._has_column("players", "accountid") else None)
        if not acc_fk:
            raise RuntimeError("players table has no account FK column (account_id/accountid)")

        # Helper: if column exists use it, else constant alias
        def col_or_zero(tbl, col, alias=None):
            alias = alias or col
            return (f"{tbl}.{col} AS {alias}") if db._has_column("players", col) else (f"0 AS {alias}")

        # Build SELECT pieces (fallback to 0 if column missing)
        sel_looktype   = col_or_zero("p", "looktype")
        sel_lookaddons = col_or_zero("p", "lookaddons")
        sel_lookhead   = col_or_zero("p", "lookhead")
        sel_lookbody   = col_or_zero("p", "lookbody")
        sel_looklegs   = col_or_zero("p", "looklegs")
        sel_lookfeet   = col_or_zero("p", "lookfeet")

        # Mount column varies or is absent; try common aliases
        if db._has_column("players", "lookmount"):
            sel_lookmount = "p.lookmount AS lookmount"
        elif db._has_column("players", "mount"):
            sel_lookmount = "p.mount AS lookmount"
        elif db._has_column("players", "lookmountid"):
            sel_lookmount = "p.lookmountid AS lookmount"
        else:
            sel_lookmount = "0 AS lookmount"

        def chunks(seq, n=500):
            for i in range(0, len(seq), n):
                yield seq[i:i+n]

        rows = []
        for batch in chunks(uniq, 500):
            placeholders = ",".join(["%s"] * len(batch))
            sql = f"""
                SELECT
                    p.name,
                    p.level,
                    {sel_looktype},
                    {sel_lookaddons},
                    {sel_lookhead},
                    {sel_lookbody},
                    {sel_looklegs},
                    {sel_lookfeet},
                    {sel_lookmount},
                    TRIM(COALESCE(a.country, '')) AS country
                FROM players p
                LEFT JOIN accounts a ON a.id = p.{acc_fk}
                WHERE p.name IN ({placeholders})
            """
            rows.extend(db.run("select", sql, batch) or [])

        by_name = {r["name"]: r for r in rows}

        enriched = []
        for p in data.get("list", []):
            row = by_name.get(p.get("name"))
            if row:
                p.update({
                    "looktype":   int(row.get("looktype", 0)),
                    "lookaddons": int(row.get("lookaddons", 0)),
                    "lookhead":   int(row.get("lookhead", 0)),
                    "lookbody":   int(row.get("lookbody", 0)),
                    "looklegs":   int(row.get("looklegs", 0)),
                    "lookfeet":   int(row.get("lookfeet", 0)),
                    "lookmount":  int(row.get("lookmount", 0)),
                    "country":    (row.get("country") or "").strip(),
                    "level":      row.get("level", p.get("level", 0)),
                })
            enriched.append(p)
        data["list"] = enriched
    return JsonResponse(data)

def online_list(request):
    # one tab per world; the page's script asks server_players?world= for the list
    selected_world = ot_worlds.world_from(request)
    return render(request, "pages/online.html", {
        "worlds": ot_worlds.worlds(),
        "selected_world": selected_world,
        "world_name": ot_worlds.world(selected_world)["name"],
    })

def search_character(request):
    q = (request.GET.get("q") or "").strip()
    matches = []

    if q:
        # Exact match → redirect to detail if found
        exact = db.run(
            "select_one",
            """
            SELECT p.*
              FROM players p
             WHERE LOWER(p.name) = LOWER(:q)
             LIMIT 1
            """,
            {"q": q},
        )
        if exact:
            return redirect("character_detail", name=exact["name"])

        # Fuzzy list
        matches = db.run(
            "select",
            """
            SELECT p.name, p.level, p.vocation
              FROM players p
             WHERE p.name LIKE :like
          ORDER BY p.name ASC
             LIMIT 25
            """,
            {"like": f"%{q}%"},
        )

    return render(request, "pages/search_character.html", {"q": q, "matches": matches})


def character_detail(request, name: str):
    # Basic character + account fields (tweak columns to match your schema)
    p = db.run(
        "select_one",
        """
        SELECT p.*,
               a.premdays, a.created AS account_created, a.country
          FROM players p
     LEFT JOIN accounts a ON a.id = p.account_id
         WHERE p.name = :name
         LIMIT 1
        """,
        {"name": name},
    )
    if not p:
        raise Http404("Character not found")

    # (Optional) Guild info — adapt table/columns if you have them
    try:
        guild = db.run(
            "select_one",
            """
            SELECT g.name AS guild_name, r.name AS rank_name
              FROM guild_membership gm
              JOIN guilds g ON g.id = gm.guild_id
              LEFT JOIN guild_ranks r ON r.id = gm.rank_id
             WHERE gm.player_id = (
                   SELECT id FROM players WHERE name = :name LIMIT 1
             )
             LIMIT 1
            """,
            {"name": name},
        )
    except Exception:
        guild = None

    # Recent deaths (ignore if table absent)
    try:
        deaths = db.run(
            "select",
            """
            SELECT d.time, d.level, d.killed_by
              FROM player_deaths d
              JOIN players pp ON pp.id = d.player_id
             WHERE pp.name = :name
          ORDER BY d.time DESC
             LIMIT 10
            """,
            {"name": name},
        )
    except Exception:
        deaths = []

    account_chars = db.run(
        "select",
        "SELECT name, level, vocation FROM players "
        "WHERE account_id=:aid AND deleted=0 ORDER BY name",
        {"aid": p["account_id"]}
    )

    online_names = set()
    try:
        live = query_ot_players(settings.OT_STATUS_HOST,
                                settings.OT_STATUS_PORT,
                                getattr(settings, "OT_STATUS_TIMEOUT", 3.0))
        if live.get("online"):
            # normalize for safe comparison
            online_names = {row["name"].casefold() for row in live.get("list", [])}
    except Exception:
        # optional: keep a tiny DB fallback (or remove to rely ONLY on live)
        rows = db.run(
            "select",
            "SELECT name FROM players WHERE account_id=:aid AND lastlogin > lastlogout",
            {"aid": p["account_id"]}
        )
        online_names = {r["name"].casefold() for r in rows}

    # annotate account list
    for c in account_chars:
        c["online"] = (c["name"].casefold() in online_names)

    # header badge for this character
    online = (p["name"].casefold() in online_names)

    # Skills (map your column names)
    skills = [
        {"label": "Magic",     "value": p.get("maglevel", 0)},
        {"label": "Shielding", "value": p.get("skill_shielding", 0)},
        {"label": "Distance",  "value": p.get("skill_dist", 0)},
        {"label": "Club",      "value": p.get("skill_club", 0)},
        {"label": "Sword",     "value": p.get("skill_sword", 0)},
        {"label": "Axe",       "value": p.get("skill_axe", 0)},
        {"label": "Fist",      "value": p.get("skill_fist", 0)},
        {"label": "Fishing",   "value": p.get("skill_fishing", 0)},
    ]

    return render(request, "pages/character_detail.html", {
        "p": p,
        "guild": guild,
        "deaths": deaths,
        "skills": skills,
        "online": online,
        "account_chars": account_chars,
    })

def character_inventory(request, name):
    """
    Returns the container tree hanging from an equipped slot (default: 3 = backpack).
    You can pass ?slot=1..10 to pick other slots.
    """
    pid = db._get_player_id(name)
    info = db._detect_items_table()
    if not info:
        raise Http404("Items table not found")

    table     = info["table"]
    pcol      = info["player_col"]
    count_col = info["count_col"]
    attr_col  = info["attr_col"]

    # pull all items for this player
    rows = db.run("select", f"""
        SELECT pid, sid, itemtype
               {", " + count_col if count_col else ""}
               {", " + attr_col  if attr_col  else ""}
          FROM {table}
         WHERE {pcol} = :pid
    """, {"pid": pid})

    # normalize + index
    items: List[Dict] = [db._encode_item(r, count_col, attr_col) for r in rows]
    by_sid: Dict[int, Dict] = {it["sid"]: it for it in items}

    # children map
    children: Dict[int, List[Dict]] = {}
    for it in items:
        parent = it["pid"]
        children.setdefault(parent, []).append(it)

    # Which slot to traverse from? default backpack (3)
    try:
        root_slot = int(request.GET.get("slot", "3"))
    except ValueError:
        root_slot = 3
    root_slot = max(1, min(10, root_slot))

    # Find containers equipped in that slot (items whose pid == root_slot)
    roots = [it for it in items if it["pid"] == root_slot]

    # recursively attach children by pid == parent sid
    def build(node):
        sid = node["sid"]
        node_children = [build(c) for c in children.get(sid, [])]
        return {
            **node,
            "children": node_children
        }

    tree = [build(r) for r in roots]

    return JsonResponse({
        "name": name,
        "slot": root_slot,
        "slot_name": SLOT_NAMES.get(root_slot, str(root_slot)),
        "containers": tree,
    })

def character_equipment(request, name):
    pid = db._get_player_id(name)
    info = db._detect_items_schema()
    if not info:
        raise Http404("Items table not found")

    table   = info["table"]
    slotcol = info["slot_col"]
    mode    = info["mode"]

    rows = db.run("select", f"""
        SELECT itemtype, count, attributes, {slotcol} AS slot, sid
          FROM {table}
         WHERE player_id = :pid AND {slotcol} BETWEEN 1 AND 10
         ORDER BY {slotcol} ASC, sid ASC
    """, {"pid": pid})

    equip_by_slot = {}
    for r in rows:
        s = int(r["slot"])
        if s not in equip_by_slot:
            equip_by_slot[s] = r

    slots = []
    for s in range(1, 11):
        item = equip_by_slot.get(s)
        if item:
            slots.append({
                "slot": s,
                "slot_name": SLOT_NAMES.get(s, str(s)),
                "itemtype": int(item["itemtype"]),
                "count": int(item.get("count") or 1),
                # encode BLOB as hex for JSON
                "attributes_hex": db._to_hex_or_none(item.get("attributes")),
            })
        else:
            slots.append({
                "slot": s,
                "slot_name": SLOT_NAMES.get(s, str(s)),
                "itemtype": None,
                "count": 0,
                "attributes_hex": None,
            })

    return JsonResponse({
        "name": name,
        "schema": mode,          # "slot" or "pid"
        "equipment": slots,
    })

def _detect_depot_table() -> Optional[Dict[str, str]]:
    """
    Returns info about the depot items table:
      { table, player_col, count_col, attr_col, sid_col, pid_col, depot_col or None }
    or None if not found.
    """
    for table in ("players_depotitems", "player_depotitems"):
        if not db._table_exists(table):
            continue
        cols = set(db._columns(table))

        # player id column varies across forks
        pcol = "player_id" if "player_id" in cols else ("playerid" if "playerid" in cols else None)
        if not pcol:  # must have some player column
            continue

        sid_col = "sid" if "sid" in cols else None
        pid_col = "pid" if "pid" in cols else None
        if not (sid_col and pid_col):
            continue

        count_col = "count" if "count" in cols else None
        attr_col  = "attributes" if "attributes" in cols else ( "attr" if "attr" in cols else None )
        depot_col = "depot_id" if "depot_id" in cols else None

        return {
            "table": table, "player_col": pcol, "count_col": count_col,
            "attr_col": attr_col, "sid_col": sid_col, "pid_col": pid_col,
            "depot_col": depot_col,
        }
    return None

def character_depot(request, name):
    """
    GET /character/<name>/depot.json
    Supports both schemas:
      - old (7.4): no depot_id column
      - newer TFS: has depot_id (locker per town)
    Returns trees built via pid/sid linkage.
    """
    # player id
    try:
        pid = db._get_player_id(name)
    except Exception:
        raise Http404("Character not found")

    info = _detect_depot_table()
    if not info:
        raise Http404("Depot table not found")

    table     = info["table"]
    pcol      = info["player_col"]
    count_col = info["count_col"]
    attr_col  = info["attr_col"]
    sid_col   = info["sid_col"]
    pid_col   = info["pid_col"]
    depot_col = info["depot_col"]

    # Optional filter by depot_id (if that column exists)
    depot_filter = None
    if depot_col:
        q = request.GET.get("depot")
        if q is not None:
            try:
                depot_filter = int(q)
            except ValueError:
                depot_filter = None

    # Build WHERE / args
    where = f"{pcol} = %s"
    args  = [pid]
    if depot_col and depot_filter is not None:
        where += f" AND {depot_col} = %s"
        args.append(depot_filter)

    # Pull all rows for this player's depot items
    select_cols = [pid_col, sid_col, "itemtype"]
    if count_col: select_cols.append(count_col)
    if attr_col:  select_cols.append(attr_col)
    if depot_col: select_cols.append(depot_col)

    rows = db.run("select",
        f"SELECT {', '.join(select_cols)} FROM {table} WHERE {where}",
        args
    )

    # Normalize and index
    items: List[Dict] = []
    lockers: Dict[Optional[int], List[Dict]] = {}  # key: depot_id or None
    for r in rows:
        it = db._encode_item(r, count_col, attr_col)
        # attach depot id if available
        it["depot_id"] = r.get(depot_col) if depot_col else None
        items.append(it)
        key = it["depot_id"]
        lockers.setdefault(key, []).append(it)

    def build_tree(item_list: List[Dict]) -> List[Dict]:
        # index children by parent pid (pid is either slot or parent sid; here: parent sid)
        by_parent: Dict[int, List[Dict]] = {}
        by_sid: Dict[int, Dict] = {}
        for it in item_list:
            by_sid[it["sid"]] = it
        for it in item_list:
            by_parent.setdefault(it["pid"], []).append(it)

        # roots are pid==0 (top-level inside locker)
        roots = by_parent.get(0, [])
        def build(node):
            kids = by_parent.get(node["sid"], [])
            return {**node, "children": [build(c) for c in kids]}
        return [build(r) for r in roots]

    # Assemble JSON
    out_lockers = []
    for dep_id, lst in sorted(lockers.items(), key=lambda kv: (kv[0] is None, kv[0])):
        out_lockers.append({
            "depot_id": dep_id,
            "containers": build_tree(lst),
        })

    return JsonResponse({
        "name": name,
        "has_depot_id": bool(depot_col),
        "lockers": out_lockers,
    })

def _get_acc_id_from_user(user):
    return user.username

def _table_exists(table):
    try:
        return db._table_exists(table)
    except Exception:
        return False

def _is_player_online(pid: int) -> bool:
    if _table_exists("players_online"):
        return bool(db.run("scalar", "SELECT 1 FROM players_online WHERE player_id=%s", [pid]))
    return False

@login_required
def account_character_edit(request, pid: int):
    acc_id = _get_acc_id_from_user(request.user)
    if not acc_id:
        raise Http404("No linked OT account.")

    # Ownership check + fetch current fields
    row = db.run("select_one",
                 "SELECT id, account_id, name, hidden, comment FROM players WHERE id=%s",
                 [pid])
    if not row:
        raise Http404("Character not found.")
    if int(row["account_id"]) != int(acc_id):
        return HttpResponseBadRequest("Not your character.")

    if request.method == "POST":
        comment = (request.POST.get("comment") or "").strip()
        hidden  = 1 if (request.POST.get("hidden") == "on") else 0

        # optional: block if online
        if _is_player_online(pid):
            return HttpResponseBadRequest("Character must be offline to edit.")

        db.run("execute",
               "UPDATE players SET comment=%s, hidden=%s WHERE id=%s",
               [comment, hidden, pid])
        return redirect("account_manage")

    # GET -> show form
    ctx = {
        "char": row,
        "back_url": reverse("account_manage"),
    }
    return render(request, "pages/character_edit.html", ctx)

CHARACTER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z '\-]{2,24}$")
MAX_CHARACTERS_PER_ACCOUNT = 20

LUCERA_WORLD_ID = 2  # the ranked war world (server/lucera in the bestserverretro repo)

LUCERA_VOCATIONS = {"5": "Master Sorcerer", "6": "Elder Druid", "7": "Royal Paladin", "8": "Elite Knight"}

def create_character(acc_id, name, sex_value, world_value="1", vocation_value="8"):
    """Makes a level 1 character on the account. Returns an error text, or None when it was made.
    (Used by the character page and by account creation.)"""
    existing = db.run("scalar",
                      "SELECT COUNT(*) FROM players WHERE account_id=%s AND deleted=0",
                      [acc_id]) or 0
    if existing >= MAX_CHARACTERS_PER_ACCOUNT:
        return f"You've reached the maximum of {MAX_CHARACTERS_PER_ACCOUNT} characters for this account."
    if not CHARACTER_NAME_RE.match(name):
        return "Name must be 3–25 letters, spaces, apostrophes or hyphens, and start with a letter."
    if db.run("scalar", "SELECT 1 FROM players WHERE name=%s", [name]):
        return "That name is already taken."
    sex = 1 if sex_value == "1" else 0
    lucera = str(world_value) == str(LUCERA_WORLD_ID)
    looktype = 128 if sex == 1 else 136
    db.insert("players", {
        "name": name,
        "account_id": acc_id,
        # Lucera: the vocation is the lobby default (it can be changed there before each match)
        "vocation": (int(vocation_value) if str(vocation_value) in LUCERA_VOCATIONS else 8) if lucera else 0,
        "health": 150,
        "healthmax": 150,
        "mana": 0,
        "manamax": 0,
        "cap": 400,
        "soul": 100,
        "town_id": 1 if lucera else 11,
        "posx": 32369 if lucera else 32345,
        "posy": 32241 if lucera else 32218,
        "posz": 7,
        "conditions": b"",
        "comment": "",
        "sex": sex,
        "looktype": looktype,
        "skill_fist": 10,
        "skill_club": 10,
        "skill_sword": 10,
        "skill_axe": 10,
        "skill_dist": 10,
        "skill_shielding": 10,
        "skill_fishing": 10,
        "world_id": LUCERA_WORLD_ID if lucera else 1,
        "created": int(time.time()),
    })
    return None


@login_required
def account_character_create(request):
    acc_id = _get_acc_id_from_user(request.user)
    if not acc_id:
        raise Http404("No linked OT account.")

    error = None
    name_value = ""
    sex_value = "1"
    world_value = "1"
    vocation_value = "8"

    if request.method == "POST":
        name_value = (request.POST.get("name") or "").strip()
        sex_value = request.POST.get("sex") or "1"
        world_value = request.POST.get("world") or "1"
        vocation_value = request.POST.get("vocation") or "8"

        error = create_character(acc_id, name_value, sex_value, world_value, vocation_value)
        if not error:
            messages.success(request, f"Character '{name_value}' created!")
            return redirect("account_manage")

    return render(request, "pages/character_create.html", {
        "error": error,
        "name_value": name_value,
        "sex_value": sex_value,
        "world_value": world_value,
        "vocation_value": vocation_value,
        "lucera_vocations": [("5", "Sorcerer"), ("6", "Druid"), ("7", "Paladin"), ("8", "Knight")],
        "back_url": reverse("account_manage"),
    })

@login_required
def account_character_delete(request, pid: int):
    acc_id = _get_acc_id_from_user(request.user)
    if not acc_id:
        raise Http404("No linked OT account.")

    row = db.run("select_one",
                 "SELECT id, account_id, name, deleted FROM players WHERE id=%s",
                 [pid])
    if not row:
        raise Http404("Character not found.")
    if int(row["account_id"]) != int(acc_id):
        return HttpResponseBadRequest("Not your character.")

    if request.method == "POST":
        # Optional: require confirm field; JS confirm in template also included.
        if _is_player_online(pid):
            return HttpResponseBadRequest("Character must be offline to delete.")
        # Soft-delete (safer): mark deleted + timestamp into `deletion` (UNIX)
        now = int(time.time())
        db.run("execute",
               "UPDATE players SET deleted=1, deletion=%s WHERE id=%s",
               [now, pid])
        return redirect("account_manage")

    # If someone GETs this URL, just show a tiny confirm template
    return render(request, "pages/character_delete_confirm.html", {"char": row, "back_url": reverse("account_manage")})

def signup(request):
    if request.user.is_authenticated:
        return redirect("account_manage")  # or wherever you want

    if request.method == "POST":
        form = SignUpForm(request.POST)
        if form.is_valid():
            # No password is collected: login always authenticates live against
            # the OT account's real password (see auth_backends.OTAccountBackend).
            user = User.objects.create_user(
                username=form.cleaned_data["username"],
                email=form.cleaned_data["email"],
                is_active=False,  # inactive until confirmed
            )
            uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
            token  = default_token_generator.make_token(user)
            confirm_url = request.build_absolute_uri(
                reverse("signup_confirm", args=[uidb64, token])
            )

            subject = "Confirm your Bestserverretro account"

            ctx = {
                "user": user,
                "confirm_url": confirm_url,
            }

            text_body = render_to_string("emails/signup_confirm.txt", ctx)
            html_body = render_to_string("emails/signup_confirm.html", ctx)

            msg = EmailMultiAlternatives(
                subject=subject,
                body=text_body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[user.email],
                reply_to=[getattr(settings, "SUPPORT_EMAIL", settings.DEFAULT_FROM_EMAIL)],
            )
            msg.attach_alternative(html_body, "text/html")
            try:
                msg.send(fail_silently=False)
            except Exception:
                # If email fails, delete user to avoid a dead account
                user.delete()
                messages.error(request, "We couldn’t send the email. Please try again.")
                return render(request, "pages/signup.html", {"form": form})

            return render(request, "pages/signup_check_email.html", {"email": user.email})
    else:
        form = SignUpForm()

    return render(request, "pages/signup.html", {"form": form})

def signup_confirm(request, uidb64, token):
    try:
        uid  = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except Exception:
        raise Http404("Invalid confirmation link")

    if user.is_active:
        messages.info(request, "Your account is already active. You can sign in.")
        return redirect("login")

    if default_token_generator.check_token(user, token):
        user.is_active = True
        user.save(update_fields=["is_active"])
        login(request, user)
        messages.success(request, "Welcome! Your email has been confirmed.")
        return redirect("account_manage")
    else:
        messages.error(request, "This confirmation link is invalid or expired.")
        return redirect("signup_link")
    

#MARK: Last Kills

DEATHS_CANDIDATES = (
    "player_deaths", "players_deaths", "deaths", "kills", "last_kills"
)

NEEDED_COLS = {
    "player_id", "time", "level", "killed_by", "is_player",
    "mostdamage_by", "mostdamage_is_player",
    "unjustified", "mostdamage_unjustified",
}

def _detect_deaths_table() -> str | None:
    for t in DEATHS_CANDIDATES:
        if db._table_exists(t):
            cols = set(db._columns(t))
            if NEEDED_COLS.issubset(cols):
                return t
    return None

def last_kills(request):
    """
    /last-kills/?q=&unjust=on&pvp=on&page=N
    - q: search victim name, killer, most damage by
    - unjust: only unjustified kills
    - pvp: only where is_player=1 (victim killed by player)
    """
    table = _detect_deaths_table()
    if not table:
        raise Http404("Deaths table with required columns not found.")

    q = (request.GET.get("q") or "").strip()
    unjust = request.GET.get("unjust") in {"1", "on", "true", "yes"}
    pvp_only = request.GET.get("pvp") in {"1", "on", "true", "yes"}

    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        page = 1

    where = ["1=1"]
    params = {}

    if q:
        where.append(
            "(LOWER(p.name) LIKE :q OR LOWER(d.killed_by) LIKE :q OR LOWER(d.mostdamage_by) LIKE :q)"
        )
        params["q"] = f"%{q.lower()}%"

    if unjust:
        where.append("(d.unjustified = 1 OR d.mostdamage_unjustified = 1)")

    if pvp_only:
        where.append("(d.is_player = 1)")

    base_sql = f"""
        SELECT
            d.player_id, d.time, d.level,
            d.killed_by, d.is_player,
            d.mostdamage_by, d.mostdamage_is_player,
            d.unjustified, d.mostdamage_unjustified,
            p.name AS victim_name
        FROM {table} d
        JOIN players p ON p.id = d.player_id
        WHERE {" AND ".join(where)}
    """

    rows, page_meta = db.run(
        "paginate",
        base_sql,
        params,
        order_by="d.time DESC",
        page=page,
        per_page=50,
    )

    # Build querystring for pager without page=
    qs = request.GET.copy()
    qs.pop("page", None)
    querystring = urlencode(qs, doseq=True)

    ctx = {
        "rows": rows,
        "page_meta": page_meta,
        "querystring": querystring,
        "selected": {
            "q": q,
            "unjust": unjust,
            "pvp": pvp_only,
        },
    }
    return render(request, "pages/last_kills.html", ctx)

#MARK: Team

def team(request):
    # Detect where the staff group lives
    staff_rows = []
    grp_col_players = "group_id" if db._table_exists("players") and "group_id" in set(db._columns("players")) else None
    has_accounts   = db._table_exists("accounts")
    online_set     = set()
    # Online set (optional)
    if db._table_exists("players_online"):
        try:
            online_set = {r["player_id"] for r in db.run("select", "SELECT player_id FROM players_online")}
        except Exception:
            online_set = set()

    if grp_col_players:
        staff_rows = db.run("select", f"""
            SELECT *
              FROM players P
             WHERE {grp_col_players} >= 2  -- 2=GM, 3+=ADM (common OTS defaults)
             ORDER BY {grp_col_players} DESC, level DESC, name ASC
        """)
    elif has_accounts:
        staff_rows = db.run("select", """
            SELECT p.id, p.name, p.level, p.vocation, p.sex, a.country,
                   COALESCE(a.group_id, a.type, 1) AS grp,
                   p.lastlogin, p.lastlogout
              FROM players p
              JOIN accounts a ON a.id = p.account_id
             WHERE COALESCE(a.group_id, a.type, 1) >= 2
             ORDER BY COALESCE(a.group_id, a.type, 1) DESC, p.level DESC, p.name ASC
        """)
    else:
        staff_rows = []

    def role_from_grp(g):
        try: g = int(g or 1)
        except: g = 1
        if g >= 3: return "ADM"
        if g == 2: return "GM"
        return "Player"
    for r in staff_rows:
        r["role"] = role_from_grp(r.get(f"{grp_col_players}"))
        r["online"] = r.get("id") in online_set

    admins = [r for r in staff_rows if r["role"] == "ADM"]
    gms    = [r for r in staff_rows if r["role"] == "GM"]
    print("Admins:", admins)
    print("GMs:", gms)
    print("staff:", staff_rows)
    return render(request, "pages/team.html", {
        "admins": admins,
        "gms": gms,
        "has_staff": bool(admins or gms),
    })

#MARK: Commands & Rules
def commands(request):
    return render(request, "pages/commands.html", {})

def rules(request):
    return render(request, "pages/rules.html", {"now": now()})

# --- Lucera, the ranked war world (world 2): season leaderboard -----------------------------------------------
# Read from the tables the Lucera game server writes. Tiers mirror RankedConfig.rating.tiers in its config.lua.
LUCERA_TIERS = [(0, "Recruit"), (900, "Squire"), (1000, "Guard"), (1100, "Veteran"), (1200, "Sergeant"),
                (1300, "Captain"), (1400, "Commander"), (1500, "Warlord"), (1600, "Champion")]
LUCERA_VOCATIONS = {5: "Master Sorcerer", 6: "Elder Druid", 7: "Royal Paladin", 8: "Elite Knight"}
LUCERA_MODES = {"ffa": "Free for all", "squads": "Squads", "war": "War", "br1": "Battle royale solo",
                "br2": "Battle royale duos", "br3": "Battle royale trios", "br4": "Battle royale quads",
                "br5": "Battle royale fives"}


def _lucera_tier(rp, position):
    if position and position <= 20 and rp >= 1600:
        return "Legend"
    index = 0
    for i, (start, _name) in enumerate(LUCERA_TIERS):
        if rp >= start:
            index = i
    start, name = LUCERA_TIERS[index]
    following = LUCERA_TIERS[index + 1][0] if index + 1 < len(LUCERA_TIERS) else start + 300
    step = min(3, (rp - start) * 3 // max(1, following - start) + 1)
    return "%s %s" % (name, ["I", "II", "III"][max(1, step) - 1])


def lucera_ranking(request):
    import datetime as _dt
    ctx = {"season": None, "rows": [], "matches": [], "page": 1, "pages": 1, "total": 0}
    try:
        season = db.run("select_one", "SELECT id, starts_at, ends_at FROM ranked_seasons ORDER BY id DESC LIMIT 1")
    except Exception:
        season = None  # Lucera has not created its tables yet
    if season:
        try:
            page = max(1, int(request.GET.get("page", 1) or 1))
        except ValueError:
            page = 1
        per = 25
        total = db.run("scalar", "SELECT COUNT(*) FROM ranked_profiles WHERE season = %s AND matches > 0", [season["id"]]) or 0
        pages = max(1, -(-int(total) // per))
        page = min(page, pages)
        rows = db.run("select", """
            SELECT p.name, r.rp, r.peak_rp, r.matches, r.wins, r.kills, r.deaths, r.assists, r.vocation
              FROM ranked_profiles r JOIN players p ON p.id = r.player_id
             WHERE r.season = %s AND r.matches > 0
             ORDER BY r.rp DESC, r.player_id ASC LIMIT %s OFFSET %s""", [season["id"], per, (page - 1) * per])
        for i, r in enumerate(rows):
            r["pos"] = (page - 1) * per + i + 1
            r["tier"] = _lucera_tier(int(r["rp"]), r["pos"])
            r["voc"] = LUCERA_VOCATIONS.get(int(r["vocation"]), "")
            r["winrate"] = round(100 * r["wins"] / r["matches"]) if r["matches"] else 0
        matches = db.run("select", """
            SELECT m.id, m.mode, m.arena, m.players, m.ended_at, m.ranked, p.name AS winner
              FROM ranked_matches m LEFT JOIN players p ON p.id = m.winner_id
             WHERE m.season = %s AND LEFT(m.mode, 4) <> 'bot_' ORDER BY m.id DESC LIMIT 10""", [season["id"]])
        for m in matches:
            m["mode_name"] = LUCERA_MODES.get(m["mode"], m["mode"])
            m["ended"] = _dt.datetime.fromtimestamp(int(m["ended_at"]))
        ctx.update(season=season, rows=rows, matches=matches, page=page, pages=pages, total=total,
                   has_prev=page > 1, has_next=page < pages,
                   ends=_dt.datetime.fromtimestamp(int(season["ends_at"])),
                   days_left=max(0, (int(season["ends_at"]) - int(time.time())) // 86400))
    try:
        rewards = db.run("select", """
            SELECT r.season, r.position, r.tier, r.rp, p.name FROM ranked_rewards r JOIN players p ON p.id = r.player_id
             WHERE r.position <= 10 ORDER BY r.season DESC, r.position ASC""")
    except Exception:
        rewards = []
    hall = {}
    for r in rewards:
        hall.setdefault(r["season"], []).append(r)
    ctx["hall"] = [{"season": s, "rows": hall[s]} for s in sorted(hall, reverse=True)]
    return render(request, "pages/lucera.html", ctx)


# --- Lucera match replays: /replays/<token>.cam (written by server/lucera/replays_cut.py; the client's MATCHES tab
# downloads them; the 32-character token is the only key) ---------------------------------------------------------
LUCERA_REPLAYS_DIR = "/var/www/html/replays"


def lucera_replay(request, token):
    import re as _re
    from django.http import FileResponse, Http404 as _Http404
    if not _re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise _Http404("No such replay.")
    path = os.path.join(LUCERA_REPLAYS_DIR, token + ".cam")
    if not os.path.isfile(path):
        raise _Http404("No such replay.")
    return FileResponse(open(path, "rb"), content_type="application/octet-stream", as_attachment=True,
                        filename="lucera_replay.cam")
