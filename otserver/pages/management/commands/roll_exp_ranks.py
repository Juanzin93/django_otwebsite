# pages/management/commands/roll_exp_ranks.py
from datetime import datetime

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import connections, transaction


class Command(BaseCommand):
    help = (
        "Daily experience roll-over (run at midnight): adds dailyExp to weeklyExp/monthlyExp "
        "and zeroes dailyExp, like the server's startup script does. Weekly resets on Monday, "
        "monthly on the 1st."
    )

    def handle(self, *args, **kwargs):
        alias = getattr(settings, "OT_DB_ALIAS", "retrowar")
        today = datetime.now()
        with transaction.atomic(using=alias), connections[alias].cursor() as cur:
            cur.execute("UPDATE players SET weeklyExp = weeklyExp + dailyExp, "
                        "monthlyExp = monthlyExp + dailyExp, dailyExp = 0")
            if today.weekday() == 0:
                cur.execute("UPDATE players SET weeklyExp = 0")
            if today.day == 1:
                cur.execute("UPDATE players SET monthlyExp = 0")
        cache.delete("sidebar_rankings")
        self.stdout.write("experience ranks rolled over")
