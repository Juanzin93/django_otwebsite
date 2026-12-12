"""Staff page: what the AI GM sees and says (discord_bot/cogs/gm.py writes the files).

  discord_bot/data/gm_stats.jsonl      one line a minute: is the game server up, memory, load,
                                       bots and real players online, stall listings and sales
  discord_bot/data/gm_incidents.jsonl  every alert, every thing it did, every Help question, every
                                       in-game "!report" and every Discord ticket opened or closed
  discord_bot/data/gm_summary.json     its latest daily summary
"""
import json
import time
from pathlib import Path

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render

DATA = Path(getattr(settings, "GM_DATA_DIR", "/srv/discord_bot/data"))
PERIODS = [("day", "Last 24 hours", 86400), ("week", "Last 7 days", 7 * 86400)]


def read_jsonl(path, since):
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("t", 0) >= since:
                    out.append(d)
    except OSError:
        pass
    return out


def chart(points, width=560, height=90):
    """An SVG polyline of (t, value) points, with the range it covers."""
    points = [(t, v) for t, v in points if v is not None]
    if len(points) < 2:
        return None
    t0, t1 = points[0][0], points[-1][0]
    lo, hi = min(v for _, v in points), max(v for _, v in points)
    span_t, span_v = max(1, t1 - t0), max(1, hi - lo)
    step = max(1, len(points) // 400)
    path = " ".join(f"{(t - t0) * width / span_t:.1f},{height - 4 - (v - lo) * (height - 8) / span_v:.1f}"
                    for t, v in points[::step])
    return {"path": path, "lo": lo, "hi": hi, "last": points[-1][1], "width": width, "height": height}


def when(t):
    return time.strftime("%d/%m %H:%M", time.localtime(t))


@staff_member_required
def gm_report(request):
    period = request.GET.get("period", "day")
    seconds = dict((k, s) for k, _, s in PERIODS).get(period, 86400)
    now = time.time()
    stats = read_jsonl(DATA / "gm_stats.jsonl", now - seconds)
    incidents = read_jsonl(DATA / "gm_incidents.jsonl", now - seconds)
    try:
        summary = json.loads((DATA / "gm_summary.json").read_text())
        summary["when"] = when(summary["t"])
        summary["lines"] = summary["text"].replace("**", "").split("\n")
    except (OSError, ValueError, KeyError):
        summary = None

    last = stats[-1] if stats else None
    down = sum(1 for s in stats if not s.get("up"))
    restarts = sum(1 for a, b in zip(stats, stats[1:]) if a.get("pid") and b.get("pid") and a["pid"] != b["pid"])
    seen = {}
    for s in stats:
        for name, level in s.get("players", []):
            seen[name] = level
    alerts = [dict(i, when=when(i["t"])) for i in incidents if i.get("kind") not in ("help", "report", "ticket")][::-1][:60]
    reports = [dict(i, when=when(i["t"])) for i in incidents if i.get("kind") == "report"][::-1][:40]
    tickets = [dict(i, when=when(i["t"])) for i in incidents if i.get("kind") == "ticket"][::-1][:40]
    helps = [dict(i, when=when(i["t"])) for i in incidents if i.get("kind") == "help"][::-1][:40]

    return render(request, "admin/gm.html", {
        "title": "AI GM",
        "periods": PERIODS, "period": period,
        "last": last, "last_when": when(last["t"]) if last else None, "fresh": bool(last and now - last["t"] < 180),
        "minutes": len(stats), "down": down, "restarts": restarts,
        "uptime_pct": round(100 - down * 100 / len(stats), 2) if stats else None,
        "players_seen": sorted(seen.items()),
        "charts": [
            ("Real players online", chart([(s["t"], len(s.get("players", []))) for s in stats]), ""),
            ("Bots online", chart([(s["t"], s.get("bots")) for s in stats]), ""),
            ("Memory available", chart([(s["t"], s.get("mem_mb")) for s in stats]), " MB"),
            ("Game server memory", chart([(s["t"], s.get("tfs_mb")) for s in stats if s.get("up")]), " MB"),
            ("Load", chart([(s["t"], s.get("load")) for s in stats]), ""),
            ("Stall listings", chart([(s["t"], s.get("listings")) for s in stats]), ""),
        ],
        "alerts": alerts, "helps": helps, "summary": summary, "reports": reports, "tickets": tickets,
    })
