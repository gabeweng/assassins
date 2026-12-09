"""Regression gates for the original web game and existing database upgrades."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.utils import timezone
from freezegun import freeze_time

from game import services as svc
from game.chat import projection
from game.chat_models import ChatIntegration
from game.models import Assignment, Game, GameEvent, KillReport, Player, Round

HOST = "host:legacy-host"


@pytest.fixture
def legacy_game(db):
    host = User.objects.create_user("legacy-host", password="host-password")
    game = svc.create_game(host, "Compatibility game")
    for name in ("a", "b", "c", "d"):
        svc.add_player(game, name, HOST)
    svc.start_game(game, HOST)
    return host, game


def test_tick_skips_optional_reminders_when_disabled(db, settings, monkeypatch):
    settings.CHAT_ENABLED = False
    calls = []
    monkeypatch.setattr(projection, "schedule_reminders", lambda: calls.append("chat"))
    monkeypatch.setattr(svc, "run_due_jobs", lambda: calls.append("game") or {"auto_confirmed": 0})
    call_command("tick")
    assert calls == ["game"]


def test_reminder_failure_does_not_interrupt_game_timer(legacy_game, settings, monkeypatch, caplog):
    settings.CHAT_ENABLED = True
    _, game = legacy_game
    hunter = game.players.first()
    victim = svc.current_target(hunter)
    report = svc.report_kill(hunter, victim, timezone.now())

    def broken_scheduler():
        raise RuntimeError("simulated optional chat failure")

    monkeypatch.setattr(projection, "schedule_reminders", broken_scheduler)
    with freeze_time(report.reported_at + timedelta(minutes=game.confirm_timeout_min + 1)):
        call_command("tick")
    report.refresh_from_db()
    victim.refresh_from_db()
    assert report.status == KillReport.Status.CONFIRMED
    assert victim.status == Player.Status.DEAD
    assert "chat_reminder_failed" in caplog.text
    # The next timer run must still succeed, with or without the chat failure.
    monkeypatch.setattr(projection, "schedule_reminders", lambda: 0)
    call_command("tick")
    assert svc.kill_counts(game) == {hunter.pk: 1}


@pytest.mark.parametrize("enabled", [False, True])
def test_host_game_ui_respects_optional_integration(legacy_game, settings, enabled):
    settings.CHAT_ENABLED = enabled
    host, game = legacy_game
    client = Client()
    client.force_login(host)
    response = client.get(f"/host/games/{game.pk}/")
    assert response.status_code == 200
    assert (f'href="/host/games/{game.pk}/slack/"'.encode() in response.content) == enabled


@pytest.mark.django_db(transaction=True)
def test_upgrade_from_original_schema_preserves_game_records_and_login(settings):
    """Migrate a disposable test DB from 0004 to the additive chat migration."""
    settings.CHAT_ENABLED = False
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    original = ("game", "0004_rounds")
    try:
        executor.migrate([original])
        # The original domain tables and columns are unchanged. Exercise the game
        # services against the old schema before adding any chat tables.
        host = User.objects.create_user("upgrade-host", password="host-password")
        game = svc.create_game(host, "Pre-upgrade game")
        for name in ("a", "b", "c", "d"):
            svc.add_player(game, name, HOST)
        svc.start_game(game, HOST)
        hunter = game.players.first()
        victim = svc.current_target(hunter)
        svc.set_pin(victim, "4821", HOST)
        report = svc.report_kill(hunter, victim, timezone.now())
        player_client = Client()
        login = player_client.post(
            f"/g/{game.pk}/login", {"name": victim.display_name, "pin": "4821"}
        )
        assert login.status_code == 302
        assert login.url == f"/g/{game.pk}/me/"
        host_client = Client()
        host_client.force_login(host)

        models = (Game, Player, Round, Assignment, KillReport, GameEvent)

        def snapshot():
            return {model.__name__: list(model.objects.order_by("pk").values()) for model in models}

        before = snapshot()
        MigrationExecutor(connection).migrate(latest)
        assert snapshot() == before
        assert not ChatIntegration.objects.exists()
        assert player_client.get(f"/g/{game.pk}/me/").status_code == 200
        assert host_client.get(f"/host/games/{game.pk}/").status_code == 200
        assert Client().get(f"/g/{game.pk}/").status_code == 200

        # Existing sessions can still resolve the pre-upgrade report normally.
        response = player_client.post(f"/g/{game.pk}/me/kills/{report.pk}/confirm")
        assert response.status_code == 302
        report.refresh_from_db()
        victim.refresh_from_db()
        assert report.status == KillReport.Status.CONFIRMED
        assert victim.status == Player.Status.DEAD
        host_client.post(f"/host/games/{game.pk}/reverse", {"report": report.pk})
        victim.refresh_from_db()
        assert victim.status == Player.Status.ALIVE
        assert not ChatIntegration.objects.exists()
    finally:
        # Restore the latest schema even if an assertion fails so other tests
        # and pytest-django's database cleanup see the expected tables.
        MigrationExecutor(connection).migrate(latest)
