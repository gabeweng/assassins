"""Periodic job, run as `tick --loop 60` (an ECS service on AWS, a Compose service locally).

Idempotent, and guarded by a Postgres advisory lock so overlapping runs skip.
"""

import logging
import time

from django.core.management.base import BaseCommand
from django.db import connection

from game import services as svc

log = logging.getLogger("game.tick")
LOCK_KEY = 1912_0001


class Command(BaseCommand):
    help = "Run periodic game maintenance (auto-confirm expired kill reports)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--loop", type=int, default=0, help="Repeat every N seconds (local dev)."
        )

    def handle(self, *args, loop=0, **opts):
        while True:
            self.run_once()
            if not loop:
                return
            time.sleep(loop)

    def run_once(self):
        start = time.monotonic()
        with connection.cursor() as c:
            c.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_KEY])
            if not c.fetchone()[0]:
                log.info("tick_skipped", extra={"event": "tick_skipped", "reason": "locked"})
                return
            try:
                confirmed = svc.auto_confirm_expired()
            finally:
                c.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
        log.info(
            "tick_done",
            extra={
                "event": "tick_done",
                "auto_confirmed": confirmed,
                "duration_ms": round((time.monotonic() - start) * 1000),
            },
        )
