import json, os, time
from dataclasses import dataclass
from typing import List, Dict, Optional
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, HttpResponseBadRequest, HttpResponse, Http404
from django.shortcuts import render, redirect
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt

from .db import DB
db = DB()

# ---------- Config: coin packs ----------
@dataclass
class Pack:
    id: str
    coins: int
    price_usd: str
    price_brl: Optional[str] = None
    bonus: Optional[int] = None
    stripe_price_usd: Optional[str] = None
    stripe_price_brl: Optional[str] = None

# Coin packs. `coins` already includes the bonus (it is what gets credited);
# `bonus` is only shown. Priced so a month of premium (100 coins in the
# in-game shop) is about $5 / R$20. Stripe needs a Price ID per pack and
# currency, from the environment (STRIPE_PRICE_USD_C100, ...).
def _pack(pid, coins, usd, brl, bonus):
    return Pack(pid, coins, usd, brl, bonus=bonus,
                stripe_price_usd=os.getenv(f"STRIPE_PRICE_USD_{pid.upper()}"),
                stripe_price_brl=os.getenv(f"STRIPE_PRICE_BRL_{pid.upper()}"))

PACKS: List[Pack] = [
    _pack("c100",   100,   "4.99",  "19.90",  0),
    _pack("c220",   220,   "9.99",  "39.90", 10),
    _pack("c460",   460,  "19.99",  "79.90", 15),
    _pack("c1200", 1200,  "49.99", "199.90", 20),
    _pack("c2500", 2500,  "99.99", "399.90", 25),
    _pack("c5400", 5400, "199.99", "799.90", 35),
]

# Payments go through Stripe only. PayPal stays in the code but switched off:
# no buttons on the page, and its endpoints answer 404. (True to bring it back.)
PAYPAL_ENABLED = False

def _pack_by_id(pid:str)->Optional[Pack]:
    for p in PACKS:
        if p.id == pid:
            return p
    return None

# ---------- Helpers ----------
def _ot_account_id(user) -> Optional[int]:
    # The web login username is the OT account's numeric id (see auth_backends.OTAccountBackend)
    return user.username or None

def _credit_coins(account_id: int, coins: int, txid: str, method: str):
    """
    Idempotent credit:
      - Insert into coin_tx first with UNIQUE(method, external_id)
      - Only if the INSERT actually created a row, bump accounts.coins
    """
    now = int(time.time())

    # Try to record the transaction; ON DUPLICATE keeps it idempotent.
    inserted = db.run("execute", """
        INSERT INTO coin_tx (account_id, coins, method, external_id, created_at)
        VALUES (%s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE external_id = external_id
    """, [account_id, coins, method, txid, now])

    # db.run("execute", ...) returns an int rowcount in your DB helper.
    # If rowcount > 0, the insert happened (not a duplicate), so credit the account.
    if inserted and inserted > 0:
        db.run("execute", """
            UPDATE accounts
               SET coins = COALESCE(coins, 0) + %s
             WHERE id = %s
        """, [coins, account_id])

# ---------- Donate page ----------
@login_required
def donate(request):
    acc_email = request.user.email
    acc_id = request.user.username
    if not acc_id:
        return HttpResponseBadRequest(json.dumps({"error":"Account not linked"}), content_type="application/json")
    
    currency = request.GET.get("currency", "USD").upper()
    currency = "BRL" if currency == "BRL" else "USD"
    packs = []
    for p in PACKS:
        packs.append({
            "id": p.id,
            "coins": p.coins,
            "price_usd": p.price_usd,
            "price_brl": p.price_brl,
            "bonus": p.bonus,
        })
    ctx = {
        "packs": packs,
        "currency": currency,
        "STRIPE_PUBLIC_KEY": getattr(settings, "STRIPE_PUBLIC_KEY", None),
        "STRIPE_PIX_ENABLED": bool(getattr(settings, "STRIPE_PIX_ENABLED", False)),
        "PAYPAL_CLIENT_ID": getattr(settings, "PAYPAL_CLIENT_ID", None) if PAYPAL_ENABLED else None,
        "PIX_KEY": getattr(settings, "PIX_KEY", None),
        "PIX_QR_IMAGE": getattr(settings, "PIX_QR_IMAGE", None),
        "MP_PIX_ENABLED": bool(getattr(settings, "MERCADOPAGO_ACCESS_TOKEN", None)),
        "acc_id": acc_id,
        "acc_email": acc_email,
    }
    return render(request, "pages/donate.html", ctx)

# ---------- Stripe ----------
@login_required
def create_checkout_session(request):
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")
    try:
        payload = json.loads(request.body.decode())
    except Exception:
        return HttpResponseBadRequest("Bad JSON")

    pack_id = payload.get("pack")
    currency = (payload.get("currency") or "USD").upper()
    currency = "BRL" if currency == "BRL" else "USD"

    pack = _pack_by_id(pack_id)
    if not pack:
        return HttpResponseBadRequest(json.dumps({"error": "Unknown pack"}), content_type="application/json")

    import stripe
    stripe.api_key = settings.STRIPE_API_KEY

    # choose price by currency: a Price ID from the environment if one is set
    # (STRIPE_PRICE_USD_C100, ...), else the pack's own price sent along with the
    # checkout -- no products need creating in the Stripe dashboard for that.
    price_id = pack.stripe_price_brl if currency == "BRL" else pack.stripe_price_usd
    if price_id:
        line_item = {"price": price_id, "quantity": 1}
    else:
        amount = pack.price_brl if currency == "BRL" else pack.price_usd
        line_item = {
            "price_data": {
                "currency": currency.lower(),
                "unit_amount": int(round(float(amount) * 100)),
                "product_data": {"name": f"{pack.coins} Bestserver Retro coins"},
            },
            "quantity": 1,
        }

    acc_id = _ot_account_id(request.user)
    if not acc_id:
        return HttpResponseBadRequest(json.dumps({"error":"Account not linked"}), content_type="application/json")

    # Offer PIX in BRL if enabled
    pm_types = ["card"]
    if currency == "BRL" and getattr(settings, "STRIPE_PIX_ENABLED", False):
        pm_types = ["card", "pix"]

    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=pm_types,
        line_items=[line_item],
        success_url=request.build_absolute_uri(reverse("store_success")),
        cancel_url=request.build_absolute_uri(reverse("store_cancel")),
        metadata={
            "user_id": str(request.user.id),
            "ot_account_id": str(acc_id),
            "pack_id": pack.id,
            "coins": str(pack.coins),
            "currency": currency,
        }
    )
    return JsonResponse({"id": session.id})

@csrf_exempt
def stripe_webhook(request):
    import stripe
    stripe.api_key = settings.STRIPE_API_KEY
    payload = request.body
    sig = request.headers.get("Stripe-Signature", "")
    endpoint_secret = getattr(settings, "STRIPE_WEBHOOK_SECRET", None)
    if not endpoint_secret:
        # Without the signing secret anyone could post a fake "payment
        # completed" here and be credited coins: refuse everything until it is set.
        return HttpResponse(status=503)
    try:
        event = stripe.Webhook.construct_event(payload, sig, endpoint_secret).to_dict() # (recent stripe-python objects aren't dicts)
    except Exception:
        return HttpResponse(status=400)

    # Card payments are paid when the checkout completes; Pix (and other
    # delayed methods) complete first and are paid later, which Stripe
    # reports as checkout.session.async_payment_succeeded. Coins only once
    # the money is really in -- crediting on "completed" alone would hand out
    # coins for an unpaid Pix.
    if event.get("type") in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session = event["data"]["object"]
        if session.get("payment_status") != "paid":
            return HttpResponse(status=200)  # not paid yet: its async_payment_succeeded comes later
        md = session.get("metadata", {}) or {}
        try:
            acc_id = int(md.get("ot_account_id"))
            coins  = int(md.get("coins"))
            txid   = session.get("id")
        except Exception:
            return HttpResponse(status=200)  # ignore quietly
        _credit_coins(acc_id, coins, txid, method="stripe")
    elif event.get("type") == "payment_intent.succeeded":
        # covers PIX if you use PaymentIntents directly; Checkout already handled above
        pass

    return HttpResponse(status=200)

# ---------- PayPal (simple capture) ----------
import base64, requests

def _paypal_token() -> Optional[str]:
    cid = getattr(settings, "PAYPAL_CLIENT_ID", None)
    sec = getattr(settings, "PAYPAL_SECRET", None)
    if not (cid and sec): return None
    env = getattr(settings, "PAYPAL_ENV", "sandbox")
    host = "https://api-m.sandbox.paypal.com" if env != "live" else "https://api-m.paypal.com"
    r = requests.post(
        host + "/v1/oauth2/token",
        headers={"Accept": "application/json"},
        data={"grant_type": "client_credentials"},
        auth=(cid, sec),
        timeout=15,
    )
    if r.ok:
        return r.json().get("access_token")
    return None

@login_required
def paypal_create(request):
    if not PAYPAL_ENABLED:
        raise Http404()
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")
    data = json.loads(request.body.decode())
    pack_id = data.get("pack")
    currency = (data.get("currency") or "USD").upper()
    pack = _pack_by_id(pack_id)
    if not pack:
        return HttpResponseBadRequest(json.dumps({"error":"Bad pack"}), content_type="application/json")
    # The pack's own price -- never an amount from the browser (anyone could
    # have sent 0.01 for the biggest pack).
    currency = "BRL" if currency == "BRL" else "USD"
    amount = pack.price_brl if currency == "BRL" else pack.price_usd
    acc_id = _ot_account_id(request.user)
    if not acc_id:
        return HttpResponseBadRequest(json.dumps({"error":"Account not linked"}), content_type="application/json")

    token = _paypal_token()
    if not token:
        return HttpResponseBadRequest(json.dumps({"error":"PayPal not configured"}), content_type="application/json")

    env = getattr(settings, "PAYPAL_ENV", "sandbox")
    host = "https://api-m.sandbox.paypal.com" if env != "live" else "https://api-m.paypal.com"

    r = requests.post(
        host + "/v2/checkout/orders",
        headers={"Authorization": f"Bearer {token}", "Content-Type":"application/json"},
        json={
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": pack.id,
                "amount": {"currency_code": currency, "value": amount},
                "custom_id": f"acc:{acc_id}:coins:{pack.coins}"
            }],
            "application_context": {
                "shipping_preference": "NO_SHIPPING",
                "brand_name": getattr(settings, "SITE_NAME", "Bestserverretro"),
                "user_action": "PAY_NOW",
                "return_url": request.build_absolute_uri(reverse("store_success")),
                "cancel_url": request.build_absolute_uri(reverse("store_cancel")),
            }
        },
        timeout=20
    )
    if not r.ok:
        return HttpResponseBadRequest(json.dumps({"error":"PayPal create failed"}), content_type="application/json")
    return JsonResponse({"id": r.json()["id"]})

@login_required
def paypal_capture(request):
    if not PAYPAL_ENABLED:
        raise Http404()
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")
    data = json.loads(request.body.decode())
    order_id = data.get("orderID")
    token = _paypal_token()
    if not (order_id and token):
        return JsonResponse({"ok": False, "error": "Missing"}, status=400)

    env = getattr(settings, "PAYPAL_ENV", "sandbox")
    host = "https://api-m.sandbox.paypal.com" if env != "live" else "https://api-m.paypal.com"

    r = requests.post(
        host + f"/v2/checkout/orders/{order_id}/capture",
        headers={"Authorization": f"Bearer {token}", "Content-Type":"application/json"},
        timeout=20
    )
    if not r.ok:
        return JsonResponse({"ok": False, "error": "Capture failed"}, status=400)

    j = r.json()
    status = j.get("status")
    try:
        # pull pack/coins from purchase unit
        pu = (j.get("purchase_units") or [])[0]
        ref = pu.get("reference_id")  # our pack.id
        custom = pu.get("payments",{}).get("captures",[{}])[0].get("custom_id") or pu.get("custom_id")
        # custom_id format acc:123:coins:250
        parts = (custom or "").split(":")
        acc_id = int(parts[1]) if len(parts) >= 4 else _ot_account_id(request.user)
        coins  = int(parts[3]) if len(parts) >= 4 else (_pack_by_id(ref).coins if _pack_by_id(ref) else 0)
    except Exception:
        acc_id, coins = _ot_account_id(request.user), 0

    if status == "COMPLETED" and acc_id and coins:
        _credit_coins(acc_id, coins, order_id, method="paypal")
        return JsonResponse({"ok": True})
    return JsonResponse({"ok": False, "error": "Not completed"}, status=400)

# ---------- Result pages ----------
@login_required
def store_success(request):
    return render(request, "pages/store_success.html")

@login_required
def store_cancel(request):
    return render(request, "pages/store_cancel.html")


# ---------- Pix, by hand ----------
# Stripe only offers Pix to Brazilian accounts, so Pix goes to the PIX_KEY
# shown on the donate page. The player then claims the coins with the Pix
# transaction id (the E2E id on their receipt); staff check the bank and
# approve or reject on /admin/pix/. Approving credits the coins -- once per
# transaction id (coin_tx is unique per method and id).
from django.contrib.admin.views.decorators import staff_member_required
import re as _re

def _ensure_pix_claims():
    db.run("execute", """
        CREATE TABLE IF NOT EXISTS pix_claims (
            id INT AUTO_INCREMENT PRIMARY KEY,
            account_id INT NOT NULL,
            pack_id VARCHAR(16) NOT NULL,
            coins INT NOT NULL,
            amount_brl VARCHAR(16) NOT NULL,
            txid VARCHAR(64) NOT NULL UNIQUE,
            status VARCHAR(10) NOT NULL DEFAULT 'pending',
            created_at INT NOT NULL,
            decided_at INT NULL,
            decided_by VARCHAR(64) NULL
        )""", [])

@login_required
def pix_claim(request):
    # (PIX by hand was removed from the donation page on 2026-10-15)
    return redirect("donate")


def _pix_claim_manual(request):
    if request.method != "POST":
        return redirect(reverse("donate") + "?currency=BRL")
    pack = _pack_by_id(request.POST.get("pack", ""))
    txid = (request.POST.get("txid") or "").strip()
    acc_id = _ot_account_id(request.user)
    if not pack or not acc_id or not _re.fullmatch(r"[A-Za-z0-9]{10,64}", txid):
        return redirect(reverse("donate") + "?currency=BRL&pix=bad")
    _ensure_pix_claims()
    if db.run("select_one", "SELECT id FROM pix_claims WHERE txid=%s", [txid]):
        return redirect(reverse("donate") + "?currency=BRL&pix=dup")
    db.run("execute", """
        INSERT INTO pix_claims (account_id, pack_id, coins, amount_brl, txid, status, created_at)
        VALUES (%s, %s, %s, %s, %s, 'pending', %s)""",
        [int(acc_id), pack.id, pack.coins, pack.price_brl, txid, int(time.time())])
    return redirect(reverse("donate") + "?currency=BRL&pix=sent")

@staff_member_required
def pix_admin(request):
    _ensure_pix_claims()
    note = ""
    if request.method == "POST":
        claim = db.run("select_one", "SELECT * FROM pix_claims WHERE id=%s AND status='pending'", [request.POST.get("id")])
        action = request.POST.get("action")
        if claim and action in ("approve", "reject"):
            if action == "approve":
                _credit_coins(int(claim["account_id"]), int(claim["coins"]), claim["txid"], method="pix")
            db.run("execute", "UPDATE pix_claims SET status=%s, decided_at=%s, decided_by=%s WHERE id=%s",
                   ["approved" if action == "approve" else "rejected", int(time.time()), request.user.get_username(), claim["id"]])
            note = f"Claim {claim['id']} {'approved: ' + str(claim['coins']) + ' coins credited' if action == 'approve' else 'rejected'}."
    pending = db.run("select", "SELECT * FROM pix_claims WHERE status='pending' ORDER BY id", [])
    recent = db.run("select", "SELECT * FROM pix_claims WHERE status<>'pending' ORDER BY decided_at DESC LIMIT 30", [])
    for rows in (pending, recent):
        for r in rows:
            r["when"] = time.strftime("%d/%m/%Y %H:%M", time.localtime(r["created_at"]))
    return render(request, "admin/pix_claims.html", {"title": "Pix claims", "pending": pending, "recent": recent, "note": note})



# ---------- Pix through Mercado Pago (automatic) ----------
# The player picks a pack and gets a Pix QR code / copy-and-paste code for that
# exact amount, made by Mercado Pago for this payment. When it is paid, Mercado
# Pago calls the webhook (and the page asks every few seconds as well); either
# way the payment is fetched back from Mercado Pago itself, and only an
# "approved" one for the amount we asked credits the coins -- once (coin_tx is
# unique per method and id). Settings: MERCADOPAGO_ACCESS_TOKEN (APP_USR-...)
# and MERCADOPAGO_WEBHOOK_SECRET (the "assinatura secreta" of the webhook).
import hmac, hashlib, uuid
from datetime import datetime, timedelta, timezone as _tz

MP_PAYMENTS = "https://api.mercadopago.com/v1/payments"
MP_PIX_MINUTES = 30
MP_WEBHOOK_URL = "https://bestserverots.com/donate/mercadopago/webhook/"


def _mp_token():
    return getattr(settings, "MERCADOPAGO_ACCESS_TOKEN", None)


def _ensure_mp_table():
    db.run("execute", """
        CREATE TABLE IF NOT EXISTS mp_pix_payments (
            id BIGINT UNSIGNED PRIMARY KEY,
            account_id INT NOT NULL,
            pack_id VARCHAR(16) NOT NULL,
            coins INT NOT NULL,
            amount_brl DECIMAL(10,2) NOT NULL,
            status VARCHAR(32) NOT NULL,
            created_at INT UNSIGNED NOT NULL,
            credited_at INT UNSIGNED NULL,
            KEY idx_account (account_id)
        )
    """)


def _mp_fetch(payment_id):
    r = requests.get(f"{MP_PAYMENTS}/{int(payment_id)}",
                     headers={"Authorization": f"Bearer {_mp_token()}"}, timeout=15)
    return r.json() if r.ok else None


def _mp_settle(payment_id):
    """Look the payment up at Mercado Pago and credit it if it is paid. Returns its status."""
    _ensure_mp_table()
    row = db.run("select_one", "SELECT account_id, coins, amount_brl, status FROM mp_pix_payments WHERE id=%s",
                 [int(payment_id)])
    if not row:
        return None  # not one of ours
    pay = _mp_fetch(payment_id)
    if not pay:
        return row["status"]
    status = pay.get("status") or row["status"]
    paid_enough = float(pay.get("transaction_amount") or 0) + 0.001 >= float(row["amount_brl"])
    if status == "approved" and paid_enough:
        _credit_coins(int(row["account_id"]), int(row["coins"]), f"mp:{int(payment_id)}", method="pix")
        db.run("execute", "UPDATE mp_pix_payments SET status=%s, credited_at=COALESCE(credited_at,%s) WHERE id=%s",
               [status, int(time.time()), int(payment_id)])
    elif status != row["status"]:
        db.run("execute", "UPDATE mp_pix_payments SET status=%s WHERE id=%s", [status, int(payment_id)])
    return status


@login_required
def mp_pix_create(request):
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")
    if not _mp_token():
        return JsonResponse({"error": "Pix is not available right now."}, status=503)
    try:
        payload = json.loads(request.body.decode())
    except Exception:
        return HttpResponseBadRequest("Bad JSON")
    pack = _pack_by_id(payload.get("pack"))
    acc_id = _ot_account_id(request.user)
    if not pack or not pack.price_brl or not acc_id:
        return JsonResponse({"error": "Unknown pack or account."}, status=400)

    expires = (datetime.now(_tz.utc) + timedelta(minutes=MP_PIX_MINUTES)).astimezone(_tz(timedelta(hours=-3)))
    body = {
        "transaction_amount": float(pack.price_brl),
        "description": f"{pack.coins} Bestserver Retro coins",
        "payment_method_id": "pix",
        "payer": {"email": request.user.email or f"account{acc_id}@bestserverots.com"},
        "external_reference": f"{acc_id}:{pack.id}",
        "notification_url": MP_WEBHOOK_URL,
        "date_of_expiration": expires.isoformat(timespec="milliseconds"),
    }
    r = requests.post(MP_PAYMENTS, json=body, timeout=20, headers={
        "Authorization": f"Bearer {_mp_token()}",
        "X-Idempotency-Key": str(uuid.uuid4()),
    })
    if not r.ok:
        return JsonResponse({"error": "Mercado Pago did not create the Pix charge. Please try again."}, status=502)
    pay = r.json()
    data = (pay.get("point_of_interaction") or {}).get("transaction_data") or {}
    _ensure_mp_table()
    db.run("execute", """
        INSERT INTO mp_pix_payments (id, account_id, pack_id, coins, amount_brl, status, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, [int(pay["id"]), int(acc_id), pack.id, pack.coins, pack.price_brl, pay.get("status", "pending"), int(time.time())])
    return JsonResponse({
        "id": pay["id"],
        "qr_code": data.get("qr_code"),
        "qr_image": data.get("qr_code_base64"),
        "amount": pack.price_brl,
        "coins": pack.coins,
        "minutes": MP_PIX_MINUTES,
    })


@login_required
def mp_pix_status(request):
    """The page asks this every few seconds while the QR code is shown."""
    try:
        pid = int(request.GET.get("id", "0"))
    except ValueError:
        return HttpResponseBadRequest("bad id")
    _ensure_mp_table()
    owner = db.run("scalar", "SELECT account_id FROM mp_pix_payments WHERE id=%s", [pid])
    if not owner or str(owner) != str(_ot_account_id(request.user)):
        raise Http404()
    return JsonResponse({"status": _mp_settle(pid)})


@csrf_exempt
def mp_webhook(request):
    secret = getattr(settings, "MERCADOPAGO_WEBHOOK_SECRET", None)
    if not secret or not _mp_token():
        return HttpResponse(status=503)
    # The id is in the query (?data.id=) or in the JSON body (data.id).
    pid = request.GET.get("data.id") or request.GET.get("id")
    if not pid:
        try:
            pid = str((json.loads(request.body.decode() or "{}").get("data") or {}).get("id") or "")
        except Exception:
            pid = ""
    if not pid.isdigit():
        return HttpResponse(status=200)
    # x-signature: "ts=...,v1=..." -- HMAC-SHA256 of "id:<id>;request-id:<x-request-id>;ts:<ts>;"
    parts = dict(p.strip().split("=", 1) for p in request.headers.get("x-signature", "").split(",") if "=" in p)
    manifest = f"id:{pid};request-id:{request.headers.get('x-request-id', '')};ts:{parts.get('ts', '')};"
    expected = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    if not parts.get("v1") or not hmac.compare_digest(expected, parts["v1"]):
        return HttpResponse(status=401)
    # (and even then nothing is taken from the notice itself: _mp_settle asks Mercado Pago)
    _mp_settle(pid)
    return HttpResponse(status=200)
