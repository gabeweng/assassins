import logging
import signal
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import Min
from django.utils import timezone

from game.chat.delivery import DeliveryWorker, FakeTransport
from game.chat.projection import project_all
from game.chat.runtime import (
    configure_worker_database,
    heartbeat,
    validate_configuration,
    wait_for_schema,
)
from game.chat.slack import SlackTransport
from game.chat_models import ChatDelivery, ChatLinkCode, ChatReceipt, ChatThrottle, WorkerHeartbeat

log = logging.getLogger("game.chat.notify")


class Command(BaseCommand):
    help = "Project committed game events and deliver chat messages outside game transactions."

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=float, default=1)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        validate_configuration("notify")
        configure_worker_database()
        wait_for_schema()
        transport = (
            FakeTransport()
            if settings.CHAT_TRANSPORT == "fake"
            else SlackTransport(settings.SLACK_BOT_TOKEN)
        )
        if settings.CHAT_TRANSPORT == "slack":
            transport.verify_team(settings.SLACK_TEAM_ID)
        worker = DeliveryWorker(transport)
        stop = threading.Event()
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.getsignal(signum)
                signal.signal(signum, lambda *_: stop.set())
        last_beat = last_clean = 0.0
        try:
            while not stop.is_set():
                close_old_connections()
                project_all()
                # Bound each loop so signals/heartbeats remain responsive.
                for _ in range(3):
                    if stop.is_set() or not worker.send_one():
                        break
                if time.monotonic() - last_beat >= 20:
                    heartbeat("notify")
                    pending = ChatDelivery.objects.filter(status__in=["pending", "retry", "leased"])
                    oldest = pending.aggregate(value=Min("created_at"))["value"]
                    log.info(
                        "notify_heartbeat",
                        extra={
                            "event": "notify_heartbeat",
                            "pending": pending.count(),
                            "oldest_pending_seconds": int((timezone.now() - oldest).total_seconds())
                            if oldest
                            else 0,
                            "release": settings.RELEASE_ID,
                        },
                    )
                    last_beat = time.monotonic()
                if time.monotonic() - last_clean >= 3600:
                    now = timezone.now()
                    ChatLinkCode.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
                    ChatReceipt.objects.filter(created_at__lt=now - timedelta(days=7)).delete()
                    ChatThrottle.objects.filter(window_at__lt=now - timedelta(days=1)).delete()
                    WorkerHeartbeat.objects.filter(updated_at__lt=now - timedelta(days=7)).delete()
                    # Keep report/message mappings while a game exists; purge_game cascades them.
                    last_clean = time.monotonic()
                if options["once"]:
                    break
                stop.wait(max(0.1, options["loop"]))
        finally:
            try:
                heartbeat("notify", connected=False)
            finally:
                for signum, handler in previous.items():
                    signal.signal(signum, handler)
