"""Create a demo host and a started demo game, printing each player's link."""

import os

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from game import services as svc

NAMES = ["Ava", "Ben", "Chloe", "Dev", "Ella", "Finn", "Grace", "Hugo"]
RULES = """A kill is a tap on the shoulder with a spoon. Say "got you".
Safe zones: classrooms during class, dining halls, your own room.
Get at least one kill each round or you're out when the round ends."""


class Command(BaseCommand):
    help = "Seed a demo game. Host credentials come from SEED_HOST_USER / SEED_HOST_PASSWORD."

    def add_arguments(self, parser):
        parser.add_argument(
            "--base-url", default=os.environ.get("BASE_URL", "http://localhost:8000")
        )

    def handle(self, *args, base_url, **opts):
        username = os.environ.get("SEED_HOST_USER", "host")
        password = os.environ.get("SEED_HOST_PASSWORD", "host-password")
        host, created = User.objects.get_or_create(
            username=username, defaults={"is_staff": True, "is_superuser": True}
        )
        if created:
            host.set_password(password)
            host.save()
        game = svc.create_game(
            host,
            "Demo game",
            confirm_timeout_min=5,
            round_length_hours=2,
            rules=RULES,
        )
        self.stdout.write(f"Host login: {base_url}/login/  ({username})")
        self.stdout.write(f"Public alive list: {base_url}/g/{game.pk}/")
        self.stdout.write(f"Player login: {base_url}/g/{game.pk}/login  (name, no PIN yet)")
        actor = f"host:{username}"
        for name in NAMES:
            svc.add_player(game, name, actor)
        self.stdout.write(f"Players: {', '.join(NAMES)}")
        svc.start_game(game, actor)
        self.stdout.write(self.style.SUCCESS(f"Started game {game.pk} with {len(NAMES)} players."))
