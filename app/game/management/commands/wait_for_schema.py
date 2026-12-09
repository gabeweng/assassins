from django.core.management.base import BaseCommand

from game.chat.runtime import wait_for_schema


class Command(BaseCommand):
    help = "Wait for migrations required by this image; never runs migrations."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=120)

    def handle(self, *args, **options):
        wait_for_schema(timeout=options["timeout"])
