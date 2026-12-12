"""The game worlds (they share one database): BestServerRetro (world 1) and Lucera (world 2, ranked war).

The site shows highscores, who is online and the sidebar rankings per world. Lucera's practice AI characters
(accounts 999920001-999920999, bestserverretro server/lucera/create_arena_fighters.py) are left out of all of them.
Installed by bestserverretro server/lucera/golive/website_worlds.py.
"""
from django.conf import settings
from django.core.cache import cache
from django.db import connections

NOT_AI_SQL = "p.account_id NOT BETWEEN 999920001 AND 999920999"


def worlds():
    """[{id, name, status_port}] from the worlds table, world 1 first."""
    rows = cache.get("ot_worlds")
    if rows:
        return rows
    rows = []
    try:
        with connections[getattr(settings, "OT_DB_ALIAS", "retrowar")].cursor() as cur:
            cur.execute("SELECT id, name, status_port FROM worlds ORDER BY id")
            rows = [{"id": int(i), "name": n, "status_port": int(p)} for i, n, p in cur.fetchall()]
    except Exception:
        rows = []
    if not rows:
        rows = [{"id": 1, "name": "BestServerRetro", "status_port": int(settings.OT_STATUS_PORT)}]
    for w in rows:
        if w["id"] == 1:  # the main world keeps the site's own setting
            w["status_port"] = int(settings.OT_STATUS_PORT)
    cache.set("ot_worlds", rows, 300)
    return rows


def world_from(request):
    """The ?world= id when it is a real world, else the first one (BestServerRetro)."""
    ids = [w["id"] for w in worlds()]
    try:
        wid = int(request.GET.get("world") or ids[0])
    except (TypeError, ValueError):
        wid = ids[0]
    return wid if wid in ids else ids[0]


def world(wid):
    return next((w for w in worlds() if w["id"] == wid), worlds()[0])


def status_port(wid):
    return world(wid)["status_port"]
