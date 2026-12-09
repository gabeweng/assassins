from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from game.chat.runtime import healthy


class Command(BaseCommand):
    help = "Check this container's bot heartbeat and release, not another task's heartbeat."

    def add_arguments(self, parser):
        parser.add_argument("--role", choices=["slack", "notify"], required=True)
        parser.add_argument("--max-age", type=int, default=90)

    def handle(self, *args, **options):
        try:
            ok = healthy(options["role"], options["max_age"])
        except DatabaseError:
            ok = False
        if not ok:
            raise CommandError("Bot process heartbeat is missing, disconnected, or stale.")
