# pages/management/commands/referral_rewards.py
"""Pays the invite-a-friend rewards (see pages/views_register.py).

An invite is paid once the invited account has a character at REFERRAL_LEVEL: the inviter
gets REFERRAL_COINS and the new player REFERRAL_FRIEND_COINS. Not paid (status "same_ip")
when both accounts were ever used from the same connection: that is one person inviting
themselves. Above REFERRAL_MAX_PER_MONTH paid invites in 30 days an inviter's next ones
wait (still "pending") until the window has room again.
"""
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from pages.db import DB
from pages.streamers import has_twitch
from pages.views_store import _credit_coins


class Command(BaseCommand):
    help = "Pay invite-a-friend rewards for invited players who reached the reward level."

    def handle(self, *args, **kwargs):
        db = DB()
        now = int(time.time())
        pending = db.run("select", """
            SELECT s.account_id, s.ip, s.ref_account_id, s.ref_name,
                   (SELECT MAX(p.level) FROM players p WHERE p.account_id = s.account_id AND p.deleted = 0) AS lvl
              FROM account_signups s
             WHERE s.ref_status = 'pending' AND s.ref_account_id IS NOT NULL
        """)
        paid = 0
        for s in pending:
            new_acc, inviter = int(s["account_id"]), int(s["ref_account_id"])
            if int(s["lvl"] or 0) < settings.REFERRAL_LEVEL:
                continue
            if self._same_person(db, new_acc, inviter, s["ip"]):
                db.run("execute", "UPDATE account_signups SET ref_status='same_ip', ref_checked=%s WHERE account_id=%s",
                       [now, new_acc])
                self.stdout.write(f"{new_acc}: invited by {inviter} from the same connection, not paid")
                continue
            # 0 = no limit; inviters with a linked Twitch channel (streamers) have none either
            if settings.REFERRAL_MAX_PER_MONTH and not has_twitch(db, inviter):
                recent = db.run("scalar", "SELECT COUNT(*) FROM account_signups WHERE ref_account_id=%s "
                                          "AND ref_status='rewarded' AND rewarded_at>%s", [inviter, now - 30 * 86400]) or 0
                if recent >= settings.REFERRAL_MAX_PER_MONTH:
                    continue
            # the status changes first, so a second run at the same time cannot pay it twice
            if not db.run("execute", "UPDATE account_signups SET ref_status='rewarded', rewarded_at=%s, ref_checked=%s "
                                     "WHERE account_id=%s AND ref_status='pending'", [now, now, new_acc]):
                continue
            if settings.REFERRAL_COINS:
                _credit_coins(inviter, settings.REFERRAL_COINS, f"referral:{new_acc}:inviter", method="admin")
            if settings.REFERRAL_FRIEND_COINS:
                _credit_coins(new_acc, settings.REFERRAL_FRIEND_COINS, f"referral:{new_acc}:friend", method="admin")
            paid += 1
            self.stdout.write(f"{new_acc}: invited by {inviter} ({s['ref_name']}), paid")
        if paid:
            self.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M')} paid {paid} invite(s)")

    @staticmethod
    def _same_person(db, new_acc, inviter, signup_ip):
        if signup_ip and db.run("scalar", "SELECT 1 FROM account_signups WHERE account_id=%s AND ip=%s",
                                [inviter, signup_ip]):
            return True
        # the sign-up address against the inviter's game logins (the game keeps an IPv4 address
        # as an integer in network byte order read little-endian: a.b.c.d -> d.c.b.a)
        parts = (signup_ip or "").split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            a, b, c, d = (int(p) for p in parts)
            game_ip = (d << 24) | (c << 16) | (b << 8) | a
            if db.run("scalar", "SELECT 1 FROM players WHERE account_id=%s AND lastip=%s LIMIT 1", [inviter, game_ip]):
                return True
        # the game's last-login addresses of both accounts' characters
        return bool(db.run("scalar", """
            SELECT 1 FROM players a JOIN players b ON a.lastip = b.lastip
             WHERE a.account_id = %s AND b.account_id = %s AND a.lastip <> 0 LIMIT 1
        """, [new_acc, inviter]))
