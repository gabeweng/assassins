"""Preserve original web adjudication while guarding stale Slack report actions."""

from datetime import UTC, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from freezegun import freeze_time

from game import services as svc
from game.models import Game, KillReport, Player

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HOST = "host:h"
K = KillReport.Status
S = Player.Status


@pytest.fixture
def scenario(db, monkeypatch):
    monkeypatch.setattr(svc.random, "shuffle", lambda players: players.sort(key=lambda p: p.pk))
    with freeze_time(T0):
        host = User.objects.create_user("h", password="host-password")
        game = svc.create_game(host, "Report compatibility")
        players = {name: svc.add_player(game, name, HOST) for name in "abcd"}
        svc.start_game(game, HOST)
        yield game, players


def report(players):
    return svc.report_kill(players["a"], players["b"], T0)


def competing_reports(players):
    first = report(players)
    second = svc.report_kill(players["d"], players["b"], T0)
    return first, second


@pytest.mark.parametrize("flag", ["late", "not_target", "conflict"])
def test_original_timeout_still_confirms_pending_flagged_reports(scenario, flag):
    game, players = scenario
    if flag == "late":
        claim = svc.report_kill(
            players["a"], players["b"], T0 + timedelta(minutes=1), now=T0 + timedelta(minutes=20)
        )
    elif flag == "not_target":
        claim = svc.report_kill(players["a"], players["c"], T0)
    else:
        claim, second = competing_reports(players)
    claim.refresh_from_db()
    assert flag in claim.flags

    assert svc.auto_confirm_expired(now=T0 + timedelta(hours=1)) == 1
    claim.refresh_from_db()
    assert claim.status == K.CONFIRMED
    assert svc.kill_counts(game) == {claim.killer_id: 1}
    if flag == "conflict":
        second.refresh_from_db()
        assert second.status == K.DISPUTED


def test_host_can_still_confirm_a_flagged_applied_claim(scenario):
    game, players = scenario
    claim = svc.report_kill(players["a"], players["c"], T0)
    svc.confirm_kill(claim, HOST)
    claim.refresh_from_db()
    players["c"].refresh_from_db()
    assert claim.status == K.CONFIRMED and players["c"].status == S.DEAD
    assert svc.kill_counts(game) == {players["a"].pk: 1}


def test_host_retains_original_competing_claim_adjudication(scenario):
    game, players = scenario
    first, second = competing_reports(players)
    svc.confirm_kill(first, HOST)
    # The original service permits confirming both reports. Preserve that policy
    # here; the optional bot must not impose new host adjudication restrictions.
    svc.confirm_kill(second, HOST)
    second.refresh_from_db()
    players["b"].refresh_from_db()
    assert second.status == K.CONFIRMED and not second.applied
    assert players["b"].killed_by_id == players["a"].pk
    assert svc.kill_counts(game) == {players["a"].pk: 1, players["d"].pk: 1}


@pytest.mark.parametrize("disputed", [False, True])
def test_host_can_still_remove_a_player_with_an_open_applied_report(scenario, disputed):
    _, players = scenario
    claim = report(players)
    if disputed:
        svc.dispute_kill(claim, f"player:{players['b'].pk}")
    svc.remove_player(players["b"], HOST)
    players["b"].refresh_from_db()
    claim.refresh_from_db()
    assert players["b"].status == S.REMOVED
    assert claim.status == (K.DISPUTED if disputed else K.PENDING)


@pytest.mark.parametrize("action,expected", [("confirm", K.CONFIRMED), ("dispute", K.DISPUTED)])
def test_slack_response_accepts_the_correct_victim(scenario, action, expected):
    _, players = scenario
    claim = report(players)
    result = svc.respond_as_player(players["b"], claim.pk, action)
    assert result.pk == claim.pk and result.status == expected


def test_slack_response_rejects_another_victim_or_game(scenario):
    game, players = scenario
    claim = report(players)
    other_game = svc.create_game(game.host, "Other game")
    other_player = svc.add_player(other_game, "b", HOST)
    event_count = game.events.count()
    for unauthorized in (players["a"], players["c"], other_player):
        with pytest.raises(svc.GameError, match="not available"):
            svc.respond_as_player(unauthorized, claim.pk, "confirm")
    claim.refresh_from_db()
    assert claim.status == K.PENDING and game.events.count() == event_count


@pytest.mark.parametrize("mode", ["flagged", "disputed"])
@pytest.mark.parametrize("action", ["confirm", "dispute"])
def test_slack_response_cannot_override_host_review(scenario, mode, action):
    game, players = scenario
    if mode == "flagged":
        claim = svc.report_kill(players["d"], players["b"], T0)
    else:
        claim = report(players)
        svc.dispute_kill(claim, f"player:{players['b'].pk}")
    expected_status = claim.status
    event_count = game.events.count()
    with pytest.raises(svc.GameError, match="host review"):
        svc.respond_as_player(players["b"], claim.pk, action)
    claim.refresh_from_db()
    assert claim.status == expected_status and game.events.count() == event_count


@pytest.mark.parametrize("victim_status", [S.ALIVE, S.DEAD, S.REMOVED])
def test_slack_confirm_requires_a_currently_pending_victim(scenario, victim_status):
    game, players = scenario
    claim = report(players)
    # Admin remains editable. An old Slack button must recheck current state.
    Player.objects.filter(pk=players["b"].pk).update(status=victim_status)
    event_count = game.events.count()
    with pytest.raises(svc.GameError, match="no longer pending"):
        svc.respond_as_player(players["b"], claim.pk, "confirm")
    claim.refresh_from_db()
    assert claim.status == K.PENDING
    assert game.events.count() == event_count and svc.kill_counts(game) == {}


def test_slack_confirm_rejects_an_existing_applied_claim_after_admin_edit(scenario):
    game, players = scenario
    first, second = competing_reports(players)
    svc.confirm_kill(first, HOST)
    # The host can edit reports in Django admin; a retained Slack action must
    # never credit another claimant just because an administrator cleared flags.
    KillReport.objects.filter(pk=second.pk).update(status=K.PENDING, flags=[])
    event_count = game.events.count()
    with pytest.raises(svc.GameError, match="existing applied claim"):
        svc.respond_as_player(players["b"], second.pk, "confirm")
    second.refresh_from_db()
    assert second.status == K.PENDING and not second.applied
    assert game.events.count() == event_count
    assert svc.kill_counts(game) == {players["a"].pk: 1}


def test_slack_unapplied_claim_cannot_credit_a_removed_victim(scenario):
    game, players = scenario
    first, second = competing_reports(players)
    svc.reject_kill(first, HOST)
    svc.remove_player(players["b"], HOST)
    KillReport.objects.filter(pk=second.pk).update(status=K.PENDING, flags=[])
    event_count = game.events.count()
    with pytest.raises(svc.GameError, match="victim must be alive"):
        svc.respond_as_player(players["b"], second.pk, "confirm")
    second.refresh_from_db()
    assert second.status == K.PENDING and not second.applied
    assert svc.kill_counts(game) == {} and game.events.count() == event_count


def test_slack_response_rechecks_session_epoch(scenario):
    _, players = scenario
    claim = report(players)
    stale_player = Player.objects.get(pk=players["b"].pk)
    svc.reset_pin(players["b"], HOST)
    with pytest.raises(svc.GameError, match="session changed"):
        svc.respond_as_player(stale_player, claim.pk, "confirm")
    claim.refresh_from_db()
    assert claim.status == K.PENDING


def test_nominal_timeout_does_not_change_the_existing_due_job_semantics(scenario):
    _, players = scenario
    claim = report(players)
    with freeze_time(T0 + timedelta(minutes=31)):
        svc.respond_as_player(players["b"], claim.pk, "dispute")
    assert svc.auto_confirm_expired(now=T0 + timedelta(minutes=40)) == 0
    claim.refresh_from_db()
    assert claim.status == K.DISPUTED


def test_web_retains_original_confirm_after_dispute_behavior(scenario):
    _, players = scenario
    claim = report(players)
    client = Client()
    client.post(f"/g/{claim.game_id}/login", {"name": "b", "pin": ""})
    client.post(f"/g/{claim.game_id}/me/kills/{claim.pk}/dispute")
    result = client.post(f"/g/{claim.game_id}/me/kills/{claim.pk}/confirm", follow=True)
    claim.refresh_from_db()
    assert result.status_code == 200 and claim.status == K.CONFIRMED
    assert b"You confirmed the kill" in result.content


@pytest.mark.parametrize("action,expected", [("confirm", K.CONFIRMED), ("dispute", K.DISPUTED)])
def test_web_flagged_report_keeps_original_buttons_and_response(scenario, action, expected):
    _, players = scenario
    claim = svc.report_kill(players["d"], players["b"], T0)
    client = Client()
    client.post(f"/g/{claim.game_id}/login", {"name": "b", "pin": ""})
    page = client.get(f"/g/{claim.game_id}/me/")
    assert b"confirmed automatically" in page.content
    assert b"Yes, I'm out" in page.content
    assert b"That didn't happen" in page.content
    client.post(f"/g/{claim.game_id}/me/kills/{claim.pk}/{action}")
    claim.refresh_from_db()
    assert claim.status == expected


def test_conflict_emits_a_change_event_for_the_previous_report(scenario):
    game, players = scenario
    first, _ = competing_reports(players)
    event = game.events.get(type="KILL_FLAGS_CHANGED", payload__report=first.pk)
    assert event.payload["victim"] == players["b"].pk
    assert "conflict" in event.payload["flags"]


def test_reversing_the_winning_claim_emits_game_reopened(scenario):
    game, players = scenario
    svc.remove_player(players["c"], HOST)
    svc.remove_player(players["d"], HOST)
    claim = report(players)
    svc.confirm_kill(claim, HOST)
    game.refresh_from_db()
    assert game.status == Game.Status.FINISHED
    svc.reverse_kill(claim, HOST)
    event = game.events.get(type="GAME_REOPENED")
    assert event.payload == {"previous_winner": players["a"].pk, "status": Game.Status.ACTIVE}
    game.refresh_from_db()
    assert game.winner_id is None


def test_reviving_a_quota_purge_emits_intermission_reopening(scenario):
    game, players = scenario
    claim = report(players)
    svc.confirm_kill(claim, HOST)
    svc.end_round(game, HOST)
    svc.revive_player(players["c"], HOST)
    event = game.events.get(type="GAME_REOPENED")
    assert event.payload == {
        "previous_winner": players["a"].pk,
        "status": Game.Status.INTERMISSION,
    }
