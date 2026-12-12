# pages/views_market.py
"""Bazaar characters sold for real money (reais) through Mercado Pago, marketplace style.

The seller connects their own Mercado Pago account (OAuth). A character can then be listed with a
fixed price in BRL. The buyer pays with Pix; the payment is created with the seller's token and an
`application_fee` for the server, so Mercado Pago splits it: the fee goes to the server's account,
the rest to the seller. The server never holds the sale money. When Mercado Pago reports the
payment approved, the character moves to the buyer's account.

Pix only (MP_BAZAAR_PIX_ONLY): a card payment can be charged back after the character was handed
over. While a buyer has an open Pix charge the offer is reserved for MP_BAZAAR_RESERVE_MINUTES.

Off until MP_MARKETPLACE_CLIENT_ID / MP_MARKETPLACE_CLIENT_SECRET are set. The application's
redirect URL must be MP_MARKETPLACE_REDIRECT_URI.
"""
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .db import DB
from .views_bazaar import hand_over

MP_AUTH = "https://auth.mercadopago.com/authorization"
MP_TOKEN = "https://api.mercadopago.com/oauth/token"
MP_PAYMENTS = "https://api.mercadopago.com/v1/payments"
BRT = timezone(timedelta(hours=-3))  # Mercado Pago wants the expiry with an offset


def enabled():
    return bool(settings.MP_MARKETPLACE_CLIENT_ID and settings.MP_MARKETPLACE_CLIENT_SECRET)


def _acc(request):
    name = str(request.user.username)
    return int(name) if name.isdigit() else 0


def fee_for(price):
    """The server's cut of a sale, in reais (MP_BAZAAR_FEE_PERCENT, at least MP_BAZAAR_MIN_FEE_BRL)."""
    price = Decimal(str(price))
    fee = (price * Decimal(settings.MP_BAZAAR_FEE_PERCENT) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return max(fee, Decimal(str(settings.MP_BAZAAR_MIN_FEE_BRL))).min(price)


# ---- the seller's Mercado Pago account ----------------------------------------------------------
def seller(db, account_id):
    return db.run("select_one", "SELECT * FROM mp_sellers WHERE account_id=%s", [account_id])


def _save_token(db, account_id, tok):
    now = int(time.time())
    db.run("execute", """
        INSERT INTO mp_sellers (account_id, mp_user_id, access_token, refresh_token, expires_at, connected_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE mp_user_id=VALUES(mp_user_id), access_token=VALUES(access_token),
                                refresh_token=VALUES(refresh_token), expires_at=VALUES(expires_at)
    """, [account_id, str(tok.get("user_id", "")), tok["access_token"], tok.get("refresh_token", ""),
          now + int(tok.get("expires_in") or 0), now])


def refresh_seller_tokens(db, stdout=None):
    """Renew seller tokens that expire within 30 days (Mercado Pago's last about 180 days)."""
    if not enabled():
        return
    soon = int(time.time()) + 30 * 86400
    for s in db.run("select", "SELECT account_id, refresh_token FROM mp_sellers WHERE expires_at < %s "
                              "AND refresh_token <> ''", [soon]):
        try:
            r = requests.post(MP_TOKEN, timeout=20, data={
                "client_id": settings.MP_MARKETPLACE_CLIENT_ID, "client_secret": settings.MP_MARKETPLACE_CLIENT_SECRET,
                "grant_type": "refresh_token", "refresh_token": s["refresh_token"]})
            r.raise_for_status()
            _save_token(db, int(s["account_id"]), r.json())
        except (requests.RequestException, KeyError) as e:
            if stdout:
                stdout.write(f"mercadopago: could not refresh account {s['account_id']}: {e}")


@login_required
def mp_connect(request):
    if not enabled():
        messages.error(request, "Selling for reais is not switched on yet.")
        return redirect("bazaar_sell")
    if request.GET.get("adult") != "1":
        messages.error(request, "You must confirm you are 18 or older to sell for real money.")
        return redirect("bazaar_sell")
    state = secrets.token_urlsafe(24)
    request.session["mp_oauth_state"] = state
    return redirect(MP_AUTH + "?" + urlencode({
        "client_id": settings.MP_MARKETPLACE_CLIENT_ID, "response_type": "code", "platform_id": "mp",
        "state": state, "redirect_uri": settings.MP_MARKETPLACE_REDIRECT_URI}))


@login_required
def mp_callback(request):
    acc = _acc(request)
    expected = request.session.pop("mp_oauth_state", None)
    if not acc or not expected or request.GET.get("state") != expected or not request.GET.get("code"):
        messages.error(request, "Connecting Mercado Pago failed or was cancelled. Please try again.")
        return redirect("bazaar_sell")
    try:
        r = requests.post(MP_TOKEN, timeout=20, data={
            "client_id": settings.MP_MARKETPLACE_CLIENT_ID, "client_secret": settings.MP_MARKETPLACE_CLIENT_SECRET,
            "grant_type": "authorization_code", "code": request.GET["code"],
            "redirect_uri": settings.MP_MARKETPLACE_REDIRECT_URI})
        r.raise_for_status()
        _save_token(DB(), acc, r.json())
    except (requests.RequestException, KeyError):
        messages.error(request, "Could not reach Mercado Pago. Please try again in a moment.")
        return redirect("bazaar_sell")
    messages.success(request, "Mercado Pago connected: you can now sell characters for reais.")
    return redirect("bazaar_sell")


@login_required
@require_POST
def mp_disconnect(request):
    acc = _acc(request)
    db = DB()
    if db.run("scalar", "SELECT COUNT(*) FROM bazaar_offers WHERE seller_account_id=%s AND status='active' "
                        "AND currency='brl'", [acc]):
        messages.error(request, "You have characters for sale in reais: wait until they end first.")
    else:
        db.run("execute", "DELETE FROM mp_sellers WHERE account_id=%s", [acc])
        messages.success(request, "Mercado Pago disconnected.")
    return redirect("bazaar_sell")


# ---- buying ---------------------------------------------------------------------------------------
@login_required
@require_POST
def buy_brl(request, offer_id: int):
    """Reserve the offer and create the Pix charge (with the seller's token and our fee)."""
    if not enabled():
        return JsonResponse({"error": "Buying for reais is not switched on yet."}, status=503)
    db = DB()
    buyer = _acc(request)
    now = int(time.time())
    offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s AND status='active' AND currency='brl'",
                   [offer_id])
    if not offer or now >= int(offer["end_time"]):
        return JsonResponse({"error": "This character is no longer for sale."}, status=404)
    if not buyer or buyer == int(offer["seller_account_id"]):
        return JsonResponse({"error": "You can't buy your own character."}, status=400)
    s = seller(db, int(offer["seller_account_id"]))
    if not s:
        return JsonResponse({"error": "The seller's Mercado Pago is not connected any more."}, status=409)

    # an open charge of this buyer for this offer: show it again
    open_pay = db.run("select_one", "SELECT * FROM bazaar_mp_payments WHERE offer_id=%s AND buyer_account_id=%s "
                                    "AND status='pending' AND expires_at > %s", [offer_id, buyer, now])
    if open_pay:
        return JsonResponse({"id": open_pay["id"], "qr_code": open_pay["qr_code"], "qr_image": open_pay["qr_image"],
                             "amount": str(open_pay["amount_brl"]), "minutes": max(1, (int(open_pay["expires_at"]) - now) // 60)})

    minutes = settings.MP_BAZAAR_RESERVE_MINUTES
    # reserve first, so two buyers can't pay for the same character
    if not db.run("execute", "UPDATE bazaar_offers SET reserved_by=%s, reserved_until=%s WHERE id=%s "
                             "AND status='active' AND (reserved_until < %s OR reserved_by=%s)",
                  [buyer, now + minutes * 60 + 120, offer_id, now, buyer]):
        return JsonResponse({"error": "Someone else is paying for this character right now. Try again in a few minutes."},
                            status=409)
    price = Decimal(str(offer["price_brl"]))
    fee = fee_for(price)
    body = {
        "transaction_amount": float(price),
        "description": f"Bestserver Retro character {offer['player_name']}",
        "payment_method_id": "pix",
        "payer": {"email": request.user.email or f"account{buyer}@bestserverots.com"},
        "external_reference": f"bazaar:{offer_id}:{buyer}",
        "notification_url": settings.MP_BAZAAR_WEBHOOK_URL,
        "date_of_expiration": (datetime.now(timezone.utc) + timedelta(minutes=minutes)).astimezone(BRT)
                              .isoformat(timespec="milliseconds"),
        "application_fee": float(fee),
    }
    try:
        r = requests.post(MP_PAYMENTS, json=body, timeout=20, headers={
            "Authorization": f"Bearer {s['access_token']}", "X-Idempotency-Key": str(uuid.uuid4())})
        r.raise_for_status()
        pay = r.json()
    except requests.RequestException:
        db.run("execute", "UPDATE bazaar_offers SET reserved_until=0, reserved_by=0 WHERE id=%s AND reserved_by=%s",
               [offer_id, buyer])
        return JsonResponse({"error": "Mercado Pago did not create the Pix charge. Please try again."}, status=502)
    data = (pay.get("point_of_interaction") or {}).get("transaction_data") or {}
    db.run("execute", """
        INSERT INTO bazaar_mp_payments (id, offer_id, buyer_account_id, seller_account_id, amount_brl, fee_brl,
                                        status, qr_code, qr_image, created_at, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, [int(pay["id"]), offer_id, buyer, int(offer["seller_account_id"]), price, fee, pay.get("status", "pending"),
          data.get("qr_code", ""), data.get("qr_code_base64", ""), now, now + minutes * 60])
    return JsonResponse({"id": pay["id"], "qr_code": data.get("qr_code"), "qr_image": data.get("qr_code_base64"),
                         "amount": str(price), "minutes": minutes})


def settle(db, payment_id):
    """Ask Mercado Pago about a bazaar payment; when it is approved, the character goes to the buyer.
    Returns the payment's status (None when it is not one of ours)."""
    row = db.run("select_one", "SELECT * FROM bazaar_mp_payments WHERE id=%s", [int(payment_id)])
    if not row:
        return None
    if row["status"] == "approved" and row["settled_at"]:
        return "approved"
    s = seller(db, int(row["seller_account_id"]))
    if not s:
        return row["status"]
    try:
        r = requests.get(f"{MP_PAYMENTS}/{int(payment_id)}", timeout=15,
                         headers={"Authorization": f"Bearer {s['access_token']}"})
        r.raise_for_status()
        pay = r.json()
    except requests.RequestException:
        return row["status"]
    status = pay.get("status") or row["status"]
    now = int(time.time())
    paid_enough = Decimal(str(pay.get("transaction_amount") or 0)) >= Decimal(str(row["amount_brl"]))
    if status == "approved" and paid_enough and pay.get("external_reference") == \
            f"bazaar:{row['offer_id']}:{row['buyer_account_id']}":
        # mark first: a webhook and the status poll may arrive at the same time
        if db.run("execute", "UPDATE bazaar_mp_payments SET status='approved', settled_at=%s "
                             "WHERE id=%s AND settled_at IS NULL", [now, int(payment_id)]):
            offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s", [row["offer_id"]])
            db.run("execute", "UPDATE bazaar_offers SET status='sold', current_bidder_account_id=%s, reserved_until=0, "
                              "updated_at=%s, end_time=%s WHERE id=%s",
                   [row["buyer_account_id"], now, now, row["offer_id"]])
            hand_over(db, int(offer["player_id"]), int(row["buyer_account_id"]), True)
        return "approved"
    if status != row["status"]:
        db.run("execute", "UPDATE bazaar_mp_payments SET status=%s WHERE id=%s", [status, int(payment_id)])
        if status in ("cancelled", "rejected", "refunded", "charged_back", "expired"):
            db.run("execute", "UPDATE bazaar_offers SET reserved_until=0, reserved_by=0 WHERE id=%s AND reserved_by=%s",
                   [row["offer_id"], row["buyer_account_id"]])
    return status


@login_required
def buy_status(request):
    """The offer page asks this every few seconds while the Pix QR code is shown."""
    try:
        pid = int(request.GET.get("id", "0"))
    except ValueError:
        return HttpResponseBadRequest("bad id")
    db = DB()
    owner = db.run("scalar", "SELECT buyer_account_id FROM bazaar_mp_payments WHERE id=%s", [pid])
    if not owner or int(owner) != _acc(request):
        raise Http404()
    return JsonResponse({"status": settle(db, pid)})


@csrf_exempt
def mp_webhook(request):
    """Mercado Pago's notice that a bazaar payment changed. Nothing in the notice is trusted:
    settle() asks Mercado Pago with the seller's token."""
    pid = request.GET.get("data.id") or request.GET.get("id") or ""
    if not pid:
        try:
            import json
            pid = str((json.loads(request.body.decode() or "{}").get("data") or {}).get("id") or "")
        except ValueError:
            pid = ""
    if pid.isdigit():
        settle(DB(), pid)
    return HttpResponse(status=200)
