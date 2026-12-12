# pages/management/commands/streamer_rewards.py
"""Checks the linked streamer channels and pays premium (rules in pages/streamers.py).

Run every 10 minutes (cron).
  * Twitch: live streams of linked channels are polled; one about the server (keyword in the
    title) records its peak of viewers at the same time. It is paid once it has ended (not seen
    live for STREAM_END_SECONDS) and was live at least STREAMER_TWITCH_MIN_MINUTES, by the tier
    its peak reached -- so a stream that grows from 10 to 100 viewers gets the bigger reward.
  * YouTube (each channel at most once an hour): first the ownership code in the channel
    description; then videos/lives published after linking, about the server, paid by the tier
    their views reach within STREAMER_YOUTUBE_WINDOW_DAYS.
Per account in any 30 days: at most STREAMER_MAX_REWARDS_30D paid streams and
STREAMER_MAX_DAYS_30D premium days (the last reward is cut to what is left; a stream past the
limit is closed with 0 days).

Needs TWITCH_CLIENT_ID + TWITCH_CLIENT_SECRET and/or YOUTUBE_API_KEY in .env; a platform without
keys is skipped.
"""
import datetime
import time

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from pages.db import DB
from pages.streamers import days_for, mentions_server, youtube_tiers

TIMEOUT = 15
YT = "https://www.googleapis.com/youtube/v3"
STREAM_END_SECONDS = 20 * 60  # not seen live for this long = the stream is over


class Command(BaseCommand):
    help = "Pay premium to streamers whose streams/videos about the server reached a goal."

    def handle(self, *args, **kwargs):
        self.db = DB()
        self.now = int(time.time())
        if settings.TWITCH_CLIENT_ID and settings.TWITCH_CLIENT_SECRET:
            try:
                self.twitch()
            except requests.RequestException as e:
                self.stdout.write(f"twitch: {e}")
        if settings.STREAMER_YOUTUBE_ENABLED and settings.YOUTUBE_API_KEY:
            try:
                self.youtube()
            except requests.RequestException as e:
                self.stdout.write(f"youtube: {e}")
        self.pay()

    # ---- Twitch ---------------------------------------------------------------------------------
    def twitch(self):
        channels = self.db.run("select", "SELECT id, account_id, handle, external_id FROM streamer_channels "
                                         "WHERE platform='twitch' AND verified=1 AND external_id<>''")
        if not channels:
            return
        r = requests.post("https://id.twitch.tv/oauth2/token", timeout=TIMEOUT, params={
            "client_id": settings.TWITCH_CLIENT_ID, "client_secret": settings.TWITCH_CLIENT_SECRET,
            "grant_type": "client_credentials"})
        r.raise_for_status()
        headers = {"Client-Id": settings.TWITCH_CLIENT_ID, "Authorization": "Bearer " + r.json()["access_token"]}
        by_user = {c["external_id"]: c for c in channels}
        for i in range(0, len(by_user), 100):
            ids = list(by_user)[i:i + 100]
            r = requests.get("https://api.twitch.tv/helix/streams", headers=headers, timeout=TIMEOUT,
                             params=[("user_id", u) for u in ids] + [("type", "live"), ("first", "100")])
            r.raise_for_status()
            for s in r.json().get("data", []):
                c = by_user.get(s["user_id"])
                if not c or not mentions_server(s.get("title")):
                    continue
                self.db.run("execute", """
                    INSERT INTO streamer_streams (platform, external_id, channel_id, account_id, title, url,
                                                 first_seen, last_seen, peak, views)
                    VALUES ('twitch', %s, %s, %s, %s, %s, %s, %s, %s, 0)
                    ON DUPLICATE KEY UPDATE last_seen=VALUES(last_seen), title=VALUES(title),
                                            peak=GREATEST(peak, VALUES(peak))
                """, [s["id"], c["id"], c["account_id"], s.get("title", "")[:255],
                      f"https://www.twitch.tv/{c['handle']}", self.now, self.now, int(s.get("viewer_count") or 0)])
        self.db.run("execute", "UPDATE streamer_channels SET last_checked=%s WHERE platform='twitch'", [self.now])

    # ---- YouTube --------------------------------------------------------------------------------
    def youtube(self):
        channels = self.db.run("select", "SELECT id, account_id, handle, external_id, created_at, verified, verify_code "
                                         "FROM streamer_channels WHERE platform='youtube' AND last_checked < %s",
                               [self.now - 3600])
        key = settings.YOUTUBE_API_KEY
        window = settings.STREAMER_YOUTUBE_WINDOW_DAYS * 86400
        for c in channels:
            self.db.run("execute", "UPDATE streamer_channels SET last_checked=%s WHERE id=%s", [self.now, c["id"]])
            if not c["verified"] or not c["external_id"]:
                params = {"part": "snippet,contentDetails", "key": key}
                params["id" if c["handle"].startswith("UC") else "forHandle"] = c["handle"]
                r = requests.get(f"{YT}/channels", params=params, timeout=TIMEOUT)
                r.raise_for_status()
                items = r.json().get("items", [])
                if not items:
                    continue
                ch = items[0]
                playlist = ch["contentDetails"]["relatedPlaylists"]["uploads"]
                if not c["verified"]:
                    if (c["verify_code"] or "").lower() not in ch.get("snippet", {}).get("description", "").lower():
                        continue
                    # the code proves the channel; streams count from the moment it is proven
                    self.db.run("execute", "UPDATE streamer_channels SET verified=1, external_id=%s, created_at=%s "
                                           "WHERE id=%s", [playlist, self.now, c["id"]])
                    self.stdout.write(f"youtube channel {c['handle']} verified for account {c['account_id']}")
                    continue
                self.db.run("execute", "UPDATE streamer_channels SET external_id=%s WHERE id=%s", [playlist, c["id"]])
                c["external_id"] = playlist
            r = requests.get(f"{YT}/playlistItems", timeout=TIMEOUT, params={
                "part": "contentDetails", "playlistId": c["external_id"], "maxResults": 15, "key": key})
            r.raise_for_status()
            video_ids = []
            for it in r.json().get("items", []):
                published = _ts(it["contentDetails"].get("videoPublishedAt"))
                if published and published >= int(c["created_at"]) and published >= self.now - window:
                    video_ids.append(it["contentDetails"]["videoId"])
            if not video_ids:
                continue
            r = requests.get(f"{YT}/videos", timeout=TIMEOUT, params={
                "part": "snippet,statistics", "id": ",".join(video_ids), "key": key})
            r.raise_for_status()
            for v in r.json().get("items", []):
                sn = v.get("snippet", {})
                if not mentions_server(sn.get("title"), sn.get("description")):
                    continue
                views = int(v.get("statistics", {}).get("viewCount") or 0)
                published = _ts(sn.get("publishedAt")) or self.now
                self.db.run("execute", """
                    INSERT INTO streamer_streams (platform, external_id, channel_id, account_id, title, url,
                                                 first_seen, last_seen, peak, views)
                    VALUES ('youtube', %s, %s, %s, %s, %s, %s, %s, 0, %s)
                    ON DUPLICATE KEY UPDATE last_seen=VALUES(last_seen), title=VALUES(title),
                                            views=GREATEST(views, VALUES(views))
                """, [v["id"], c["id"], c["account_id"], sn.get("title", "")[:255],
                      f"https://www.youtube.com/watch?v={v['id']}", published, self.now, views])

    # ---- paying ---------------------------------------------------------------------------------
    def pay(self):
        s = settings
        yt_first = min((goal for goal, _ in youtube_tiers()), default=10 ** 9)
        due = self.db.run("select", """
            SELECT platform, external_id, account_id, title, peak, views
              FROM streamer_streams
             WHERE rewarded_at = 0 AND (
                   (platform = 'twitch' AND last_seen < %s AND last_seen - first_seen >= %s)
                OR (platform = 'youtube' AND views >= %s AND first_seen >= %s))
             ORDER BY first_seen
        """, [self.now - STREAM_END_SECONDS, s.STREAMER_TWITCH_MIN_MINUTES * 60,
              yt_first, self.now - s.STREAMER_YOUTUBE_WINDOW_DAYS * 86400])
        for d in due:
            acc = int(d["account_id"])
            amount = int(d["peak"] if d["platform"] == "twitch" else d["views"])
            days = days_for(d["platform"], amount)
            if days:
                window = self.db.run("select_one", "SELECT COUNT(*) AS n, COALESCE(SUM(days), 0) AS total "
                                                   "FROM streamer_streams WHERE account_id=%s AND rewarded_at > %s "
                                                   "AND days > 0", [acc, self.now - 30 * 86400])
                if int(window["n"]) >= s.STREAMER_MAX_REWARDS_30D:
                    days = 0
                else:
                    days = max(0, min(days, s.STREAMER_MAX_DAYS_30D - int(window["total"])))
            elif d["platform"] == "youtube":
                continue  # still collecting views
            # mark first, so two runs at the same time cannot pay twice; a stream below the goal or
            # past the monthly limit is closed with 0 days
            if not self.db.run("execute", "UPDATE streamer_streams SET rewarded_at=%s, days=%s "
                                          "WHERE platform=%s AND external_id=%s AND rewarded_at=0",
                               [self.now, days, d["platform"], d["external_id"]]):
                continue
            if days:
                self.db.run("execute", "UPDATE accounts SET premdays = premdays + %s WHERE id=%s", [days, acc])
            unit = "viewers" if d["platform"] == "twitch" else "views"
            self.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M')} account {acc}: +{days} premium days for "
                              f"{d['platform']} {d['external_id']} ({amount} {unit}): {d['title'][:80]}")


def _ts(iso):
    if not iso:
        return 0
    try:
        return int(datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0
