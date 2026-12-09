"""Process readiness and heartbeat helpers; no provider secrets are logged."""

import logging
import os
import re
import socket
import time
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import CommandError
from django.db import DatabaseError, close_old_connections, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from game.chat_models import WorkerHeartbeat

log = logging.getLogger("game.chat.runtime")


def instance_id():
    return os.environ.get("HOSTNAME", socket.gethostname())[:128]


def configure_worker_database():
    """Bound bot connection attempts without changing the web/timer DB defaults.

    Called only by the two standalone bot commands, before starting their work
    or listener threads. Each Django thread inherits the alias configuration.
    This connection timeout is not an end-to-end Slack acknowledgement guarantee.
    """
    database = connections.settings["default"]
    database["OPTIONS"] = {**database.get("OPTIONS", {}), "connect_timeout": 2}


def validate_configuration(role):
    if not settings.CHAT_ENABLED:
        raise CommandError("Chat is disabled. Set CHAT_ENABLED=1 for the bot roles.")
    if settings.CHAT_TRANSPORT not in {"fake", "slack"}:
        raise CommandError("CHAT_TRANSPORT must be fake or slack.")
    if not re.fullmatch(r"T[A-Z0-9]+", settings.SLACK_TEAM_ID):
        raise CommandError("Set SLACK_TEAM_ID to the installed workspace ID.")
    origin = urlsplit(settings.PUBLIC_BASE_URL)
    if (
        origin.scheme not in {"http", "https"}
        or not origin.hostname
        or origin.username
        or origin.password
        or origin.query
        or origin.fragment
        or origin.path not in {"", "/"}
    ):
        raise CommandError("PUBLIC_BASE_URL must be an http(s) origin without credentials.")
    if settings.CHAT_TRANSPORT == "slack":
        if not re.fullmatch(r"A[A-Z0-9]+", settings.SLACK_APP_ID):
            raise CommandError("Set SLACK_APP_ID to the installed app ID.")
        if not settings.SLACK_BOT_TOKEN.startswith("xoxb-"):
            raise CommandError("Set the bot token for this bot role.")
        if role == "slack" and not settings.SLACK_APP_TOKEN.startswith("xapp-"):
            raise CommandError("Set the app-level Socket Mode token for the listener.")
    elif role == "slack":
        raise CommandError("The live listener requires CHAT_TRANSPORT=slack.")


def wait_for_schema(timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        try:
            close_old_connections()
            executor = MigrationExecutor(connection)
            if not executor.migration_plan(executor.loader.graph.leaf_nodes()):
                return
        except DatabaseError:
            connection.close()
        if time.monotonic() >= deadline:
            raise CommandError("Required database migrations are not ready; check web startup.")
        log.info("chat_schema_wait", extra={"event": "chat_schema_wait"})
        time.sleep(min(2, max(0, deadline - time.monotonic())))


def heartbeat(role, release=None, connected=True):
    WorkerHeartbeat.objects.update_or_create(
        role=role,
        instance=instance_id(),
        defaults={
            "release": release or settings.RELEASE_ID,
            "connected": connected,
            "updated_at": timezone.now(),
        },
    )


def healthy(role, max_age=90):
    return WorkerHeartbeat.objects.filter(
        role=role,
        instance=instance_id(),
        release=settings.RELEASE_ID,
        connected=True,
        updated_at__gte=timezone.now() - timedelta(seconds=max_age),
    ).exists()


def bound_transaction():
    """Must be called inside atomic(). Limits are LOCAL and cannot leak to another request."""
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '300ms'")
        cursor.execute("SET LOCAL statement_timeout = '700ms'")
