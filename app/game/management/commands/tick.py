"""Periodic job, run as `tick --loop 60` (an ECS service on AWS, a Compose service locally).

Idempotent, and guarded by a Postgres advisory lock so overlapping runs skip.
"""

import logging
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection

from game import services as svc

log = logging.getLogger("game.tick")
LOCK_KEY = 1912_0001


class Command(BaseCommand):
    help = "Run periodic game jobs: auto-confirm stale kill reports, end overdue rounds."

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
                done = svc.run_due_jobs()
                if settings.CHAT_ENABLED:
                    # Reminder scheduling is optional. Never turn a chat-specific
                    # error into a failure of the existing game timer.
                    try:
                        from game.chat.projection import schedule_reminders

                        done["chat_reminders_considered"] = schedule_reminders()
                    except Exception as exc:
                        log.error(
                            "chat_reminder_failed",
                            extra={
                                "event": "chat_reminder_failed",
                                "error_type": type(exc).__name__,
                            },
                        )
            finally:
                c.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
        log.info(
            "tick_done",
            extra={
                "event": "tick_done",
                **done,
                "duration_ms": round((time.monotonic() - start) * 1000),
            },
        )
