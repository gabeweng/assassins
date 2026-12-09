"""Slack identities remain game-scoped when the original admin edits game records."""

import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from game import services as svc
from game.chat import application, delivery, identity, projection, selectors
from game.chat_models import ChatDelivery, ChatLink, ChatLinkCode
from game.models import Assignment, Game, KillReport, Player

TEAM = "TADMINTEST"
HOST = "host:admin-compatibility"


@pytest.fixture
def games(db, settings, monkeypatch):
    settings.CHAT_ENABLED = True
    settings.CHAT_TRANSPORT = "fake"
    settings.SLACK_TEAM_ID = TEAM
    settings.PUBLIC_BASE_URL = "https://assassins.example"
    monkeypatch.setattr(svc.random, "shuffle", lambda players: players.sort(key=lambda p: p.pk))
    host = User.objects.create_user("admin-compatibility")
    first = svc.create_game(host, "First game")
    second = svc.create_game(host, "Second private game")
    players = {name: svc.add_player(first, name, HOST) for name in "abcd"}
    other = {name: svc.add_player(second, name, HOST) for name in ("private-x", "private-y")}
    svc.start_game(first, HOST)
    svc.start_game(second, HOST)
    integration = identity.configure(host, first.pk, enabled=True)
    return SimpleNamespace(
        host=host, first=first, second=second, players=players, other=other, integration=integration
    )


def slash(text):
    return application.dispatch(
        team_id=TEAM,
        user_id="UADMINTEST",
        request_type="slash_commands",
        payload={"command": "/assassins", "text": text},
        operation_key=str(uuid.uuid4()),
    )


def link_player(games):
    code = identity.issue_code(games.host, games.first.pk, games.players["b"].pk)
    slash(f"link {games.first.pk} {code}")
    return ChatLink.objects.get(integration=games.integration, player=games.players["b"])


def test_linked_command_rejects_player_moved_to_another_game_without_epoch_change(games):
    link = link_player(games)
    assert "First game" in slash(f"me {games.first.pk}")["text"]
    Player.objects.filter(pk=link.player_id).update(game=games.second)
    link.player.refresh_from_db()
    assert link.player.session_epoch == link.epoch

    result = slash(f"me {games.first.pk}")
    assert "no longer valid" in result["text"]
    assert games.second.name not in result["text"]
    assert "private-x" not in result["text"] and "private-y" not in result["text"]
    # The existing delivery boundary independently suppresses queued private DMs.
    welcome = ChatDelivery.objects.select_related("integration__game", "link__player").get(
        kind="welcome", link=link
    )
    assert delivery.current_data(welcome) is None


def test_unused_code_cannot_link_a_player_reparented_in_admin(games):
    player = games.players["b"]
    code = identity.issue_code(games.host, games.first.pk, player.pk)
    Player.objects.filter(pk=player.pk).update(game=games.second)
    row = ChatLinkCode.objects.get(digest=identity.digest(code))
    player.refresh_from_db()
    assert row.epoch == player.session_epoch

    result = slash(f"link {games.first.pk} {code}")
    assert "Invalid or expired linking code" in result["text"]
    assert not ChatLink.objects.exists()
    row.refresh_from_db()
    assert row.used_at is None


def test_old_report_button_is_rejected_after_linked_player_is_reparented(games):
    link = link_player(games)
    claim = svc.report_kill(games.players["a"], games.players["b"], timezone.now())
    projection.project_game(games.integration.pk)
    card = ChatDelivery.objects.get(kind="report", link=link, subject_id=claim.pk)
    Player.objects.filter(pk=link.player_id).update(game=games.second)
    with pytest.raises(svc.GameError, match="no longer valid"):
        application.dispatch(
            team_id=TEAM,
            user_id=link.user_id,
            request_type="interactive",
            payload={
                "type": "block_actions",
                "actions": [{"action_id": "assassins_confirm", "value": str(card.action_token)}],
                "container": {},
            },
            operation_key=str(uuid.uuid4()),
        )
    claim.refresh_from_db()
    assert claim.status == KillReport.Status.PENDING
    assert not games.first.events.filter(type="KILL_CONFIRMED").exists()


def test_private_briefing_hides_a_target_from_another_game_after_admin_edit(games):
    link = link_player(games)
    assert "Current target: c" in slash(f"me {games.first.pk}")["text"]
    Assignment.objects.filter(hunter_id=link.player_id, active=True).update(
        target=games.other["private-x"]
    )
    result = slash(f"me {games.first.pk}")
    assert "private-x" not in result["text"]
    assert "No current target" in result["text"]


def test_public_snapshot_hides_a_winner_from_another_game_after_admin_edit(games):
    link_player(games)
    Game.objects.filter(pk=games.first.pk).update(
        status=Game.Status.FINISHED, winner=games.other["private-x"]
    )
    assert selectors.public_snapshot(games.first)["winner"] is None
    result = slash(f"status {games.first.pk}")
    assert "private-x" not in result["text"]


@pytest.mark.parametrize("field", ["killer", "round"])
@pytest.mark.parametrize("action", ["confirm", "dispute"])
def test_cross_game_report_references_are_rejected_only_at_the_slack_boundary(games, field, action):
    link = link_player(games)
    claim = svc.report_kill(games.players["a"], games.players["b"], timezone.now())
    projection.project_game(games.integration.pk)
    invalid = games.other["private-x"] if field == "killer" else games.second.current_round
    KillReport.objects.filter(pk=claim.pk).update(**{field: invalid})
    event_count = games.first.events.count()

    with pytest.raises(svc.GameError, match="needs host review"):
        svc.respond_as_player(games.players["b"], claim.pk, action)
    claim.refresh_from_db()
    assert claim.status == KillReport.Status.PENDING
    assert games.first.events.count() == event_count
    # The asynchronous send path must suppress the same malformed report.
    card = ChatDelivery.objects.select_related("integration__game", "link__player").get(
        kind="report", link=link, subject_id=claim.pk
    )
    assert delivery.current_data(card) is None
