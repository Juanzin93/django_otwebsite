# pages/streamers.py
"""Free premium for streamers (pages/views_streamers.py, manage.py streamer_rewards).

A player links their channel on the account page. Twitch is linked with Twitch's own login
(OAuth), so the channel is proven theirs. YouTube is linked by name and proven by putting a short
code in the channel description.

Every stream or video about the server (STREAMER_KEYWORDS in its title, or a YouTube
description) pays premium by how big it got:
  * Twitch: the stream's peak of viewers at the same time, after the stream ends and if it was
    live at least STREAMER_TWITCH_MIN_MINUTES (STREAMER_TWITCH_TIERS, default 10 -> 7 days,
    100 -> 30 days).
  * YouTube: views within STREAMER_YOUTUBE_WINDOW_DAYS (STREAMER_YOUTUBE_TIERS, default 100 -> 7 days).
Per account, in any 30 days: at most STREAMER_MAX_REWARDS_30D paid streams and at most
STREAMER_MAX_DAYS_30D premium days. Each stream/video pays once; a channel belongs to one account.

Accounts with a linked Twitch channel also have no limit on paid invites (manage.py referral_rewards).
"""
import re
import secrets
from urllib.parse import urlparse

from django.conf import settings

PLATFORMS = {"twitch": "Twitch", "youtube": "YouTube"}

_YT_HANDLE = re.compile(r"^@[a-zA-Z0-9._-]{3,30}$")
_YT_CHANNEL_ID = re.compile(r"^UC[a-zA-Z0-9_-]{22}$")


def _tiers(raw):
    """'10:7,100:30' -> [(100, 30), (10, 7)] (biggest goal first)."""
    out = []
    for part in raw:
        if ":" in str(part):
            goal, days = str(part).split(":", 1)
            if goal.strip().isdigit() and days.strip().isdigit():
                out.append((int(goal), int(days)))
    return sorted(out, reverse=True)


def twitch_tiers():
    return _tiers(settings.STREAMER_TWITCH_TIERS)


def youtube_tiers():
    return _tiers(settings.STREAMER_YOUTUBE_TIERS)


def days_for(platform, amount):
    """Premium days a stream (peak viewers) or video (views) earns; 0 below the first goal."""
    for goal, days in (twitch_tiers() if platform == "twitch" else youtube_tiers()):
        if amount >= goal:
            return days
    return 0


def rules():
    return {
        "twitch_tiers": sorted(twitch_tiers()),
        "youtube_tiers": sorted(youtube_tiers()),
        "twitch_minutes": settings.STREAMER_TWITCH_MIN_MINUTES,
        "youtube_days": settings.STREAMER_YOUTUBE_WINDOW_DAYS,
        "max_rewards": settings.STREAMER_MAX_REWARDS_30D,
        "max_days": settings.STREAMER_MAX_DAYS_30D,
        "keyword": settings.STREAMER_KEYWORDS[0] if settings.STREAMER_KEYWORDS else "",
        "invite_cap": settings.REFERRAL_MAX_PER_MONTH,
        "twitch_on": bool(settings.TWITCH_CLIENT_ID and settings.TWITCH_CLIENT_SECRET),
        "youtube_enabled": settings.STREAMER_YOUTUBE_ENABLED,
        "youtube_on": settings.STREAMER_YOUTUBE_ENABLED and bool(settings.YOUTUBE_API_KEY),
    }


def _squash(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def mentions_server(*texts):
    """True when any text names the server (spaces, case and punctuation ignored)."""
    blob = _squash(" ".join(t or "" for t in texts))
    return any(_squash(k) and _squash(k) in blob for k in settings.STREAMER_KEYWORDS)


def new_verify_code():
    return "bsr-" + secrets.token_hex(3)


def parse_youtube(raw):
    """A YouTube link, @handle or channel id -> (handle, error)."""
    raw = (raw or "").strip()
    if not raw:
        return None, "Enter your YouTube channel link."
    if "://" not in raw and "youtube.com" in raw:
        raw = "https://" + raw
    if "://" in raw:
        u = urlparse(raw)
        parts = [p for p in u.path.split("/") if p]
        if not (u.hostname or "").lower().endswith("youtube.com") or not parts:
            return None, "That is not a YouTube channel link (youtube.com/@yourname)."
        raw = parts[1] if parts[0] == "channel" and len(parts) > 1 else parts[0]
    if _YT_CHANNEL_ID.match(raw):
        return raw, None
    if not raw.startswith("@"):
        raw = "@" + raw
    if not _YT_HANDLE.match(raw):
        return None, "That does not look like a YouTube handle (@yourname)."
    return raw.lower(), None


def channel_url(platform, handle):
    if platform == "twitch":
        return f"https://www.twitch.tv/{handle}"
    if handle.startswith("UC"):
        return f"https://www.youtube.com/channel/{handle}"
    return f"https://www.youtube.com/{handle}"


def has_twitch(db, account_id):
    """Linked (proven) Twitch channel on this account: no limit on paid invites."""
    return bool(db.run("scalar", "SELECT 1 FROM streamer_channels WHERE account_id=%s AND platform='twitch' "
                                 "AND verified=1 LIMIT 1", [account_id]))
