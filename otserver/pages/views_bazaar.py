# pages/views_bazaar.py
import json
from time import time
from math import ceil
from django.http import JsonResponse, Http404, HttpResponseBadRequest
from django.shortcuts import render, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from django.conf import settings
from .snapshots import _character_snapshot
from .db import DB
from .views import _get_acc_id_from_user, _is_player_online


db = DB()

def _now() -> int:
    return int(time())

def bazaar_list(request):
    # filters
    q = request.GET.copy()
    voc = q.get("vocation", "all")
    minlvl = max(1, int(q.get("minlvl", "1") or 1))
    maxlvl = max(minlvl, int(q.get("maxlvl", "999") or 999))
    order = q.get("order", "ending")  # ending|level|price

    where = ["status='active'", "level BETWEEN %s AND %s"]
    args = [minlvl, maxlvl]
    if voc != "all":
        where.append("vocation=%s")
        args.append(int(voc))

    order_sql = {
        "ending": "end_time ASC",
        "level":  "level DESC, end_time ASC",
        "price":  "COALESCE(current_bid, min_bid) ASC, end_time ASC",
    }.get(order, "end_time ASC")

    base = f"""
      SELECT id, player_id, player_name, level, vocation, sex,
             looktype, lookhead, lookbody, looklegs, lookfeet,
             min_bid, buyout, current_bid, end_time, currency, price_brl, price_usd, p2p_price, p2p_currency
        FROM bazaar_offers
       WHERE {" AND ".join(where)}
    """
    page = int(q.get("page", "1") or 1)
    rows, meta = db.run("paginate", base, args, order_by=order_sql, page=page, per_page=20)

    return render(request, "pages/bazaar_list.html", {
        "offers": rows,
        "page_meta": meta,
        "selected": {"vocation": voc, "minlvl": minlvl, "maxlvl": maxlvl, "order": order},
        "querystring": "&".join([f"{k}={v}" for k, v in q.items() if k != "page"]),
    })

def bazaar_offer(request, offer_id: int):
    offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s", [offer_id])
    if not offer:
        raise Http404("Offer not found")

    # bids
    bids = db.run("select",
        "SELECT bidder_account_id, amount, created_at FROM bazaar_bids WHERE offer_id=%s ORDER BY amount DESC, id DESC",
        [offer_id]
    )

    def _parse_list(raw):
        try:
            data = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            data = []
        return data if isinstance(data, list) else []

    from .views_market import enabled as _mp_enabled
    return render(request, "pages/bazaar_offer.html", {
        "o": offer,
        "mp_enabled": _mp_enabled(),
        "p2p": __import__("pages.views_p2p", fromlist=["x"]).offer_context(offer) if offer.get("currency") == "p2p" else None,
        "crypto_enabled": __import__("pages.crypto", fromlist=["x"]).enabled(),
        "bids": bids,
        "now": _now(),
        "inventory": _parse_list(offer.get("inventory_json")),
        "depot": _parse_list(offer.get("depot_json")),
    })

FEE_BPS = getattr(settings, "BAZAAR_FEE_BPS", 100)  # 100 = 1%
FEE_ACCT = getattr(settings, "BAZAAR_FEE_ACCOUNT_ID", 1)
# A character for sale lives on this account (nobody can log in to it) until
# its auction ends -- the same one the game's !sellchar uses
# (/home/retrowar/data/lib/custom/char_market.lua).
MARKET_ACCOUNT = 999800000
NAME_CHANGE_STORAGE = 73734  # a free name change at the buyer's first login (login.lua)


def hand_over(db, player_id: int, account_id: int, sold: bool) -> None:
    """The character to its new (or, unsold, its old) account."""
    db.run("execute", "UPDATE players SET account_id=%s WHERE id=%s", [account_id, player_id])
    db.run("execute", "DELETE FROM bazaar_locks WHERE player_id=%s", [player_id])
    if sold:
        db.run("execute",
               "INSERT INTO player_storage (player_id, `key`, value) VALUES (%s,%s,1) "
               "ON DUPLICATE KEY UPDATE value=1", [player_id, NAME_CHANGE_STORAGE])

@login_required
@require_POST
def bazaar_bid(request, offer_id: int):
    action = request.POST.get("action", "bid")  # 'bid' or 'buyout'
    try:
        amount = int(request.POST.get("amount", "0") or 0)
    except ValueError:
        return HttpResponseBadRequest("Bad amount.")

    offer = db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s AND status='active'", [offer_id])
    if not offer:
        raise Http404("Offer not found")

    if offer.get("currency") in ("brl", "crypto", "p2p"):
        return HttpResponseBadRequest("This character has a fixed price: buy it on its page.")
    now = _now()
    if now >= offer["end_time"]:
        return HttpResponseBadRequest("Auction ended.")

    bidder_acc = _get_acc_id_from_user(request.user)
    if not bidder_acc:
        return HttpResponseBadRequest("No linked OT account.")

    # BUYOUT path
    if action == "buyout":
        if not offer["buyout"]:
            return HttpResponseBadRequest("Buyout not available.")
        # you must have >= buyout coins
        try:
            with db.atomic():
                # release previous hold if any
                active = db.hold_get_active(offer_id)
                if active:
                    db.hold_release(active["id"])
                # create hold for full buyout
                hid = db.hold_create(offer_id, bidder_acc, int(offer["buyout"]))
                # settle immediately to seller (fee applied)
                db.hold_settle_to_seller(hid, int(offer["seller_account_id"]), fee_bps=FEE_BPS, fee_account_id=FEE_ACCT)
                # finalize offer, and the character to its buyer
                db.run("execute",
                    "UPDATE bazaar_offers SET status='sold', current_bid=%s, current_bidder_account_id=%s, updated_at=%s, end_time=%s WHERE id=%s",
                    [offer["buyout"], bidder_acc, now, now, offer_id])
                hand_over(db, int(offer["player_id"]), bidder_acc, True)
        except ValueError as e:
            return HttpResponseBadRequest(str(e))
        return redirect("bazaar_offer", offer_id=offer_id)

    # BID path
    if bidder_acc == int(offer["seller_account_id"]):
        return HttpResponseBadRequest("You can't bid on your own character.")
    min_allowed = max(offer["min_bid"], (offer["current_bid"] or 0) + 1)
    if amount < min_allowed:
        return HttpResponseBadRequest(f"Bid must be ≥ {min_allowed} coins")

    try:
        with db.atomic():
            # release previous hold (previous highest bidder)
            active = db.hold_get_active(offer_id)
            if active:
                db.hold_release(active["id"])

            # place new bid & hold bidder's coins
            hid = db.hold_create(offer_id, bidder_acc, amount)
            db.run("execute",
                   "INSERT INTO bazaar_bids (offer_id, bidder_account_id, amount, created_at) VALUES (%s,%s,%s,%s)",
                   [offer_id, bidder_acc, amount, now])
            db.run("execute",
                   "UPDATE bazaar_offers SET current_bid=%s, current_bidder_account_id=%s, updated_at=%s WHERE id=%s",
                   [amount, bidder_acc, now, offer_id])
    except ValueError as e:
        return HttpResponseBadRequest(str(e))

    return redirect("bazaar_offer", offer_id=offer_id)

@login_required
def bazaar_sell(request):
    acc_id = _get_acc_id_from_user(request.user)
    if not acc_id:
        return HttpResponseBadRequest("Your web account is not linked to an OT account.")

    if request.method == "POST":
        print("POST keys:", list(request.POST.keys()))
        def parse_int(name, *, required=False, default=None, minv=None, maxv=None):
            raw = request.POST.get(name, "")
            if raw == "":
                if required:
                    raise ValueError(f"Missing {name}")
                return default
            try:
                val = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"Invalid {name}")
            if minv is not None and val < minv: val = minv
            if maxv is not None and val > maxv: val = maxv
            return val

        try:
            pid     = parse_int("player_id", required=True)
            currency = request.POST.get("currency") if request.POST.get("currency") in ("brl", "crypto", "p2p") else "coins"
            price_brl = price_usd = payout_address = p2p = None
            if currency == "p2p":
                if not settings.P2P_ENABLED:
                    raise ValueError("Characters are sold for coins only.")
                from .views_p2p import parse_listing
                p2p, err = parse_listing(request.POST)
                if err:
                    raise ValueError(err)
                have = db.wallet_balance(int(acc_id))
                if have < p2p["fee"]:
                    raise ValueError(f"Selling for direct payment costs {p2p['fee']} coins (our fee, returned if it does not sell). You have {have}.")
                min_bid, buyout = 0, 0
            elif currency == "crypto":
                from decimal import Decimal, InvalidOperation
                from . import crypto as _crypto
                if not _crypto.enabled():
                    raise ValueError("Selling for crypto is not switched on.")
                if request.POST.get("adult_crypto") != "1":
                    raise ValueError("You must confirm you are 18 or older and that the wallet is yours.")
                try:
                    price_usd = Decimal(request.POST.get("price_usd") or "0").quantize(Decimal("0.01"))
                except InvalidOperation:
                    raise ValueError("Invalid price")
                if price_usd < Decimal(str(settings.CRYPTO_MIN_PRICE_USD)):
                    raise ValueError(f"The minimum price is US$ {settings.CRYPTO_MIN_PRICE_USD:.2f}")
                payout_address = (request.POST.get("payout_address") or "").strip()
                if not _crypto.ADDRESS_RE.match(payout_address):
                    raise ValueError("That is not a valid Polygon wallet address (0x followed by 40 characters).")
                min_bid, buyout = 0, 0
            elif currency == "brl":
                from decimal import Decimal, InvalidOperation
                from .views_market import enabled as _mp_enabled, seller as _mp_seller
                if not _mp_enabled() or not _mp_seller(db, int(acc_id)):
                    raise ValueError("Connect your Mercado Pago first.")
                if request.POST.get("adult") != "1":
                    raise ValueError("You must confirm you are 18 or older to sell for reais.")
                try:
                    price_brl = Decimal(request.POST.get("price_brl") or "0").quantize(Decimal("0.01"))
                except InvalidOperation:
                    raise ValueError("Invalid price")
                if price_brl < Decimal(str(settings.MP_BAZAAR_MIN_PRICE_BRL)):
                    raise ValueError(f"The minimum price is R$ {settings.MP_BAZAAR_MIN_PRICE_BRL:.2f}")
                min_bid, buyout = 0, 0
            else:
                min_bid = parse_int("min_bid",  required=True, minv=1)
                buyout  = parse_int("buyout",   required=False, default=0, minv=0)
            hours   = parse_int("hours",    required=False, default=24, minv=1, maxv=168)
        except ValueError as e:
            return HttpResponseBadRequest(str(e))

        # verify ownership + offline
        owner = db.run("scalar", "SELECT account_id FROM players WHERE id=%s", [pid])
        if not owner or int(owner) != int(acc_id):
            return HttpResponseBadRequest("Not your character.")
        if _is_player_online(pid):
            return HttpResponseBadRequest("Character must be offline.")
        if db.run("scalar", "SELECT COUNT(*) FROM char_market WHERE char_id=%s", [pid]) or \
           db.run("scalar", "SELECT COUNT(*) FROM bazaar_offers WHERE player_id=%s AND status='active'", [pid]):
            return HttpResponseBadRequest("That character is already for sale.")

        # snapshot & base data
        p = db.run("select_one", "SELECT * FROM players WHERE id=%s", [pid])
        if not p:
            return HttpResponseBadRequest("Character not found.")
        snap = _character_snapshot(pid)
        now  = _now()
        end  = now + hours * 3600

        db.run("execute", """
          INSERT INTO bazaar_offers
          (player_id, player_name, seller_account_id, status,
           start_time, end_time, min_bid, buyout, current_bid,
           level, vocation, sex, looktype, lookhead, lookbody, looklegs, lookfeet,
           equipment_json, inventory_json, depot_json, comment, created_at, updated_at, currency, price_brl, price_usd, payout_address)
          VALUES
          (%s,%s,%s,'active',%s,%s,%s,%s,NULL,
           %s,%s,%s,%s,%s,%s,%s,%s,
           %s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, [
           p["id"], p["name"], acc_id, now, end, min_bid, (buyout or None),
           p["level"], p["vocation"], p["sex"], p["looktype"], p["lookhead"], p["lookbody"], p["looklegs"], p["lookfeet"],
           db.json(snap["equipment"]), db.json(snap["inventory"]), db.json(snap["depot"]),
           (request.POST.get("comment") or "").strip(), now, now, currency, price_brl, price_usd, payout_address
        ])
        if currency == "p2p":
            import json as _json
            oid = db.run("scalar", "SELECT id FROM bazaar_offers WHERE player_id=%s AND status='active' ORDER BY id DESC LIMIT 1", [pid])
            db.wallet_delta(int(acc_id), -int(p2p["fee"]), "fee", ref=f"offer:{oid}")
            db.run("execute", "UPDATE bazaar_offers SET p2p_price=%s, p2p_currency=%s, p2p_methods=%s, p2p_contact=%s, "
                              "fee_coins=%s WHERE id=%s", [p2p["price"], p2p["currency"], _json.dumps(p2p["methods"]),
                                                     _json.dumps(p2p["contact"]), p2p["fee"], oid])
        # Off the seller's account until the auction ends (bazaar_close hands it
        # over): it used to stay there, playable -- and empty-able -- meanwhile.
        db.run("execute", "UPDATE players SET account_id=%s WHERE id=%s", [MARKET_ACCOUNT, pid])
        db.run("execute",
               "INSERT INTO bazaar_locks (player_id, locked_by_account, locked_at) VALUES (%s,%s,%s) "
               "ON DUPLICATE KEY UPDATE locked_by_account=VALUES(locked_by_account), locked_at=VALUES(locked_at)",
               [pid, acc_id, now])

        return redirect("bazaar_list")

    # GET: show seller’s characters (must include id for the form)
    chars = db.run(
        "select",
        "SELECT id, name, level, vocation FROM players WHERE account_id=%s ORDER BY name ASC",
        [_get_acc_id_from_user(request.user)] if acc_id else [-1]
    )
    from .views_market import enabled as _mp_enabled, seller as _mp_seller
    return render(request, "pages/bazaar_sell.html", {
        "chars": chars,
        "mp_enabled": _mp_enabled(),
        "mp_connected": bool(acc_id and _mp_seller(db, int(acc_id))),
        "fee_percent": settings.MP_BAZAAR_FEE_PERCENT,
        "min_fee": f"{settings.MP_BAZAAR_MIN_FEE_BRL:.2f}",
        "min_brl": f"{settings.MP_BAZAAR_MIN_PRICE_BRL:.2f}",
        "crypto_enabled": __import__("pages.crypto", fromlist=["x"]).enabled(),
        "crypto_fee": settings.CRYPTO_FEE_PERCENT,
        "crypto_min_fee": f"{settings.CRYPTO_MIN_FEE_USD:.2f}",
        "crypto_min": f"{settings.CRYPTO_MIN_PRICE_USD:.2f}",
        "p2p_enabled": settings.P2P_ENABLED,
        "bazaar_fee": f"{settings.BAZAAR_FEE_BPS / 100:g}",
        "p2p_methods": __import__("pages.views_p2p", fromlist=["x"]).METHODS,
        "p2p_contacts": __import__("pages.views_p2p", fromlist=["x"]).CONTACTS,
        "p2p_fee": settings.P2P_FEE_PERCENT,
        "p2p_min_fee": settings.P2P_MIN_FEE_COINS,
    })