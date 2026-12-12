# pages/management/commands/bazaar_close.py
from django.core.management.base import BaseCommand
import time as _time_mod
from time import time
from pages.db import DB
from pages.views_bazaar import hand_over
from django.conf import settings


FEE_BPS = getattr(settings, "BAZAAR_FEE_BPS", 100)
FEE_ACCT = getattr(settings, "BAZAAR_FEE_ACCOUNT_ID", 1)

class Command(BaseCommand):
    help = "Close ended bazaar auctions (settle coins or release holds)."

    def handle(self, *args, **kwargs):
        db = DB()
        now = int(time())
        from pages.views_p2p import run_timers
        run_timers(db, self.stdout)  # unpaid reservations expire, unanswered payments go to staff
        ended = db.run("select",
            "SELECT * FROM bazaar_offers WHERE status='active' AND end_time<=%s AND reserved_until<%s", [now, now])
        closed = 0

        for o in ended:
            active = db.hold_get_active(o["id"])
            if o["current_bidder_account_id"] and active:
                # sold -> settle to seller
                db.hold_settle_to_seller(active["id"], int(o["seller_account_id"]),
                                         fee_bps=FEE_BPS, fee_account_id=FEE_ACCT)
                db.run("execute",
                    "UPDATE bazaar_offers SET status='sold', updated_at=%s WHERE id=%s",
                    [now, o["id"]])
                # and the character to its buyer (it used to stay with the seller)
                hand_over(db, int(o["player_id"]), int(o["current_bidder_account_id"]), True)
            else:
                # no winning bidder -> release any hold and mark expired
                if active:
                    db.hold_release(active["id"])
                db.run("execute",
                    "UPDATE bazaar_offers SET status='expired', updated_at=%s WHERE id=%s",
                    [now, o["id"]])
                hand_over(db, int(o["player_id"]), int(o["seller_account_id"]), False)
                if o.get("currency") == "p2p" and int(o.get("fee_coins") or 0):
                    db.wallet_delta(int(o["seller_account_id"]), int(o["fee_coins"]), "refund", ref=f"offer:{o['id']}")
            closed += 1

        # a buyer who never paid: the offer is free again
        db.run("execute", "UPDATE bazaar_offers SET reserved_until=0, reserved_by=0 "
                          "WHERE reserved_until>0 AND reserved_until<%s", [now])
        from pages.views_market import refresh_seller_tokens
        refresh_seller_tokens(db, self.stdout)
        if closed:
            self.stdout.write(f"{_time_mod.strftime('%Y-%m-%d %H:%M')} closed {closed} offer(s).")