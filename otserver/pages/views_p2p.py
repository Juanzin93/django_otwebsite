# pages/views_p2p.py
"""Char Bazaar direct payments (P2P): the buyer pays the seller in their own app -- Zelle, Cash App,
Venmo, PayPal, Pix, bank transfer -- and the website holds the character until the seller confirms.

1. The seller lists a character with a price (US$ or R$), the methods they accept with their
   handle for each, and how to contact them. Our fee is paid in coins: P2P_FEE_PERCENT of the price
   at the coin's value, at least P2P_MIN_FEE_COINS; held when listing, kept on a sale, returned if
   it does not sell.
2. A buyer reserves it (P2P_PAY_MINUTES to pay), sees the seller's handle for the chosen method,
   pays in their app, and presses "I've paid" (optionally with a reference).
3. The seller checks their app and presses "I received it": the character moves to the buyer.
   "I didn't receive it", or no answer in P2P_CONFIRM_HOURS, opens a dispute: the character stays
   locked and staff decide on /admin/p2p/.
The server never touches the money, so there is nothing to charge back and no payment account to
freeze. The seller's payment handles are shown only to the buyer who reserved; their contact to
logged-in players.
"""
import json
import math
import threading
import time
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.mail import send_mail
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .db import DB
from .views_bazaar import hand_over

METHODS = {  # key: (name, what the handle is, can the payer reverse it?)
    "zelle": ("Zelle", "email or phone", False),
    "cashapp": ("Cash App", "$Cashtag", False),
    "venmo": ("Venmo", "@username", True),
    "paypal": ("PayPal", "email", True),
    "pix": ("Pix", "chave Pix", False),
    "bank": ("Bank transfer", "bank details", False),
    "other": ("Other", "details", False),
}
CONTACTS = {"discord": "Discord", "whatsapp": "WhatsApp", "telegram": "Telegram", "email": "Email"}
CURRENCIES = {"USD": "US$", "BRL": "R$"}
OPEN = ("reserved", "paid", "disputed")


def _acc(request):
    name = str(request.user.username)
    return int(name) if name.isdigit() else 0


def fee_coins(price, currency):
    value = Decimal(str(settings.P2P_COIN_VALUE_BRL if currency == "BRL" else settings.P2P_COIN_VALUE_USD))
    coins = math.ceil(Decimal(str(price)) * Decimal(str(settings.P2P_FEE_PERCENT)) / 100 / value)
    return max(int(coins), settings.P2P_MIN_FEE_COINS)


def parse_listing(post):
    """The P2P part of the sell form -> (fields, error)."""
    currency = post.get("p2p_currency") if post.get("p2p_currency") in CURRENCIES else "USD"
    try:
        price = Decimal(post.get("p2p_price") or "0").quantize(Decimal("0.01"))
    except Exception:
        return None, "Invalid price."
    if price < Decimal(str(settings.P2P_MIN_PRICE)):
        return None, f"The minimum price is {settings.P2P_MIN_PRICE}."
    methods = []
    for key in METHODS:
        handle = (post.get(f"p2p_handle_{key}") or "").strip()[:120]
        if post.get(f"p2p_method_{key}") == "1":
            if not handle:
                return None, f"Write your {METHODS[key][0]} {METHODS[key][1]}."
            methods.append({"method": key, "handle": handle})
    if not methods:
        return None, "Pick at least one payment method."
    contact = {k: (post.get(f"p2p_contact_{k}") or "").strip()[:100] for k in CONTACTS}
    contact = {k: v for k, v in contact.items() if v}
    if not contact:
        return None, "Leave at least one way to contact you (Discord, WhatsApp, Telegram or email)."
    if post.get("adult_p2p") != "1":
        return None, "You must confirm you are 18 or older."
    return {"currency": currency, "price": price, "methods": methods, "contact": contact,
            "fee": fee_coins(price, currency)}, None


def describe(offer):
    """Template-friendly view of a P2P offer's methods and contact."""
    methods = json.loads(offer.get("p2p_methods") or "[]")
    for m in methods:
        name, what, reversible = METHODS.get(m["method"], (m["method"], "", False))
        m.update(name=name, what=what, reversible=reversible)
    contact = [{"kind": CONTACTS.get(k, k), "value": v} for k, v in json.loads(offer.get("p2p_contact") or "{}").items()]
    return methods, contact, CURRENCIES.get(offer.get("p2p_currency"), "")


def offer_context(offer):
    methods, contact, symbol = describe(offer)
    return {"methods": methods, "contact": contact, "symbol": symbol,
            "any_reversible": any(m["reversible"] for m in methods)}


def _email(account_id, subject, body):
    db = DB()
    to = db.run("scalar", "SELECT email FROM accounts WHERE id=%s", [account_id])
    if not to:
        return
    body += "\n\nYour trades: https://bestserverots.com/account/trades/\n-- Bestserver Retro"
    threading.Thread(target=send_mail, args=(subject, body, None, [to]), kwargs={"fail_silently": True},
                     daemon=True).start()


def _trade(db, trade_id, acc, role):
    t = db.run("select_one", "SELECT * FROM p2p_trades WHERE id=%s", [trade_id])
    if not t or int(t[f"{role}_account_id"]) != acc:
        return None
    return t


# ---- buyer --------------------------------------------------------------------------------------
@login_required
@require_POST
def reserve(request, offer_id: int):
    db = DB()
    buyer = _acc(request)
    now = int(time.time())
    offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s AND status='active' AND currency='p2p'", [offer_id])
    method = request.POST.get("method", "")
    if not settings.P2P_ENABLED:
        messages.error(request, "Characters are sold for coins only.")
        return redirect("bazaar_list")
    if not offer or now >= int(offer["end_time"]):
        messages.error(request, "This character is no longer for sale.")
        return redirect("bazaar_list")
    methods, _, _ = describe(offer)
    if method not in [m["method"] for m in methods]:
        messages.error(request, "Pick one of the seller's payment methods.")
        return redirect("bazaar_offer", offer_id=offer_id)
    if not buyer or buyer == int(offer["seller_account_id"]):
        messages.error(request, "You can't buy your own character.")
        return redirect("bazaar_offer", offer_id=offer_id)
    if db.run("scalar", "SELECT COUNT(*) FROM p2p_trades WHERE buyer_account_id=%s AND status IN ('reserved','paid')",
              [buyer]) >= settings.P2P_MAX_OPEN_PER_BUYER:
        messages.error(request, "Finish your other open trades first.")
        return redirect("account_trades")
    pay_until = now + settings.P2P_PAY_MINUTES * 60
    # an earlier buyer's reservation that ran out (the 5-minute timer may not have closed it yet)
    db.run("execute", "UPDATE p2p_trades SET status='expired', closed_at=%s WHERE offer_id=%s AND status='reserved' "
                      "AND deadline < %s", [now, offer_id, now])
    if not db.run("execute", "UPDATE bazaar_offers SET reserved_by=%s, reserved_until=%s WHERE id=%s AND status='active' "
                             "AND reserved_until < %s", [buyer, pay_until, offer_id, now]):
        messages.error(request, "Someone else is buying this character right now. Try again later.")
        return redirect("bazaar_offer", offer_id=offer_id)
    db.run("execute", "INSERT INTO p2p_trades (offer_id, buyer_account_id, seller_account_id, method, price, currency, "
                      "status, created_at, deadline) VALUES (%s,%s,%s,%s,%s,%s,'reserved',%s,%s)",
           [offer_id, buyer, offer["seller_account_id"], method, offer["p2p_price"], offer["p2p_currency"], now, pay_until])
    _email(int(offer["seller_account_id"]), f"Someone is buying {offer['player_name']}",
           f"A buyer reserved {offer['player_name']} and is paying you {CURRENCIES[offer['p2p_currency']]} "
           f"{offer['p2p_price']} by {METHODS[method][0]}. Check your {METHODS[method][0]} and confirm on the website "
           f"when the money arrives. Never confirm before you see it.")
    return redirect("account_trades")


@login_required
@require_POST
def mark_paid(request, trade_id: int):
    db = DB()
    t = _trade(db, trade_id, _acc(request), "buyer")
    now = int(time.time())
    if not t or t["status"] != "reserved":
        messages.error(request, "That trade can't be marked as paid.")
        return redirect("account_trades")
    confirm_until = now + settings.P2P_CONFIRM_HOURS * 3600
    db.run("execute", "UPDATE p2p_trades SET status='paid', paid_at=%s, deadline=%s, buyer_note=%s WHERE id=%s",
           [now, confirm_until, (request.POST.get("note") or "").strip()[:255], t["id"]])
    # the character stays reserved while the seller checks (and through any dispute)
    db.run("execute", "UPDATE bazaar_offers SET reserved_until=%s WHERE id=%s", [confirm_until + 30 * 86400, t["offer_id"]])
    _email(int(t["seller_account_id"]), "A buyer says they paid you",
           f"The buyer says they sent {CURRENCIES.get(t['currency'], '')} {t['price']} by {METHODS[t['method']][0]}"
           + (f" (reference: {request.POST.get('note')})" if request.POST.get("note") else "") +
           f". Check your {METHODS[t['method']][0]} and confirm on the website within {settings.P2P_CONFIRM_HOURS} hours, "
           "or report that it did not arrive.")
    messages.success(request, "Marked as paid. The seller confirms when the money arrives; you'll get an email.")
    return redirect("account_trades")


@login_required
@require_POST
def cancel(request, trade_id: int):
    db = DB()
    t = _trade(db, trade_id, _acc(request), "buyer")
    if not t or t["status"] != "reserved":
        messages.error(request, "Only a trade you haven't paid yet can be cancelled.")
        return redirect("account_trades")
    db.run("execute", "UPDATE p2p_trades SET status='cancelled', closed_at=%s WHERE id=%s", [int(time.time()), t["id"]])
    db.run("execute", "UPDATE bazaar_offers SET reserved_until=0, reserved_by=0 WHERE id=%s", [t["offer_id"]])
    messages.success(request, "Cancelled.")
    return redirect("account_trades")


# ---- seller -------------------------------------------------------------------------------------
def complete(db, t, by):
    """The character to the buyer; the coin fee is kept."""
    now = int(time.time())
    if not db.run("execute", "UPDATE p2p_trades SET status='completed', closed_at=%s, closed_by=%s WHERE id=%s "
                             "AND status IN ('reserved','paid','disputed')", [now, by, t["id"]]):
        return False
    offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s", [t["offer_id"]])
    db.run("execute", "UPDATE bazaar_offers SET status='sold', current_bidder_account_id=%s, reserved_until=0, "
                      "updated_at=%s, end_time=%s WHERE id=%s", [t["buyer_account_id"], now, now, t["offer_id"]])
    hand_over(db, int(offer["player_id"]), int(t["buyer_account_id"]), True)
    _email(int(t["buyer_account_id"]), f"{offer['player_name']} is yours",
           f"The seller confirmed your payment: {offer['player_name']} is on your account now. Have fun!")
    return True


@login_required
@require_POST
def confirm(request, trade_id: int):
    db = DB()
    t = _trade(db, trade_id, _acc(request), "seller")
    if not t or t["status"] not in ("reserved", "paid"):
        messages.error(request, "That trade can't be confirmed.")
    elif complete(db, t, "seller"):
        messages.success(request, "Confirmed: the character moved to the buyer.")
    return redirect("account_trades")


@login_required
@require_POST
def dispute(request, trade_id: int):
    db = DB()
    acc = _acc(request)
    t = db.run("select_one", "SELECT * FROM p2p_trades WHERE id=%s", [trade_id])
    if not t or acc not in (int(t["seller_account_id"]), int(t["buyer_account_id"])) or t["status"] != "paid":
        messages.error(request, "That trade can't be disputed.")
        return redirect("account_trades")
    db.run("execute", "UPDATE p2p_trades SET status='disputed', dispute_note=%s, disputed_at=%s WHERE id=%s",
           [f"{'seller' if acc == int(t['seller_account_id']) else 'buyer'}: {(request.POST.get('note') or '').strip()[:240]}",
            int(time.time()), t["id"]])
    other = int(t["buyer_account_id"]) if acc == int(t["seller_account_id"]) else int(t["seller_account_id"])
    _email(other, "A trade is under review",
           "The other side reported a problem with your trade. The character stays locked until staff decide. "
           "Open a ticket in #support on Discord with your proof (receipt, screenshots).")
    messages.success(request, "Reported. The character stays locked; open a ticket in #support on Discord with your proof.")
    return redirect("account_trades")


@login_required
def trades(request):
    db = DB()
    acc = _acc(request)
    rows = db.run("select", """
        SELECT t.*, o.player_name, o.p2p_methods, o.p2p_contact, o.p2p_currency
          FROM p2p_trades t JOIN bazaar_offers o ON o.id = t.offer_id
         WHERE t.buyer_account_id=%s OR t.seller_account_id=%s
         ORDER BY t.id DESC LIMIT 30
    """, [acc, acc])
    now = int(time.time())
    for r in rows:
        r["role"] = "seller" if int(r["seller_account_id"]) == acc else "buyer"
        methods, contact, symbol = describe(r)
        r["symbol"] = symbol
        r["method_name"] = METHODS.get(r["method"], (r["method"],))[0]
        r["reversible"] = METHODS.get(r["method"], ("", "", False))[2]
        r["handle"] = next((m["handle"] for m in methods if m["method"] == r["method"]), "")
        r["contact"] = contact
        r["minutes_left"] = max(0, (int(r["deadline"] or 0) - now) // 60)
    return render(request, "pages/trades.html", {"trades": rows, "confirm_hours": settings.P2P_CONFIRM_HOURS})


# ---- staff --------------------------------------------------------------------------------------
@staff_member_required
def p2p_admin(request):
    db = DB()
    if request.method == "POST":
        t = db.run("select_one", "SELECT * FROM p2p_trades WHERE id=%s AND status='disputed'", [request.POST.get("id")])
        if not t:
            messages.error(request, "That trade is not disputed any more.")
        elif request.POST.get("action") == "buyer":
            complete(db, t, f"staff:{request.user.username}")
            messages.success(request, f"Trade #{t['id']}: character given to the buyer.")
        elif request.POST.get("action") == "seller":
            now = int(time.time())
            db.run("execute", "UPDATE p2p_trades SET status='refused', closed_at=%s, closed_by=%s WHERE id=%s",
                   [now, f"staff:{request.user.username}", t["id"]])
            db.run("execute", "UPDATE bazaar_offers SET reserved_until=0, reserved_by=0 WHERE id=%s", [t["offer_id"]])
            messages.success(request, f"Trade #{t['id']}: no payment, the character is for sale again.")
        return redirect("p2p_admin")
    disputed = db.run("select", """
        SELECT t.*, o.player_name, o.p2p_methods, o.p2p_contact, o.p2p_currency
          FROM p2p_trades t JOIN bazaar_offers o ON o.id = t.offer_id WHERE t.status='disputed' ORDER BY t.id""")
    recent = db.run("select", """
        SELECT t.*, o.player_name FROM p2p_trades t JOIN bazaar_offers o ON o.id = t.offer_id
         WHERE t.status <> 'disputed' ORDER BY t.id DESC LIMIT 40""")
    for r in disputed:
        methods, contact, symbol = describe(r)
        r["symbol"] = symbol
        r["method_name"] = METHODS.get(r["method"], (r["method"],))[0]
        r["handle"] = next((m["handle"] for m in methods if m["method"] == r["method"]), "")
        r["contact"] = contact
    return render(request, "admin/p2p.html", {"disputed": disputed, "recent": recent})


# ---- timers (bazaar_close, every 5 minutes) ------------------------------------------------------
def run_timers(db, stdout=None):
    now = int(time.time())
    for t in db.run("select", "SELECT * FROM p2p_trades WHERE status='reserved' AND deadline < %s", [now]):
        db.run("execute", "UPDATE p2p_trades SET status='expired', closed_at=%s WHERE id=%s", [now, t["id"]])
        db.run("execute", "UPDATE bazaar_offers SET reserved_until=0, reserved_by=0 WHERE id=%s AND reserved_by=%s",
               [t["offer_id"], t["buyer_account_id"]])
    for t in db.run("select", "SELECT * FROM p2p_trades WHERE status='paid' AND deadline < %s", [now]):
        db.run("execute", "UPDATE p2p_trades SET status='disputed', dispute_note='seller did not answer in time', "
                          "disputed_at=%s WHERE id=%s", [now, t["id"]])
        if stdout:
            stdout.write(f"p2p trade {t['id']}: the seller did not confirm in time, sent to staff")
