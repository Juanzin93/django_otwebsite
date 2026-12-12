"""Account creation on the website, invite links and where new players come from.

New players make their game account here (the client's Register button opens this page):
an account number is picked for them, the first character is made with it, and they are
signed in to the website straight away.

Every new account gets a row in `account_signups` (game database) saying where it came from:
  * source -- ?src=facebook / instagram / whatsapp / discord / client ... on any link to the
    site, or else the site that sent them (otservlist.org, ...), or "direct";
  * ref    -- the character whose invite link they used (/invite/<name>/).
The invite reward is paid later, by `manage.py referral_rewards`, once the new player's
character reaches REFERRAL_LEVEL (see settings.py).
"""
import hashlib
import ipaddress
import re
import secrets
import time
from urllib.parse import urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from .db import DB, OT_DB_ALIAS
from .views import create_character

db = DB(alias=OT_DB_ALIAS, retries=2)

SRC_COOKIE = "bsr_src"
REF_COOKIE = "bsr_ref"
COOKIE_DAYS = 30
BOT_ACCOUNT_FIRST = 999900001          # the server's own autonomous players live from here up
SIGNUPS_PER_IP_HOUR = 3
SIGNUPS_PER_IP_DAY = 8
SRC_RE = re.compile(r"[^a-z0-9_.-]")

# Port 443 only lets Cloudflare in, but port 80 is open to everyone (the client updater),
# so the visitor's address in CF-Connecting-IP is only believed when Cloudflare sent it.
CLOUDFLARE_NETS = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
)]


def client_ip(request):
    remote = request.META.get("REMOTE_ADDR", "")
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    cf = request.META.get("HTTP_CF_CONNECTING_IP", "").strip()
    if cf and any(addr in net for net in CLOUDFLARE_NETS):
        return cf
    return remote


def clean_source(value):
    return SRC_RE.sub("", (value or "").lower())[:40]


def source_of(request):
    """Where this visitor came from: the remembered ?src=, else the site that linked here."""
    src = clean_source(request.COOKIES.get(SRC_COOKIE))
    if src:
        return src
    host = (urlparse(request.META.get("HTTP_REFERER", "")).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host and host not in getattr(settings, "OWN_HOSTS", ()):
        return clean_source(host)
    return "direct"


def _inviter(name):
    """(account id, character name) of a real player's character, or (None, '')."""
    if not name:
        return None, ""
    row = db.run("select_one",
                 "SELECT name, account_id FROM players WHERE name=%s AND deleted=0 AND account_id < %s",
                 [name.strip()[:32], BOT_ACCOUNT_FIRST])
    return (int(row["account_id"]), row["name"]) if row else (None, "")


@require_GET
def invite(request, name):
    """A player's invite link: remembers who invited this visitor, then shows account creation."""
    acc, real_name = _inviter(name)
    resp = redirect(reverse("signup") + "?src=invite")
    if acc:
        resp.set_cookie(REF_COOKIE, real_name, max_age=COOKIE_DAYS * 86400, samesite="Lax", secure=request.is_secure())
    return resp


@require_GET
def go(request, which):
    """/go/discord/ etc.: our page on that network (SOCIAL_LINKS in settings), counted by source."""
    url = settings.SOCIAL_LINKS.get(which) or ""
    if not url.startswith("https://"):
        return redirect("home")
    return redirect(url)


def _new_account_number():
    for _ in range(50):
        n = 100000 + secrets.randbelow(9900000)  # 6-7 digits: easy to type on a 7.72 login screen
        if not db.run("scalar", "SELECT 1 FROM accounts WHERE id=%s", [n]):
            return n
    raise RuntimeError("no free account number")


def _too_many_from(ip):
    now = int(time.time())
    hour = db.run("scalar", "SELECT COUNT(*) FROM account_signups WHERE ip=%s AND created>%s", [ip, now - 3600]) or 0
    day = db.run("scalar", "SELECT COUNT(*) FROM account_signups WHERE ip=%s AND created>%s", [ip, now - 86400]) or 0
    return hour >= SIGNUPS_PER_IP_HOUR or day >= SIGNUPS_PER_IP_DAY


def register(request):
    if request.user.is_authenticated:
        return redirect("account_manage")

    ref_acc, ref_name = _inviter(request.COOKIES.get(REF_COOKIE))
    form = {"email": "", "name": "", "sex": "1"}
    errors = []

    if request.method == "POST":
        form = {
            "email": (request.POST.get("email") or "").strip().lower(),
            "name": " ".join((request.POST.get("name") or "").split()),
            "sex": "0" if request.POST.get("sex") == "0" else "1",
        }
        password = request.POST.get("password") or ""
        ip = client_ip(request)

        if request.POST.get("website"):  # the hidden field only robots fill in
            errors.append("Something went wrong. Please try again.")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", form["email"]):
            errors.append("Enter a valid email address.")
        elif (db.run("scalar", "SELECT 1 FROM accounts WHERE LOWER(email)=%s", [form["email"]])
              or User.objects.filter(email__iexact=form["email"]).exists()):
            errors.append("There is already an account with this email. Use “Forgot password” to get back in.")
        if len(password) < 6 or len(password) > 64:
            errors.append("The password must be 6 to 64 characters long.")
        elif password != (request.POST.get("password2") or ""):
            errors.append("The two passwords are not the same.")
        if not form["name"]:
            errors.append("Choose a name for your first character.")
        if not request.POST.get("terms"):
            errors.append("Please accept the rules.")
        if not errors and _too_many_from(ip):
            errors.append("Too many accounts were made from your connection today. Please try again later.")

        if not errors:
            acc_id = _new_account_number()
            db.insert("accounts", {
                "id": acc_id,
                "password": hashlib.sha1(password.encode("utf-8")).hexdigest(),
                "email": form["email"],
                "created": int(time.time()),
            })
            error = create_character(acc_id, form["name"], form["sex"])
            if error:
                # the account is not kept without its first character: nothing half-made is left behind
                db.run("execute", "DELETE FROM accounts WHERE id=%s", [acc_id])
                errors.append(error)
            else:
                db.insert("account_signups", {
                    "account_id": acc_id, "created": int(time.time()), "ip": ip[:45],
                    "source": source_of(request),
                    "ref_account_id": ref_acc, "ref_name": ref_name,
                    "ref_status": "pending" if ref_acc else "",
                })
                user = User.objects.create_user(username=str(acc_id), email=form["email"])
                user.set_unusable_password()  # website sign-in checks the game password (OTAccountBackend)
                user.save()
                login(request, user, backend="pages.auth_backends.OTAccountBackend")
                request.session["new_account"] = {"number": acc_id, "name": form["name"]}
                resp = redirect("signup_done")
                resp.delete_cookie(REF_COOKIE)
                return resp

    return render(request, "pages/register.html", {
        "form": form, "errors": errors, "inviter": ref_name,
        "reward_level": settings.REFERRAL_LEVEL, "friend_coins": settings.REFERRAL_FRIEND_COINS,
    })


def invite_box(request, acc_id, characters):
    """The account page's "Invite friends" box: the link and how the invites are doing."""
    alive = [c for c in characters if not c.get("deleted")]
    if not alive:
        return None
    best = max(alive, key=lambda c: (c.get("level") or 0, c["name"]))
    rows = db.run("select", "SELECT ref_status, COUNT(*) n FROM account_signups WHERE ref_account_id=%s "
                            "GROUP BY ref_status", [acc_id])
    counts = {r["ref_status"]: int(r["n"]) for r in rows}
    return {
        "url": request.build_absolute_uri(reverse("invite", args=[best["name"]])),
        "name": best["name"],
        "invited": sum(counts.values()),
        "rewarded": counts.get("rewarded", 0),
        "level": settings.REFERRAL_LEVEL, "coins": settings.REFERRAL_COINS,
        "friend_coins": settings.REFERRAL_FRIEND_COINS,
    }


def signup_done(request):
    info = request.session.get("new_account")
    if not info:
        return redirect("account_manage" if request.user.is_authenticated else "signup")
    return render(request, "pages/register_done.html", {"account": info})


class SourceCookieMiddleware:
    """Remembers ?src= (or utm_source=) from the first link a visitor followed, for 30 days,
    so a sign-up days later still counts for the post that brought them."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        src = clean_source(request.GET.get("src") or request.GET.get("utm_source"))
        if src and not request.COOKIES.get(SRC_COOKIE):
            response.set_cookie(SRC_COOKIE, src, max_age=COOKIE_DAYS * 86400, samesite="Lax",
                                secure=request.is_secure())
        return response
