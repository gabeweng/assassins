"""Supervised Socket Mode process; no public callback route or web-server thread."""

import logging
import signal
import threading
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, connections
from slack_sdk.socket_mode import SocketModeClient

from game.chat.slack import (
    SlackTransport,
    SocketAdapter,
    TransportError,
    make_web_client,
    quiet_sdk_logger,
)

log = logging.getLogger("game.slack")


class Command(BaseCommand):
    help = "Run the Slack Socket Mode listener; consumes only explicit commands and buttons."

    def handle(self, *args, **options):
        from game.chat.application import dispatch
        from game.chat.runtime import (
            configure_worker_database,
            heartbeat,
            validate_configuration,
            wait_for_schema,
        )

        if not settings.CHAT_ENABLED:
            self.stdout.write("Slack integration is disabled.")
            return
        if settings.CHAT_TRANSPORT != "slack":
            raise CommandError("slack_listener requires CHAT_TRANSPORT=slack.")
        validate_configuration("slack")
        configure_worker_database()
        wait_for_schema(timeout=120)

        stop = threading.Event()
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.getsignal(signum)
                signal.signal(signum, lambda _signum, _frame: stop.set())

        client = None
        try:
            web = make_web_client(settings.SLACK_BOT_TOKEN)
            SlackTransport(client=web).verify_team(settings.SLACK_TEAM_ID)
            client = SocketModeClient(
                app_token=settings.SLACK_APP_TOKEN,
                web_client=web,
                logger=quiet_sdk_logger(),
                concurrency=8,
                trace_enabled=False,
                all_message_trace_enabled=False,
                ping_pong_trace_enabled=False,
            )
            client.socket_mode_request_listeners.append(
                SocketAdapter(
                    dispatch,
                    team_id=settings.SLACK_TEAM_ID,
                    app_id=settings.SLACK_APP_ID,
                )
            )
            client.connect()
            log.info("slack_connected", extra={"event": "slack_connected"})
            disconnected_since = None
            last_heartbeat = 0
            while not stop.is_set():
                now = time.monotonic()
                connected = client.is_connected()
                if now - last_heartbeat >= 15:
                    close_old_connections()
                    heartbeat("slack", settings.RELEASE_ID, connected=connected)
                    last_heartbeat = now
                if connected:
                    disconnected_since = None
                elif disconnected_since is None:
                    disconnected_since = now
                elif now - disconnected_since >= 120:
                    raise CommandError("Slack connection did not recover within 120 seconds.")
                stop.wait(2)
        except TransportError as exc:
            raise CommandError(f"Slack startup failed: {exc.code}.") from None
        except CommandError:
            raise
        except Exception:
            # SDK errors can include credentials or request URLs; deliberately omit their text.
            raise CommandError(
                "Slack listener failed. Check configuration and outbound access."
            ) from None
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    log.error("slack_shutdown_failed", extra={"event": "slack_shutdown_failed"})
            connections.close_all()
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            log.info("slack_stopped", extra={"event": "slack_stopped"})
