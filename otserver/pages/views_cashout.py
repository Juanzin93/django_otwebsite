# pages/views_cashout.py
"""Cash out coins as crypto (USDT on Tron / USDC on Polygon), paid by staff by hand.

A player asks for a payout on /account/cashout/: the coins leave the account at once (held in the
request) and staff see it on /admin/cashouts/. Staff send the crypto from their own wallet, then
mark it paid with the transaction id, or reject it (the coins go back). No wallet keys live on the
server.

Rules (all in .env): CASHOUT_USD_PER_COIN (default 0.04; coins are bought at about 0.05),
CASHOUT_MIN_USD, CASHOUT_MAX_USD_30D per account, and coins bought in the last
CASHOUT_PURCHASE_HOLD_DAYS (card, PayPal, Pix) can't be cashed out yet -- so a stolen card or a
reversed payment can't be turned into crypto. Players must confirm they are 18 or older.
"""
import re
import time
from decimal import ROUND_DOWN, Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from .db import DB

NETWORKS = {
    "usdt_trc20": {"name": "USDT (Tron, TRC-20)", "address": re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")},
    "usdc_polygon": {"name": "USDC (Polygon)", "address": re.compile(r"^0x[0-9a-fA-F]{40}$")},
}


def _acc(request):
    name = str(request.user.username)
    return int(name) if name.isdigit() else 0


def usd_for(coins):
    return (Decimal(coins) * Decimal(str(settings.CASHOUT_USD_PER_COIN))).quantize(Decimal("0.01"), ROUND_DOWN)


def balances(db, acc):
    now = int(time.time())
    coins = int(db.run("scalar", "SELECT COALESCE(coins, 0) FROM accounts WHERE id=%s", [acc]) or 0)
    recent = int(db.run("scalar", "SELECT COALESCE(SUM(coins), 0) FROM coin_tx WHERE account_id=%s "
                                  "AND method IN ('stripe','paypal','pix') AND created_at > %s",
                        [acc, now - settings.CASHOUT_PURCHASE_HOLD_DAYS * 86400]) or 0)
    used_usd = Decimal(str(db.run("scalar", "SELECT COALESCE(SUM(usd), 0) FROM cashout_requests WHERE account_id=%s "
                                            "AND status IN ('pending','paid') AND created_at > %s",
                                  [acc, now - 30 * 86400]) or 0))
    left_usd = max(Decimal(0), Decimal(str(settings.CASHOUT_MAX_USD_30D)) - used_usd)
    return {
        "coins": coins,
        "on_hold": min(coins, recent),
        "withdrawable": max(0, coins - recent),
        "left_usd": left_usd,
    }


@login_required
def cashout_page(request):
    if not settings.CASHOUT_ENABLED:
        messages.error(request, "Cashing out is not available right now.")
        return redirect("account_manage")
    db = DB()
    acc = _acc(request)
    if not acc:
        return redirect("account_manage")
    b = balances(db, acc)

    if request.method == "POST":
        try:
            coins = int(request.POST.get("coins", "0"))
        except ValueError:
            coins = 0
        network = request.POST.get("network", "")
        address = (request.POST.get("address") or "").strip()
        usd = usd_for(coins)
        error = None
        if request.POST.get("adult") != "1":
            error = "You must confirm you are 18 or older."
        elif network not in NETWORKS:
            error = "Pick a network."
        elif not NETWORKS[network]["address"].match(address):
            error = f"That is not a valid {NETWORKS[network]['name']} address."
        elif coins <= 0 or coins > b["withdrawable"]:
            error = f"You can cash out up to {b['withdrawable']} coins right now."
        elif usd < Decimal(str(settings.CASHOUT_MIN_USD)):
            error = f"The minimum is ${settings.CASHOUT_MIN_USD}."
        elif usd > b["left_usd"]:
            error = f"You can cash out up to ${b['left_usd']} more in these 30 days."
        if error:
            messages.error(request, error)
            return redirect("cashout")
        with db.atomic():
            # take the coins only if they are still there (two tabs, a purchase in game...)
            if not db.run("execute", "UPDATE accounts SET coins = coins - %s WHERE id=%s AND coins >= %s",
                          [coins, acc, coins]):
                messages.error(request, "You don't have those coins any more.")
                return redirect("cashout")
            db.run("execute", "INSERT INTO cashout_requests (account_id, coins, usd, network, address, status, created_at) "
                              "VALUES (%s, %s, %s, %s, %s, 'pending', %s)",
                   [acc, coins, usd, network, address, int(time.time())])
        messages.success(request, f"Requested: {coins} coins -> ${usd} in {NETWORKS[network]['name']}. "
                                  "Staff send it by hand, usually within 48 hours.")
        return redirect("cashout")

    history = db.run("select", "SELECT coins, usd, network, address, status, created_at, txid, note "
                               "FROM cashout_requests WHERE account_id=%s ORDER BY id DESC LIMIT 20", [acc])
    for h in history:
        h["network_name"] = NETWORKS.get(h["network"], {}).get("name", h["network"])
    return render(request, "pages/cashout.html", {
        "b": b, "history": history, "networks": NETWORKS,
        "rate": settings.CASHOUT_USD_PER_COIN, "min_usd": settings.CASHOUT_MIN_USD,
        "max_usd": settings.CASHOUT_MAX_USD_30D, "hold_days": settings.CASHOUT_PURCHASE_HOLD_DAYS,
    })


@staff_member_required
def cashout_admin(request):
    db = DB()
    if request.method == "POST":
        rid = request.POST.get("id")
        action = request.POST.get("action")
        row = db.run("select_one", "SELECT * FROM cashout_requests WHERE id=%s AND status='pending'", [rid])
        if not row:
            messages.error(request, "That request is not pending any more.")
        elif action == "paid":
            txid = (request.POST.get("txid") or "").strip()
            if not txid:
                messages.error(request, "Paste the transaction id first.")
            else:
                db.run("execute", "UPDATE cashout_requests SET status='paid', txid=%s, decided_at=%s, decided_by=%s "
                                  "WHERE id=%s AND status='pending'",
                       [txid[:128], int(time.time()), request.user.username, rid])
                messages.success(request, f"Request #{rid} marked paid.")
        elif action == "reject":
            with db.atomic():
                if db.run("execute", "UPDATE cashout_requests SET status='rejected', note=%s, decided_at=%s, decided_by=%s "
                                     "WHERE id=%s AND status='pending'",
                          [(request.POST.get("note") or "")[:255], int(time.time()), request.user.username, rid]):
                    db.run("execute", "UPDATE accounts SET coins = COALESCE(coins, 0) + %s WHERE id=%s",
                           [row["coins"], row["account_id"]])
            messages.success(request, f"Request #{rid} rejected, {row['coins']} coins returned.")
        return redirect("cashout_admin")
    pending = db.run("select", "SELECT * FROM cashout_requests WHERE status='pending' ORDER BY id")
    done = db.run("select", "SELECT * FROM cashout_requests WHERE status<>'pending' ORDER BY id DESC LIMIT 50")
    for r in pending + done:
        r["network_name"] = NETWORKS.get(r["network"], {}).get("name", r["network"])
    return render(request, "admin/cashouts.html", {"pending": pending, "done": done})
