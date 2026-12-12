from django.conf import settings
from pathlib import Path

def feature_flags(request):
    return {
        "SHOP_ENABLED": settings.SHOP_ENABLED,
        "QUICKLOGIN_SHOWBOX_ENABLED": settings.QUICKLOGIN_SHOWBOX_ENABLED,
        "GALLERY_SHOWBOX_ENABLED": settings.GALLERY_SHOWBOX_ENABLED,
        "SERVERINFO_SHOWBOX_ENABLED": settings.SERVERINFO_SHOWBOX_ENABLED,
        "CHARMARKET_SHOWBOX_ENABLED": settings.CHARMARKET_SHOWBOX_ENABLED,
        "POWERGAMERS_SHOWBOX_ENABLED": settings.POWERGAMERS_SHOWBOX_ENABLED,
        "ONLINERANKING_SHOWBOX_ENABLED": settings.ONLINERANKING_SHOWBOX_ENABLED,
        "DISCORDWIDGET_ENABLED": settings.DISCORDWIDGET_ENABLED,
        "DISCORD_INVITE_URL": settings.DISCORD_INVITE_URL,
        "DISCORD_SERVER_ID": settings.DISCORD_SERVER_ID,
        # which of our pages elsewhere exist (the links themselves go through /go/<name>/)
        "SOCIAL": [n for n in ("whatsapp", "facebook", "instagram") if getattr(settings, "SOCIAL_LINKS", {}).get(n)],
        
    }

def public_gallery(request):
    folder = Path(settings.BASE_DIR) / "static" / "assets" / "img" / "gallery"
    exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    try:
        gallery = sorted(
            f"assets/img/gallery/{p.name}"
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in exts
        )
    except FileNotFoundError:
        gallery = []
    return {"gallery": gallery}

def sidebar_rankings(request):
    """Top 4 by experience gained today and by total online time, for each world (staff and Lucera's AI characters
    excluded); OT_WORLDS for the sidebar's per-world server box (website_worlds.py)."""
    from django.core.cache import cache
    from pages import ot_worlds
    worlds = ot_worlds.worlds()
    data = cache.get("sidebar_rankings_worlds")
    if data is not None:
        return dict(data, OT_WORLDS=worlds)
    from django.db import connections
    OT_DB_ALIAS = getattr(settings, "OT_DB_ALIAS", "retrowar")
    base = """
        SELECT p.name, {col} AS val
          FROM players p
     LEFT JOIN accounts a ON a.id = p.account_id
         WHERE COALESCE(a.type, 1) < 4 AND p.deleted = 0 AND p.world_id = %s AND {ai} AND {col} > 0
      ORDER BY {col} DESC, p.name ASC
         LIMIT 4
    """
    data = {"power_gamers": [], "most_online": []}
    try:
        with connections[OT_DB_ALIAS].cursor() as cur:
            for w in worlds:
                cur.execute(base.format(col="p.dailyExp", ai=ot_worlds.NOT_AI_SQL), [w["id"]])
                data["power_gamers"].append({"world": w["name"], "rows": [
                    {"name": n, "value": f"{int(v):,}"} for n, v in cur.fetchall()]})
                cur.execute(base.format(col="p.onlinetime", ai=ot_worlds.NOT_AI_SQL), [w["id"]])
                data["most_online"].append({"world": w["name"], "rows": [
                    {"name": n, "value": f"{int(v) // 3600}h {int(v) % 3600 // 60:02d}m"} for n, v in cur.fetchall()]})
    except Exception:
        import logging
        logging.getLogger(__name__).exception("sidebar rankings failed")
        return {"power_gamers": [], "most_online": [], "OT_WORLDS": worlds}
    cache.set("sidebar_rankings_worlds", data, 60)
    return dict(data, OT_WORLDS=worlds)
