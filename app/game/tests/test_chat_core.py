"""Database-backed Slack MVP flows without Slack credentials or network access.

The game services remain the only game-state writer. These tests exercise host
linking, authenticated commands, event projection and leased delivery together.
"""

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.contrib import admin
from django.contrib.auth.models import User
from django.db import connection
from django.test import RequestFactory
from django.utils import timezone
from freezegun import api as freeze_api
from freezegun import freeze_time

from game import services as svc
from game.chat import application, delivery, identity, projection, selectors
from game.chat.slack import TransportError
from game.chat_models import ChatDelivery, ChatLink, ChatLinkCode, ChatReceipt, ChatThrottle
from game.models import Assignment, Game, GameEvent, KillReport, Player

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
TEAM = "TTEST"
HOST = "host:chat-host"
S = ChatDelivery.Status
K = KillReport.Status


@pytest.fixture
def world(db, settings, monkeypatch):
    settings.CHAT_ENABLED = True
    settings.CHAT_TRANSPORT = "fake"
    settings.SLACK_TEAM_ID = TEAM
    settings.PUBLIC_BASE_URL = "https://assassins.example"
    monkeypatch.setattr(svc.random, "shuffle", lambda players: players.sort(key=lambda p: p.pk))
    with freeze_time(T0) as clock:
        host = User.objects.create_user("chat-host")
        game = svc.create_game(host, "Winter game", round_length_hours=1)
        players = {
            key: svc.add_player(game, name, HOST)
            for key, name in zip(
                "abcd",
                ["Alpha private", "Bravo private", "Charlie private", "Delta private"],
                strict=True,
            )
        }
        integration = identity.configure(
            host, game.pk, enabled=True, public_channel_id="CANNOUNCE", host_channel_id="CHOST"
        )
        svc.start_game(game, HOST)
        yield SimpleNamespace(
            host=host, game=game, players=players, integration=integration, clock=clock
        )


def slash(world, text, *, user="UB", operation=None, team=TEAM):
    return application.dispatch(
        team_id=team,
        user_id=user,
        request_type="slash_commands",
        payload={"command": "/assassins", "text": text},
        operation_key=operation or uuid.uuid4().hex,
    )


def link_player(world, player="b", user="UB"):
    code = identity.issue_code(world.host, world.game.pk, world.players[player].pk)
    result = slash(world, f"link {world.game.pk} {code}", user=user)
    assert "Linked to game" in result["text"]
    return ChatLink.objects.get(integration=world.integration, user_id=user, active=True)


def report(world):
    return svc.report_kill(world.players["a"], world.players["b"], timezone.now())


def report_card(world, claim, link):
    projection.project_game(world.integration.pk)
    return ChatDelivery.objects.get(
        integration=world.integration, kind="report", subject_id=claim.pk, link=link
    )


def action(world, card, *, kind="confirm", user="UB", operation=None, container=None, value=None):
    card.refresh_from_db()
    return application.dispatch(
        team_id=TEAM,
        user_id=user,
        request_type="interactive",
        payload={
            "type": "block_actions",
            "actions": [
                {"action_id": f"assassins_{kind}", "value": value or str(card.action_token)}
            ],
            "container": container
            if container is not None
            else {
                "channel_id": card.provider_channel,
                "message_ts": card.provider_ts,
            },
        },
        operation_key=operation or uuid.uuid4().hex,
    )


def flush(world, transport=None):
    """Advance the test clock between deliveries, respecting the worker's pacing."""
    transport = transport or delivery.FakeTransport()
    worker = delivery.DeliveryWorker(transport)
    for _ in range(60):
        if not worker.send_one():
            return transport
        world.clock.tick(timedelta(seconds=2))
    pytest.fail("The finite test queue did not drain")


def action_ids(message):
    return {
        element["action_id"]
        for block in message.get("blocks", [])
        if block["type"] == "actions"
        for element in block["elements"]
    }


def fresh(row):
    return ChatDelivery.objects.select_related("integration__game", "link__player").get(pk=row.pk)


def save_configuration(world, **overrides):
    values = {"enabled": True, "public_channel_id": "CANNOUNCE", "host_channel_id": "CHOST"}
    values.update(overrides)
    world.integration = identity.configure(world.host, world.game.pk, **values)
    return world.integration


def test_code_is_hashed_single_use_and_transport_retry_is_idempotent(world):
    raw = identity.issue_code(world.host, world.game.pk, world.players["b"].pk)
    stored = ChatLinkCode.objects.get()
    assert stored.digest == identity.digest(raw) and stored.digest != raw
    assert stored.issued_by == world.host and stored.expires_at == T0 + timedelta(minutes=10)
    assert raw not in str(list(ChatLinkCode.objects.values()))
    assert raw not in str(list(world.game.events.values_list("payload", flat=True)))

    first = slash(world, f"link {world.game.pk} {raw}", operation="same-slash-envelope")
    replay = slash(world, f"link {world.game.pk} {raw}", operation="same-slash-envelope")
    assert first == replay and "Linked to game" in first["text"]
    assert ChatLink.objects.count() == 1 and ChatReceipt.objects.count() == 1
    assert ChatDelivery.objects.filter(kind="welcome").count() == 1
    stored.refresh_from_db()
    assert stored.used_at == T0
    second_user = slash(world, f"link {world.game.pk} {raw}", user="UATTACKER")
    assert "Invalid or expired" in second_user["text"] and ChatLink.objects.count() == 1


@pytest.mark.parametrize("invalidated_by", ["expiry", "replacement_code", "pin_reset"])
def test_unredeemed_codes_expire_and_follow_player_epoch(world, invalidated_by):
    raw = identity.issue_code(world.host, world.game.pk, world.players["b"].pk)
    if invalidated_by == "expiry":
        world.clock.move_to(T0 + timedelta(minutes=10))
    elif invalidated_by == "replacement_code":
        identity.issue_code(world.host, world.game.pk, world.players["b"].pk)
    else:
        svc.reset_pin(world.players["b"], HOST)
    result = slash(world, f"link {world.game.pk} {raw}")
    assert "Invalid or expired" in result["text"]
    assert not ChatLink.objects.exists() and not ChatReceipt.objects.exists()


@pytest.mark.parametrize("operation", ["configure", "issue", "revoke"])
def test_host_operations_are_scoped_to_game_owner(world, operation):
    stranger = User.objects.create_user("different-host")
    link = link_player(world)
    with pytest.raises(Game.DoesNotExist):
        if operation == "configure":
            identity.configure(stranger, world.game.pk, enabled=False)
        elif operation == "issue":
            identity.issue_code(stranger, world.game.pk, world.players["b"].pk)
        else:
            identity.revoke(stranger, world.game.pk, link.pk)
    link.refresh_from_db()
    world.integration.refresh_from_db()
    assert link.active and world.integration.enabled


def test_codes_cannot_cross_games_and_player_selection_is_host_scoped(world):
    other = svc.create_game(world.host, "Other game")
    other_player = svc.add_player(other, "Other private", HOST)
    identity.configure(world.host, other.pk, enabled=True)
    raw = identity.issue_code(world.host, world.game.pk, world.players["b"].pk)
    result = slash(world, f"link {other.pk} {raw}")
    assert "Invalid or expired" in result["text"]
    with pytest.raises(Player.DoesNotExist):
        identity.issue_code(world.host, world.game.pk, other_player.pk)
    assert not ChatLink.objects.exists()
    assert ChatLinkCode.objects.get(digest=identity.digest(raw)).used_at is None


@pytest.mark.parametrize("collision", ["same_player", "same_slack_user"])
def test_live_binding_cannot_be_silently_reassigned(world, collision):
    original = link_player(world)
    player, user = ("b", "UNEW") if collision == "same_player" else ("c", "UB")
    raw = identity.issue_code(world.host, world.game.pk, world.players[player].pk)
    result = slash(world, f"link {world.game.pk} {raw}", user=user)
    assert "active link already exists" in result["text"]
    assert ChatLink.objects.filter(active=True).count() == 1
    assert ChatLinkCode.objects.get(digest=identity.digest(raw)).used_at is None
    identity.revoke(world.host, world.game.pk, original.pk)
    replacement = link_player(world, player, user)
    assert replacement.pk != original.pk and replacement.active


def test_failed_redemptions_consume_a_budget_even_when_redemption_rolls_back(world):
    raw = identity.issue_code(world.host, world.game.pk, world.players["b"].pk)
    for _ in range(5):
        result = slash(world, f"link {world.game.pk} invalid-guess")
        assert "Invalid or expired" in result["text"]
    denied = slash(world, f"link {world.game.pk} {raw}")
    assert "Too many attempts" in denied["text"]
    assert ChatThrottle.objects.get().count == 5 and not ChatLink.objects.exists()


def test_reset_pin_invalidates_old_identity_and_allows_new_host_code(world):
    old = link_player(world)
    svc.reset_pin(world.players["b"], HOST)
    denied = slash(world, f"me {world.game.pk}")
    assert "no longer valid" in denied["text"]
    replacement = link_player(world)
    old.refresh_from_db()
    assert not old.active and replacement.pk != old.pk
    assert replacement.epoch == world.players["b"].session_epoch


def test_private_briefing_is_self_only_and_report_command_keeps_web_authority(world):
    link_player(world, "a", "UA")
    mine = slash(world, f"me {world.game.pk}", user="UA")
    assert "Current target: Bravo private" in mine["text"]
    assert "Current target: Charlie private" not in mine["text"]
    denied = slash(world, f"me {world.game.pk} {world.players['b'].pk}", user="UA")
    assert "at most one game ID" in denied["text"]
    outsider = slash(world, f"me {world.game.pk}", user="UOUTSIDER")
    assert "Link your account" in outsider["text"]
    report_reply = slash(world, f"report {world.game.pk}", user="UA")
    assert "existing report form" in report_reply["text"]
    assert not world.game.kills.exists()
    assert selectors.page_url(world.game.pk) in json.dumps(report_reply)


def test_multi_game_link_requires_explicit_game_selection(world):
    link_player(world)
    other = svc.create_game(world.host, "Other game")
    player = svc.add_player(other, "Other identity", HOST)
    identity.configure(world.host, other.pk, enabled=True)
    raw = identity.issue_code(world.host, other.pk, player.pk)
    assert "Linked to game" in slash(world, f"link {other.pk} {raw}")["text"]
    assert "Specify your game ID" in slash(world, "me")["text"]
    assert "Winter game" in slash(world, f"me {world.game.pk}")["text"]
    assert "Other game" in slash(world, f"me {other.pk}")["text"]


def test_report_action_transport_replay_applies_once_and_feedback_is_durable(world):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    flush(world)
    first = action(world, card, operation="same-button-click")
    replay = action(world, card, operation="same-button-click")
    assert first == replay and "confirmed" in first["text"]
    claim.refresh_from_db()
    assert claim.status == K.CONFIRMED
    assert world.game.events.filter(type="KILL_CONFIRMED").count() == 1
    assert ChatReceipt.objects.filter(kind="assassins_confirm").count() == 1
    assert ChatDelivery.objects.filter(kind="feedback").count() == 1
    assert svc.kill_counts(world.game) == {world.players["a"].pk: 1}


def test_stale_confirm_after_dispute_cannot_override_victim_or_host_review(world):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    flush(world)
    assert "disputed" in action(world, card, kind="dispute")["text"]
    stale = action(world, card)
    assert "needs host review" in stale["text"]
    claim.refresh_from_db()
    assert claim.status == K.DISPUTED
    assert world.game.events.filter(type="KILL_DISPUTED").count() == 1
    assert not world.game.events.filter(type="KILL_CONFIRMED").exists()


def test_report_action_is_bound_to_linked_victim(world):
    victim = link_player(world)
    link_player(world, "c", "UC")
    claim = report(world)
    card = report_card(world, claim, victim)
    flush(world)
    with pytest.raises(svc.GameError, match="no longer valid"):
        action(world, card, user="UC")
    claim.refresh_from_db()
    assert (
        claim.status == K.PENDING
        and not ChatReceipt.objects.filter(kind="assassins_confirm").exists()
    )


@pytest.mark.parametrize("field", ["channel_id", "message_ts"])
def test_report_nonce_is_bound_to_its_original_message_context(world, field):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    flush(world)
    card.refresh_from_db()
    container = {"channel_id": card.provider_channel, "message_ts": card.provider_ts}
    container[field] = "another-context"
    with pytest.raises(svc.GameError, match="Invalid message context"):
        action(world, card, container=container)
    claim.refresh_from_db()
    assert claim.status == K.PENDING


@pytest.mark.parametrize("nonce", ["not-a-uuid", str(uuid.UUID(int=0))])
def test_unknown_report_nonces_fail_closed(world, nonce):
    link = link_player(world)
    card = report_card(world, report(world), link)
    with pytest.raises(svc.GameError, match="Unknown report action"):
        action(world, card, value=nonce)
    assert not world.game.events.filter(type="KILL_CONFIRMED").exists()


@pytest.mark.parametrize(
    "revocation", ["host_revoke", "pin_reset", "notifications_off", "generation"]
)
def test_previously_delivered_actions_recheck_current_authorization(world, revocation):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    flush(world)
    if revocation == "host_revoke":
        identity.revoke(world.host, world.game.pk, link.pk)
    elif revocation == "pin_reset":
        svc.reset_pin(world.players["b"], HOST)
    elif revocation == "notifications_off":
        slash(world, f"notifications off {world.game.pk}")
    else:
        save_configuration(world, public_channel_id="CNEW")
    with pytest.raises(svc.GameError):
        action(world, card)
    claim.refresh_from_db()
    assert claim.status == K.PENDING


def test_unlink_requires_signed_current_player_confirmation(world):
    victim = link_player(world)
    link_player(world, "c", "UC")
    reply = slash(world, f"unlink {world.game.pk}")
    value = next(
        element["value"]
        for block in reply["blocks"]
        if block["type"] == "actions"
        for element in block["elements"]
        if element["action_id"] == "assassins_unlink"
    )
    victim.refresh_from_db()
    assert victim.active
    unused_code = identity.issue_code(world.host, world.game.pk, victim.player_id)
    payload = {
        "type": "block_actions",
        "actions": [{"action_id": "assassins_unlink", "value": value}],
    }
    with pytest.raises(svc.GameError, match="no longer valid"):
        application.dispatch(
            team_id=TEAM,
            user_id="UC",
            request_type="interactive",
            payload=payload,
            operation_key="wrong-user",
        )
    result = application.dispatch(
        team_id=TEAM,
        user_id="UB",
        request_type="interactive",
        payload=payload,
        operation_key="unlink-self",
    )
    assert "revoked" in result["text"]
    replay = application.dispatch(
        team_id=TEAM,
        user_id="UB",
        request_type="interactive",
        payload=payload,
        operation_key="unlink-self",
    )
    assert replay == result and ChatReceipt.objects.filter(kind="assassins_unlink").count() == 1
    victim.refresh_from_db()
    assert not victim.active
    assert "Link your account" in slash(world, f"me {world.game.pk}")["text"]
    assert ChatLinkCode.objects.get(digest=identity.digest(unused_code)).used_at is not None
    assert (
        "Invalid or expired"
        in slash(world, f"link {world.game.pk} {unused_code}", user="UATTACKER")["text"]
    )


def test_linking_reconciles_current_open_reports_without_replaying_assignments(world):
    claim = report(world)
    link = link_player(world)
    projection.project_game(world.integration.pk)
    assert ChatDelivery.objects.filter(kind="report", subject_id=claim.pk, link=link).count() == 1
    assert not ChatDelivery.objects.filter(kind="assignment", link=link).exists()
    assert link.after_seq == identity.event_tail(world.game)
    count = ChatDelivery.objects.count()
    assert projection.project_game(world.integration.pk) == 0
    assert ChatDelivery.objects.count() == count


def test_notifications_resume_with_current_report_reconciliation(world):
    link = link_player(world)
    flush(world)
    slash(world, f"notifications off {world.game.pk}")
    claim = report(world)
    projection.project_game(world.integration.pk)
    assert not ChatDelivery.objects.filter(kind="report", subject_id=claim.pk, link=link).exists()
    slash(world, f"notifications on {world.game.pk}", operation="resume")
    assert ChatDelivery.objects.filter(kind="report", subject_id=claim.pk, link=link).count() == 1
    before = ChatDelivery.objects.get(kind="report", subject_id=claim.pk, link=link).revision
    slash(world, f"notifications on {world.game.pk}", operation="resume")
    assert (
        ChatDelivery.objects.get(kind="report", subject_id=claim.pk, link=link).revision == before
    )


@pytest.mark.parametrize("transition", ["confirm", "dispute", "conflict"])
def test_web_and_host_changes_refresh_existing_cards_and_remove_stale_buttons(world, transition):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    transport = flush(world)
    card.refresh_from_db()
    timestamp = card.provider_ts
    first = next(item for item in transport.messages if item["ts"] == timestamp)
    assert {"assassins_confirm", "assassins_dispute"} <= action_ids(first["message"])
    if transition == "confirm":
        svc.confirm_kill(claim, HOST)
    elif transition == "dispute":
        svc.respond_as_player(world.players["b"], claim.pk, "dispute")
    else:
        svc.report_kill(world.players["d"], world.players["b"], timezone.now())
    projection.project_game(world.integration.pk)
    transport = flush(world)
    updated = next(item for item in transport.messages if item["ts"] == timestamp)
    assert "assassins_confirm" not in action_ids(updated["message"])
    assert "assassins_dispute" not in action_ids(updated["message"])
    if transition == "dispute":
        assert "will not auto-confirm while disputed" in updated["message"]["text"]
    elif transition == "conflict":
        assert "Scheduled for auto-confirmation" in updated["message"]["text"]
        assert "will not auto-confirm" not in updated["message"]["text"]
    if transition != "confirm":
        assert ChatDelivery.objects.filter(kind="host_review", subject_id=claim.pk).exists()


def test_projector_cursor_and_deliveries_roll_back_together(world, monkeypatch):
    link_player(world)
    report(world)
    before = set(ChatDelivery.objects.values_list("pk", flat=True))
    cursor = world.integration.last_seq
    real_enqueue = projection.enqueue

    def fail_after_inserting(*args, **kwargs):
        real_enqueue(*args, **kwargs)
        raise RuntimeError("simulated projector crash")

    with monkeypatch.context() as patch:
        patch.setattr(projection, "enqueue", fail_after_inserting)
        with pytest.raises(RuntimeError, match="projector crash"):
            projection.project_game(world.integration.pk)
    world.integration.refresh_from_db()
    assert world.integration.last_seq == cursor
    assert set(ChatDelivery.objects.values_list("pk", flat=True)) == before
    assert projection.project_game(world.integration.pk) > 0
    assert projection.project_game(world.integration.pk) == 0


def test_round_notifications_and_assignment_notices_do_not_publish_private_names(world):
    link_player(world, "a", "UA")
    report(world)
    projection.project_game(world.integration.pk)
    transport = flush(world)
    assignment = ChatDelivery.objects.get(kind="assignment")
    notice = next(item for item in transport.messages if item["ts"] == assignment.provider_ts)
    assert "assignment changed" in notice["message"]["text"]
    public = [item for item in transport.messages if item["channel"] == "CANNOUNCE"]
    assert public
    for message in [notice, *public]:
        serialized = json.dumps(message)
        assert all(player.display_name not in serialized for player in world.players.values())
        assert "action_token" not in serialized and "pin_hash" not in serialized
    assert (
        "Current target: Charlie private" in slash(world, f"me {world.game.pk}", user="UA")["text"]
    )


def test_report_and_quota_reminders_are_deduplicated_and_count_only_confirmed_kills(world):
    hunter = link_player(world, "a", "UA")
    victim = link_player(world)
    claim = report(world)
    svc.extend_round(world.game, HOST, T0 + timedelta(minutes=50))
    world.clock.move_to(T0 + timedelta(minutes=26))
    projection.schedule_reminders()
    projection.schedule_reminders()
    assert (
        ChatDelivery.objects.filter(
            kind="report_reminder", subject_id=claim.pk, link=victim
        ).count()
        == 1
    )
    quota = ChatDelivery.objects.get(kind="quota", link=hunter)
    data = delivery.current_data(fresh(quota))
    assert data["confirmed"] == 0 and data["quota"] == 1
    svc.confirm_kill(claim, HOST)
    assert delivery.current_data(fresh(quota)) is None
    assert delivery.current_data(fresh(ChatDelivery.objects.get(kind="report_reminder"))) is None


@pytest.mark.parametrize("change", ["timeout", "dispute", "conflict", "deadline_passed"])
def test_queued_report_reminder_revalidates_the_report_and_expected_deadline(world, change):
    link_player(world)
    claim = report(world)
    world.clock.move_to(T0 + timedelta(minutes=26))
    projection.schedule_reminders()
    reminder = ChatDelivery.objects.get(kind="report_reminder")
    assert delivery.current_data(fresh(reminder)) is not None
    if change == "timeout":
        svc.update_settings(world.game, HOST, confirm_timeout_min=60)
    elif change == "dispute":
        svc.respond_as_player(world.players["b"], claim.pk, "dispute")
    elif change == "conflict":
        svc.report_kill(world.players["d"], world.players["b"], T0, now=timezone.now())
    else:
        world.clock.move_to(T0 + timedelta(minutes=30))
    assert delivery.current_data(fresh(reminder)) is None
    transport = flush(world)
    reminder.refresh_from_db()
    assert reminder.status == S.SUPERSEDED
    assert not any("Report reminder" in item["message"]["text"] for item in transport.messages)


def test_deadline_extension_suppresses_old_quota_reminder_and_schedules_new_one(world):
    link_player(world, "a", "UA")
    world.clock.move_to(T0 + timedelta(minutes=35))
    projection.schedule_reminders()
    old = ChatDelivery.objects.get(kind="quota")
    new_deadline = T0 + timedelta(hours=2)
    svc.extend_round(world.game, HOST, new_deadline)
    assert delivery.current_data(fresh(old)) is None
    world.clock.move_to(new_deadline - timedelta(minutes=25))
    projection.schedule_reminders()
    new = ChatDelivery.objects.get(kind="quota", expected_deadline=new_deadline)
    assert new.pk != old.pk and delivery.current_data(fresh(new)) is not None


def test_overdue_round_waiting_for_dispute_stays_active_and_hides_targets(world):
    link_player(world, "a", "UA")
    claim = report(world)
    svc.respond_as_player(world.players["b"], claim.pk, "dispute")
    world.clock.move_to(T0 + timedelta(hours=1, minutes=1))
    assert svc.auto_confirm_expired() == 0 and svc.end_expired_rounds() == 0
    world.game.refresh_from_db()
    assert world.game.status == Game.Status.ACTIVE and world.game.current_round.ended_at is None
    briefing = slash(world, f"me {world.game.pk}", user="UA")
    assert "Game status: active" in briefing["text"]
    assert "No current target" in briefing["text"]
    assert selectors.public_snapshot(world.game)["status"] == Game.Status.ACTIVE
    projection.schedule_reminders()
    overdue = ChatDelivery.objects.get(kind="host_review", subject_id=None)
    transport = flush(world)
    overdue.refresh_from_db()
    message = next(item for item in transport.messages if item["ts"] == overdue.provider_ts)
    assert message["channel"] == "CHOST"
    assert "1 open reports are holding the round open" in message["message"]["text"]
    assert all(player.display_name not in json.dumps(message) for player in world.players.values())


def test_unsent_report_already_resolved_during_outage_is_suppressed(world):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    svc.confirm_kill(claim, HOST)
    transport = flush(world)
    card.refresh_from_db()
    assert card.status == S.SUPERSEDED and not card.provider_ts
    assert not any(
        "A game report involving you" in item["message"]["text"] for item in transport.messages
    )


@pytest.mark.parametrize("change", ["revoke", "epoch", "mute", "disable", "generation"])
def test_queued_private_delivery_is_suppressed_after_current_authorization_changes(world, change):
    link = link_player(world)
    welcome = ChatDelivery.objects.get(kind="welcome")
    if change == "revoke":
        identity.revoke(world.host, world.game.pk, link.pk)
    elif change == "epoch":
        svc.reset_pin(world.players["b"], HOST)
    elif change == "mute":
        slash(world, f"notifications off {world.game.pk}")
    elif change == "disable":
        save_configuration(world, enabled=False)
    else:
        save_configuration(world, public_channel_id="CNEW")
    assert delivery.current_data(fresh(welcome)) is None
    flush(world)
    welcome.refresh_from_db()
    assert not welcome.provider_ts
    assert welcome.status == (S.PENDING if change == "disable" else S.SUPERSEDED)


def test_open_dm_revalidates_identity_before_sending_private_content(world):
    link = link_player(world)

    class RevokingTransport(delivery.FakeTransport):
        def open_dm(self, user_id):
            identity.revoke(world.host, world.game.pk, link.pk)
            return super().open_dm(user_id)

    transport = flush(world, RevokingTransport())
    assert transport.messages == []
    assert ChatDelivery.objects.get(kind="welcome").status == S.SUPERSEDED


def test_provider_calls_happen_outside_worker_database_transactions(world):
    link_player(world)
    # pytest-django may wrap the entire test in an outer rollback transaction.
    # Worker I/O must not add a transaction/row lock on top of that baseline.
    baseline_depth = len(connection.atomic_blocks)

    class CheckingTransport(delivery.FakeTransport):
        def open_dm(self, user_id):
            assert len(connection.atomic_blocks) == baseline_depth
            return super().open_dm(user_id)

        def send(self, channel, message, ts=None):
            assert len(connection.atomic_blocks) == baseline_depth
            return super().send(channel, message, ts)

    assert len(flush(world, CheckingTransport()).messages) == 1


def test_expired_lease_is_reclaimed_and_old_worker_cannot_overwrite_new_result(world):
    link_player(world)
    original = delivery.claim()
    assert original is not None
    assert delivery.claim() is None
    world.clock.tick(timedelta(seconds=31))
    replacement = delivery.claim()
    assert replacement.pk == original.pk and replacement.lease_owner != original.lease_owner
    assert not delivery.finish(original, S.SENT, result={"channel": "DOLD", "ts": "old"})
    current = ChatDelivery.objects.get(pk=original.pk)
    assert current.status == S.LEASED and current.lease_owner == replacement.lease_owner
    assert delivery.finish(replacement, S.SENT, result={"channel": "DNEW", "ts": "new"})
    current.refresh_from_db()
    assert current.status == S.SENT and current.provider_ts == "new" and current.lease_owner is None


def test_crashed_final_attempt_does_not_bypass_the_delivery_retry_limit(world):
    link_player(world)
    row = ChatDelivery.objects.get(kind="welcome")
    row.status = S.LEASED
    row.attempts = delivery.MAX_ATTEMPTS
    row.lease_owner = uuid.uuid4()
    row.lease_until = T0 - timedelta(seconds=1)
    row.save(update_fields=["status", "attempts", "lease_owner", "lease_until"])
    assert delivery.claim() is None
    row.refresh_from_db()
    assert row.status == S.FAILED and row.last_error == "retry_limit_exceeded"
    assert row.lease_owner is None and row.lease_until is None
    assert row.attempts == delivery.MAX_ATTEMPTS and flush(world).messages == []


def test_inflight_delivery_finish_after_host_purge_does_not_recreate_deleted_data(world):
    link_player(world)
    claimed = delivery.claim()
    svc.purge_game(world.game)
    assert not delivery.finish(claimed, S.SENT, result={"channel": "DFAKEUB", "ts": "late"})
    assert not Game.objects.filter(pk=world.game.pk).exists()
    assert not ChatDelivery.objects.exists() and not ChatLink.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_duplicate_callbacks_on_independent_connections_commit_one_action(
    world, monkeypatch
):
    link = link_player(world)
    claim = report(world)
    card = report_card(world, claim, link)
    flush(world)
    card.refresh_from_db()
    payload = {
        "type": "block_actions",
        "actions": [{"action_id": "assassins_confirm", "value": str(card.action_token)}],
        "container": {"channel_id": card.provider_channel, "message_ts": card.provider_ts},
    }
    ready = threading.Barrier(2)

    def callback():
        # Django gives each thread a separate connection; record PostgreSQL's PID
        # to prove this is a database race, not two sequential mocked requests.
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid = cursor.fetchone()[0]
            ready.wait(timeout=10)
            result = application.dispatch(
                team_id=TEAM,
                user_id="UB",
                request_type="interactive",
                payload=payload,
                operation_key="concurrent-retry-of-same-click",
            )
            return backend_pid, result
        finally:
            connection.close()

    # freezegun ignores threading stack frames but freezes deeper application
    # frames. Keep the real monotonic budget throughout each concurrent request.
    with monkeypatch.context() as patch:
        patch.setattr(application, "time", SimpleNamespace(monotonic=freeze_api.real_monotonic))
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(callback) for _ in range(2)]
            results = [future.result(timeout=15) for future in futures]
    assert len({pid for pid, _ in results}) == 2
    assert results[0][1] == results[1][1]
    claim.refresh_from_db()
    assert claim.status == K.CONFIRMED
    assert world.game.events.filter(type="KILL_CONFIRMED").count() == 1
    assert ChatReceipt.objects.filter(kind="assassins_confirm").count() == 1
    assert ChatDelivery.objects.filter(kind="feedback").count() == 1
    assert svc.kill_counts(world.game) == {world.players["a"].pk: 1}


def test_report_refresh_during_inflight_send_preserves_lease_and_queues_update(world):
    link = link_player(world)
    flush(world)
    claim = report(world)
    card = report_card(world, claim, link)
    # Consume the earlier public round event so the report is the claimed intent.
    ChatDelivery.objects.exclude(pk=card.pk).filter(status=S.PENDING).update(status=S.SUPERSEDED)
    claimed = delivery.claim()
    assert claimed.pk == card.pk
    svc.respond_as_player(world.players["b"], claim.pk, "dispute")
    projection.project_game(world.integration.pk)
    card.refresh_from_db()
    assert card.status == S.LEASED and card.lease_owner == claimed.lease_owner
    assert card.revision > claimed.revision
    assert delivery.finish(
        claimed, S.SENT, result={"channel": "DFAKEUB", "ts": "sent-during-dispute"}
    )
    card.refresh_from_db()
    assert card.status == S.PENDING and card.provider_ts == "sent-during-dispute"
    transport = flush(world)
    update = next(item for item in transport.messages if item["ts"] == "sent-during-dispute")
    assert "disputed" in update["message"]["text"]
    assert "assassins_confirm" not in action_ids(update["message"])


def test_rate_limit_honors_retry_after_and_does_not_send_before_workspace_pause(world):
    link_player(world)

    class OnceLimited(delivery.FakeTransport):
        calls = 0

        def send(self, channel, message, ts=None):
            self.calls += 1
            if self.calls == 1:
                raise TransportError("ratelimited", retry_after=12)
            return super().send(channel, message, ts)

    transport = OnceLimited()
    worker = delivery.DeliveryWorker(transport)
    assert worker.send_one()
    row = ChatDelivery.objects.get(kind="welcome")
    assert row.status == S.RETRY and row.attempts == 1
    assert row.next_attempt_at == T0 + timedelta(seconds=12)
    assert not worker.send_one() and transport.calls == 1
    world.clock.tick(timedelta(seconds=11))
    assert not worker.send_one() and transport.calls == 1
    world.clock.tick(timedelta(seconds=1))
    assert worker.send_one()
    row.refresh_from_db()
    assert row.status == S.SENT and row.attempts == 2 and len(transport.messages) == 1


def test_transient_failures_are_bounded_and_do_not_log_private_exception_text(world, caplog):
    link_player(world)
    row = ChatDelivery.objects.get(kind="welcome")
    row.attempts = delivery.MAX_ATTEMPTS - 1
    row.save(update_fields=["attempts"])

    class BrokenTransport(delivery.FakeTransport):
        def send(self, channel, message, ts=None):
            raise RuntimeError("PRIVATE-RESPONSE xoxb-secret-token Alpha private")

    assert delivery.DeliveryWorker(BrokenTransport()).send_one()
    row.refresh_from_db()
    assert row.status == S.FAILED and row.attempts == delivery.MAX_ATTEMPTS
    assert row.last_error == "internal_error"
    assert "PRIVATE-RESPONSE" not in caplog.text and "xoxb-secret-token" not in caplog.text


def test_configuration_failure_blocks_and_explicit_host_save_recovers_delivery(world):
    link_player(world)

    class InvalidToken(delivery.FakeTransport):
        def send(self, channel, message, ts=None):
            raise TransportError("invalid_auth", permanent=True, configuration=True)

    assert delivery.DeliveryWorker(InvalidToken()).send_one()
    world.integration.refresh_from_db()
    row = ChatDelivery.objects.get(kind="welcome")
    assert world.integration.blocked_reason == "invalid_auth" and row.status == S.FAILED
    assert delivery.claim() is None
    generation = world.integration.generation
    save_configuration(world)
    row.refresh_from_db()
    assert world.integration.blocked_reason == "" and world.integration.generation == generation
    assert row.status == S.RETRY and row.attempts == 0
    assert len(flush(world).messages) == 1
    row.refresh_from_db()
    assert row.status == S.SENT


def test_workspace_configuration_switch_cannot_project_schedule_or_send_old_tenant(world, settings):
    link_player(world)
    report(world)
    welcome = ChatDelivery.objects.get(kind="welcome")
    settings.SLACK_TEAM_ID = "TOTHER"
    assert delivery.current_data(fresh(welcome)) is None
    assert delivery.claim() is None
    assert projection.project_game(world.integration.pk) == 0
    assert projection.project_all() == 0
    assert projection.schedule_game(world.integration.pk, T0 + timedelta(minutes=26)) == 0
    assert projection.schedule_reminders(T0 + timedelta(minutes=26)) == 0
    with pytest.raises(svc.GameError):
        identity.issue_code(world.host, world.game.pk, world.players["b"].pk)
    with pytest.raises(svc.GameError, match="another workspace"):
        save_configuration(world)
    assert flush(world).messages == []


@pytest.mark.parametrize("model", [Game, Player, KillReport, Assignment, GameEvent])
def test_game_state_admin_keeps_original_permissions(world, model):
    request = RequestFactory().get("/admin/")
    request.user = User.objects.create_superuser("admin", "admin@example.test")
    model_admin = admin.site._registry[model]
    assert model_admin.has_view_permission(request)
    assert model_admin.has_add_permission(request)
    # The original admin allows game edits; only the audit log is immutable.
    assert model_admin.has_change_permission(request) == (model is not GameEvent)
    assert model_admin.has_delete_permission(request) == (model is not GameEvent)
