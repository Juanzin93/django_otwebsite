# pages/management/commands/crypto_bazaar.py
"""The crypto Char Bazaar's worker (pages/crypto.py). Cron runs it every minute as root.

1. reads the finalized USDC/USDT transfers into the wallet and matches each to its order by the exact
   amount; a transfer that matches nothing waits for staff (/admin/crypto/)
2. a paid order: the character goes to the buyer and the seller's payout (price - fee) is queued
3. pending orders past their time expire (the offer's reservation is freed by bazaar_close)
4. queued payouts are sent, within CRYPTO_MAX_PAYOUT_USD each and CRYPTO_DAILY_PAYOUT_USD a day
   (bigger ones are held for staff)
5. sent payouts are confirmed once final; one not mined after 15 minutes is sent again, same nonce, higher fee
6. the fees above CRYPTO_SWEEP_ABOVE_USD go to CRYPTO_OWNER_ADDRESS (when set)
7. a warning when the wallet's POL (network fees) is low
"""
import fcntl
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from pages import crypto
from pages.db import DB
from pages.views_bazaar import hand_over

LOCK = "/tmp/crypto_bazaar.lock"
MAX_SCAN = 2000  # blocks per run (about an hour of Polygon)


class Command(BaseCommand):
    help = "Match crypto payments to bazaar orders and pay the sellers."

    def log(self, msg):
        self.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}")

    def handle(self, *args, **kwargs):
        if not crypto.enabled():
            return
        lock = open(LOCK, "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one run at a time: payouts use nonces
        except BlockingIOError:
            return
        self.db = DB()
        self.now = int(time.time())
        self.wallet = settings.CRYPTO_WALLET_ADDRESS
        try:
            self.scan()
            self.expire()
            self.send_payouts()
            self.confirm_payouts()
            self.sweep()
            self.check_gas()
        except crypto.RPCError as e:
            self.log(f"network: {e}")

    # 1 + 2 ----------------------------------------------------------------------------------------
    def scan(self):
        fin = crypto.finalized_block()
        last = self.db.run("scalar", "SELECT v FROM crypto_state WHERE k='last_block'")
        start = int(last) + 1 if last else fin - 50
        while start <= fin:
            end = min(fin, start + MAX_SCAN - 1)
            for t in crypto.transfers_to(self.wallet, start, end):
                self.deposit(t)
            self.db.run("execute", "INSERT INTO crypto_state (k, v) VALUES ('last_block', %s) "
                                   "ON DUPLICATE KEY UPDATE v=VALUES(v)", [str(end)])
            start = end + 1

    def deposit(self, t):
        if not t["token"] or not self.db.run("execute", """
                INSERT IGNORE INTO crypto_deposits (tx_hash, log_index, token, from_addr, amount_units, block, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'new', %s)""",
                [t["tx"], t["index"], t["token"], t["from"], t["units"], t["block"], self.now]):
            return  # seen before
        # the order with exactly this amount: pending, or expired but its character still unsold
        order = self.db.run("select_one", """
            SELECT o.* FROM crypto_orders o JOIN bazaar_offers b ON b.id = o.offer_id
             WHERE o.token=%s AND o.amount_units=%s AND o.status IN ('pending','expired')
               AND b.status='active' AND (b.reserved_until < %s OR b.reserved_by = o.buyer_account_id)
             ORDER BY o.id DESC LIMIT 1""", [t["token"], t["units"], self.now])
        if not order:
            self.db.run("execute", "UPDATE crypto_deposits SET status='unmatched' WHERE tx_hash=%s AND log_index=%s",
                        [t["tx"], t["index"]])
            self.log(f"unmatched deposit {crypto.usd(t['units'])} {t['token']} from {t['from']} tx {t['tx']}")
            return
        if not self.db.run("execute", "UPDATE crypto_orders SET status='paid', paid_tx=%s, paid_from=%s, paid_at=%s "
                                      "WHERE id=%s AND status IN ('pending','expired')",
                           [t["tx"], t["from"], self.now, order["id"]]):
            return
        self.db.run("execute", "UPDATE crypto_deposits SET status='matched', order_id=%s WHERE tx_hash=%s AND log_index=%s",
                    [order["id"], t["tx"], t["index"]])
        offer = self.db.run("select_one", "SELECT * FROM bazaar_offers WHERE id=%s", [order["offer_id"]])
        self.db.run("execute", "UPDATE bazaar_offers SET status='sold', current_bidder_account_id=%s, reserved_until=0, "
                               "updated_at=%s, end_time=%s WHERE id=%s",
                    [order["buyer_account_id"], self.now, self.now, order["offer_id"]])
        hand_over(self.db, int(offer["player_id"]), int(order["buyer_account_id"]), True)
        payout = int(order["price_units"]) - int(order["fee_units"])
        self.db.run("execute", "INSERT INTO crypto_payouts (kind, order_id, token, to_addr, amount_units, status, created_at) "
                               "VALUES ('seller', %s, %s, %s, %s, 'queued', %s)",
                    [order["id"], order["token"], order["payout_address"], payout, self.now])
        self.log(f"order {order['id']} paid ({crypto.usd(t['units'])} {order['token']}): {offer['player_name']} -> "
                 f"account {order['buyer_account_id']}, seller gets {crypto.usd(payout)}")

    # 3 --------------------------------------------------------------------------------------------
    def expire(self):
        self.db.run("execute", "UPDATE crypto_orders SET status='expired' WHERE status='pending' AND expires_at < %s",
                    [self.now])

    # 4 --------------------------------------------------------------------------------------------
    def send_payouts(self):
        s = settings
        sent_today = int(self.db.run("scalar", "SELECT COALESCE(SUM(amount_units),0) FROM crypto_payouts WHERE kind<>'sweep' "
                                               "AND status IN ('sent','confirmed') AND sent_at > %s",
                                     [self.now - 86400]) or 0)
        for p in self.db.run("select", "SELECT * FROM crypto_payouts WHERE status IN ('queued','approved') ORDER BY id"):
            amount = int(p["amount_units"])
            # 'approved' = released or queued by staff: no automatic limits
            if p["status"] == "queued" and p["kind"] != "sweep" and (amount > crypto.units(s.CRYPTO_MAX_PAYOUT_USD) or
                                         sent_today + amount > crypto.units(s.CRYPTO_DAILY_PAYOUT_USD)):
                self.db.run("execute", "UPDATE crypto_payouts SET status='held', error=%s WHERE id=%s",
                            ["over the automatic limit: staff must release it", p["id"]])
                self.log(f"payout {p['id']} held for staff ({crypto.usd(amount)} {p['token']})")
                continue
            if crypto.token_balance(p["token"], self.wallet) < amount:
                self.log(f"payout {p['id']}: not enough {p['token']} in the wallet yet")
                continue
            try:
                tx, nonce = crypto.send_token(p["token"], p["to_addr"], amount)
            except crypto.RPCError as e:
                self.db.run("execute", "UPDATE crypto_payouts SET attempts=attempts+1, error=%s WHERE id=%s",
                            [str(e)[:255], p["id"]])
                self.log(f"payout {p['id']} failed to send: {e}")
                continue
            self.db.run("execute", "UPDATE crypto_payouts SET status='sent', tx_hash=%s, nonce=%s, sent_at=%s, "
                                   "attempts=attempts+1, error=NULL WHERE id=%s", [tx, nonce, self.now, p["id"]])
            sent_today += amount if p["kind"] != "sweep" else 0
            self.log(f"payout {p['id']} sent: {crypto.usd(amount)} {p['token']} to {p['to_addr']} tx {tx}")

    # 5 --------------------------------------------------------------------------------------------
    def confirm_payouts(self):
        fin = crypto.finalized_block()
        for p in self.db.run("select", "SELECT * FROM crypto_payouts WHERE status='sent'"):
            r = crypto.receipt(p["tx_hash"])
            if r and r["block"] <= fin:
                status = "confirmed" if r["ok"] else "failed"
                self.db.run("execute", "UPDATE crypto_payouts SET status=%s, confirmed_at=%s WHERE id=%s",
                            [status, self.now, p["id"]])
                if status == "failed":
                    # reverted on chain: nothing was paid, so queue it again
                    self.db.run("execute", "UPDATE crypto_payouts SET status='queued', error='reverted' WHERE id=%s", [p["id"]])
                self.log(f"payout {p['id']} {status}")
            elif not r and self.now - int(p["sent_at"]) > 15 * 60 and int(p["attempts"]) < 5:
                try:
                    tx, _ = crypto.send_token(p["token"], p["to_addr"], int(p["amount_units"]),
                                              nonce=int(p["nonce"]), bump=2)
                    self.db.run("execute", "UPDATE crypto_payouts SET tx_hash=%s, sent_at=%s, attempts=attempts+1 "
                                           "WHERE id=%s", [tx, self.now, p["id"]])
                    self.log(f"payout {p['id']} sent again with a higher fee: {tx}")
                except crypto.RPCError as e:
                    self.log(f"payout {p['id']} re-send failed: {e}")

    # 6 --------------------------------------------------------------------------------------------
    def sweep(self):
        owner = settings.CRYPTO_OWNER_ADDRESS
        if not owner or not crypto.ADDRESS_RE.match(owner):
            return
        for token in crypto.TOKENS:
            owed = int(self.db.run("scalar", "SELECT COALESCE(SUM(amount_units),0) FROM crypto_payouts WHERE token=%s "
                                             "AND status IN ('queued','approved','held','sent')", [token]) or 0)
            owed += int(self.db.run("scalar", "SELECT COALESCE(SUM(amount_units),0) FROM crypto_deposits WHERE token=%s "
                                              "AND status='unmatched'", [token]) or 0)
            spare = crypto.token_balance(token, self.wallet) - owed - crypto.units(settings.CRYPTO_KEEP_USD)
            if spare >= crypto.units(settings.CRYPTO_SWEEP_ABOVE_USD) and not self.db.run(
                    "scalar", "SELECT 1 FROM crypto_payouts WHERE kind='sweep' AND token=%s AND status IN ('queued','sent')",
                    [token]):
                self.db.run("execute", "INSERT INTO crypto_payouts (kind, token, to_addr, amount_units, status, created_at) "
                                       "VALUES ('sweep', %s, %s, %s, 'queued', %s)", [token, owner, spare, self.now])
                self.log(f"fees: {crypto.usd(spare)} {token} queued to the owner")

    # 7 --------------------------------------------------------------------------------------------
    def check_gas(self):
        pol = crypto.gas_balance(self.wallet) / 10 ** 18
        self.db.run("execute", "INSERT INTO crypto_state (k, v) VALUES ('pol', %s) ON DUPLICATE KEY UPDATE v=VALUES(v)",
                    [f"{pol:.4f}"])
        if pol < settings.CRYPTO_MIN_POL and self.now % 3600 < 60:
            self.log(f"WARNING: only {pol:.4f} POL left for network fees")
