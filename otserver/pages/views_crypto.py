# pages/views_crypto.py
"""Buying a Char Bazaar character with USDC/USDT on Polygon (pages/crypto.py) and the staff page."""
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import crypto
from .db import DB


def _acc(request):
    name = str(request.user.username)
    return int(name) if name.isdigit() else 0


def _order_json(o, now):
    return {"id": o["id"], "token": crypto.TOKENS[o["token"]]["name"], "network": "Polygon",
            "address": settings.CRYPTO_WALLET_ADDRESS, "amount": str(crypto.usd(o["amount_units"])),
            "uri": crypto.payment_uri(o["token"], settings.CRYPTO_WALLET_ADDRESS, o["amount_units"]),
            "minutes": max(1, (int(o["expires_at"]) - now) // 60)}


@login_required
@require_POST
def buy_crypto(request, offer_id: int):
    if not crypto.enabled():
        return JsonResponse({"error": "Paying with crypto is not switched on yet."}, status=503)
    token = request.POST.get("token", "")
    if token not in crypto.TOKENS:
        return JsonResponse({"error": "Pick USDC or USDT."}, status=400)
    db = DB()
    buyer = _acc(request)
    now = int(time.time())
    offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s AND status='active' AND currency='crypto'",
                   [offer_id])
    if not offer or now >= int(offer["end_time"]):
        return JsonResponse({"error": "This character is no longer for sale."}, status=404)
    if not buyer or buyer == int(offer["seller_account_id"]):
        return JsonResponse({"error": "You can't buy your own character."}, status=400)

    open_order = db.run("select_one", "SELECT * FROM crypto_orders WHERE offer_id=%s AND buyer_account_id=%s "
                                      "AND status='pending' AND token=%s AND expires_at > %s",
                        [offer_id, buyer, token, now])
    if open_order:
        return JsonResponse(_order_json(open_order, now))
    minutes = settings.CRYPTO_RESERVE_MINUTES
    # reserve first, so two buyers can't pay for the same character (the extra minutes cover a
    # payment sent at the last moment that is still being finalized)
    if not db.run("execute", "UPDATE bazaar_offers SET reserved_by=%s, reserved_until=%s WHERE id=%s "
                             "AND status='active' AND (reserved_until < %s OR reserved_by=%s)",
                  [buyer, now + (minutes + 15) * 60, offer_id, now, buyer]):
        return JsonResponse({"error": "Someone else is paying for this character right now. Try again later."}, status=409)
    db.run("execute", "UPDATE crypto_orders SET status='expired' WHERE offer_id=%s AND buyer_account_id=%s "
                      "AND status='pending'", [offer_id, buyer])  # the other token's order, if any
    price = crypto.units(offer["price_usd"])
    try:
        amount = crypto.unique_amount(db, token, price)
    except crypto.RPCError as e:
        return JsonResponse({"error": str(e)}, status=503)
    db.run("execute", """
        INSERT INTO crypto_orders (offer_id, buyer_account_id, seller_account_id, token, amount_units, price_units,
                                   fee_units, payout_address, status, created_at, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
    """, [offer_id, buyer, offer["seller_account_id"], token, amount, price, crypto.fee_units(price),
          offer["payout_address"], now, now + minutes * 60])
    order = db.run("select_one", "SELECT * FROM crypto_orders WHERE offer_id=%s AND buyer_account_id=%s "
                                 "AND status='pending' AND token=%s ORDER BY id DESC LIMIT 1", [offer_id, buyer, token])
    return JsonResponse(_order_json(order, now))


@login_required
def crypto_status(request):
    try:
        oid = int(request.GET.get("id", "0"))
    except ValueError:
        return HttpResponseBadRequest("bad id")
    o = DB().run("select_one", "SELECT buyer_account_id, status, paid_tx FROM crypto_orders WHERE id=%s", [oid])
    if not o or int(o["buyer_account_id"]) != _acc(request):
        raise Http404()
    return JsonResponse({"status": o["status"], "tx": crypto.explorer_tx(o["paid_tx"]) if o["paid_tx"] else ""})


@staff_member_required
def crypto_admin(request):
    db = DB()
    now = int(time.time())
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "release":  # a payout held over the automatic limit; 'approved' skips the limits
            if db.run("execute", "UPDATE crypto_payouts SET status='approved', error=NULL WHERE id=%s AND status='held'",
                      [request.POST.get("id")]):
                messages.success(request, "Payout released: it is sent within a minute.")
        elif action == "refund":  # an unmatched deposit sent back to an address the payer gave
            to = (request.POST.get("to") or "").strip()
            dep = db.run("select_one", "SELECT * FROM crypto_deposits WHERE tx_hash=%s AND log_index=%s AND status='unmatched'",
                         [request.POST.get("tx"), request.POST.get("index")])
            if not dep or not crypto.ADDRESS_RE.match(to):
                messages.error(request, "Give a valid Polygon address (0x...).")
            else:
                db.run("execute", "UPDATE crypto_deposits SET status='refunded' WHERE tx_hash=%s AND log_index=%s",
                       [dep["tx_hash"], dep["log_index"]])
                db.run("execute", "INSERT INTO crypto_payouts (kind, token, to_addr, amount_units, status, created_at) "
                                  "VALUES ('refund', %s, %s, %s, 'approved', %s)", [dep["token"], to, dep["amount_units"], now])
                messages.success(request, "Refund queued: it is sent within a minute.")
        elif action == "keep":  # an unmatched deposit staff decided to keep (e.g. a test, a tip)
            db.run("execute", "UPDATE crypto_deposits SET status='kept' WHERE tx_hash=%s AND log_index=%s AND status='unmatched'",
                   [request.POST.get("tx"), request.POST.get("index")])
            messages.success(request, "Marked as kept.")
        return redirect("crypto_admin")

    def rows(sql, args=()):
        out = db.run("select", sql, list(args))
        for r in out:
            for k in ("amount_units", "price_units", "fee_units"):
                if k in r and r[k] is not None:
                    r[k.replace("_units", "")] = crypto.usd(r[k])
            if r.get("tx_hash"):
                r["tx_url"] = crypto.explorer_tx(r["tx_hash"])
        return out
    balances = {}
    try:
        for t in crypto.TOKENS:
            balances[crypto.TOKENS[t]["name"]] = crypto.usd(crypto.token_balance(t, settings.CRYPTO_WALLET_ADDRESS))
    except crypto.RPCError as e:
        balances["error"] = str(e)
    return render(request, "admin/crypto.html", {
        "wallet": settings.CRYPTO_WALLET_ADDRESS,
        "balances": balances,
        "pol": db.run("scalar", "SELECT v FROM crypto_state WHERE k='pol'"),
        "owner": settings.CRYPTO_OWNER_ADDRESS,
        "unmatched": rows("SELECT * FROM crypto_deposits WHERE status='unmatched' ORDER BY created_at"),
        "held": rows("SELECT * FROM crypto_payouts WHERE status='held' ORDER BY id"),
        "payouts": rows("SELECT * FROM crypto_payouts ORDER BY id DESC LIMIT 30"),
        "orders": rows("SELECT * FROM crypto_orders ORDER BY id DESC LIMIT 30"),
    })
