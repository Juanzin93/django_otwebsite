# pages/views_streamers.py
"""Account page for streamers: link a Twitch (OAuth) or YouTube (code) channel, see the rewards
(pages/streamers.py)."""
import datetime
import secrets
import time
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from .db import DB
from .streamers import PLATFORMS, channel_url, new_verify_code, parse_youtube, rules

TWITCH_AUTH = "https://id.twitch.tv/oauth2/authorize"
TWITCH_TOKEN = "https://id.twitch.tv/oauth2/token"


def _account(request):
    name = str(request.user.username)
    return int(name) if name.isdigit() else 0


@login_required
def streamer_page(request):
    db = DB()
    acc_id = _account(request)
    if not acc_id:
        messages.error(request, "Your website login is not linked to a game account.")
        return redirect("account_manage")

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add_youtube" and settings.STREAMER_YOUTUBE_ENABLED:
            if db.run("scalar", "SELECT 1 FROM streamer_channels WHERE account_id=%s AND platform='youtube'", [acc_id]):
                messages.error(request, "Your account already has a YouTube channel. Remove it first.")
                return redirect("streamer")
            handle, err = parse_youtube(request.POST.get("channel", ""))
            if err:
                messages.error(request, err)
                return redirect("streamer")
            taken = db.run("scalar", "SELECT account_id FROM streamer_channels WHERE platform='youtube' AND handle=%s",
                           [handle])
            if taken:
                messages.error(request, "That channel is already linked to another account.")
                return redirect("streamer")
            db.run("execute", "INSERT INTO streamer_channels (account_id, platform, handle, created_at, verified, verify_code) "
                              "VALUES (%s, 'youtube', %s, %s, 0, %s)", [acc_id, handle, int(time.time()), new_verify_code()])
            messages.success(request, "YouTube channel added. Put the code shown below in your channel description to prove it is yours.")
        elif action == "remove":
            db.run("execute", "DELETE FROM streamer_channels WHERE id=%s AND account_id=%s",
                   [request.POST.get("channel_id"), acc_id])
            messages.success(request, "Channel removed.")
        return redirect("streamer")

    channels = db.run("select", "SELECT id, platform, handle, created_at, verified, verify_code FROM streamer_channels "
                                "WHERE account_id=%s ORDER BY platform", [acc_id])
    for c in channels:
        c["platform_name"] = PLATFORMS.get(c["platform"], c["platform"])
        c["url"] = channel_url(c["platform"], c["handle"])
    streams = db.run("select", """
        SELECT platform, title, url, peak, views, first_seen, rewarded_at, days
          FROM streamer_streams
         WHERE account_id = %s
         ORDER BY first_seen DESC LIMIT 20
    """, [acc_id])
    for s in streams:
        s["first_seen"] = datetime.datetime.fromtimestamp(int(s["first_seen"] or 0), datetime.timezone.utc)
    platforms_linked = {c["platform"] for c in channels}
    return render(request, "pages/streamer.html", {
        "channels": channels,
        "streams": streams,
        "rules": rules(),
        "can_add_twitch": "twitch" not in platforms_linked,
        "can_add_youtube": settings.STREAMER_YOUTUBE_ENABLED and "youtube" not in platforms_linked,
    })


@login_required
def twitch_connect(request):
    """Send the player to Twitch to log in; Twitch sends them back to twitch_callback."""
    if not (settings.TWITCH_CLIENT_ID and settings.TWITCH_CLIENT_SECRET):
        messages.error(request, "Twitch linking is not switched on yet.")
        return redirect("streamer")
    state = secrets.token_urlsafe(24)
    request.session["twitch_oauth_state"] = state
    return redirect(TWITCH_AUTH + "?" + urlencode({
        "client_id": settings.TWITCH_CLIENT_ID, "redirect_uri": settings.TWITCH_REDIRECT_URI,
        "response_type": "code", "scope": "", "state": state, "force_verify": "true"}))


@login_required
def twitch_callback(request):
    acc_id = _account(request)
    expected = request.session.pop("twitch_oauth_state", None)
    if not acc_id or not expected or request.GET.get("state") != expected:
        messages.error(request, "Twitch linking failed (the request expired). Please try again.")
        return redirect("streamer")
    if request.GET.get("error") or not request.GET.get("code"):
        messages.error(request, "Twitch linking was cancelled.")
        return redirect("streamer")
    try:
        r = requests.post(TWITCH_TOKEN, timeout=15, data={
            "client_id": settings.TWITCH_CLIENT_ID, "client_secret": settings.TWITCH_CLIENT_SECRET,
            "code": request.GET["code"], "grant_type": "authorization_code",
            "redirect_uri": settings.TWITCH_REDIRECT_URI})
        r.raise_for_status()
        token = r.json()["access_token"]
        r = requests.get("https://api.twitch.tv/helix/users", timeout=15, headers={
            "Client-Id": settings.TWITCH_CLIENT_ID, "Authorization": "Bearer " + token})
        r.raise_for_status()
        user = r.json()["data"][0]
        requests.post("https://id.twitch.tv/oauth2/revoke", timeout=15,
                      data={"client_id": settings.TWITCH_CLIENT_ID, "token": token})  # we only needed who they are
    except (requests.RequestException, KeyError, IndexError):
        messages.error(request, "Could not reach Twitch. Please try again in a moment.")
        return redirect("streamer")

    db = DB()
    login, twitch_id = user["login"].lower(), str(user["id"])
    owner = db.run("scalar", "SELECT account_id FROM streamer_channels WHERE platform='twitch' "
                             "AND (external_id=%s OR handle=%s)", [twitch_id, login])
    if owner and int(owner) != acc_id:
        messages.error(request, f"The Twitch channel {login} is already linked to another account.")
        return redirect("streamer")
    db.run("execute", "DELETE FROM streamer_channels WHERE account_id=%s AND platform='twitch'", [acc_id])
    db.run("execute", "INSERT INTO streamer_channels (account_id, platform, handle, external_id, created_at, verified) "
                      "VALUES (%s, 'twitch', %s, %s, %s, 1)", [acc_id, login, twitch_id, int(time.time())])
    messages.success(request, f"Twitch channel {login} linked. Your streams about the server count from now on.")
    return redirect("streamer")
