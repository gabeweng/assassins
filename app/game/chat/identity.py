import hashlib
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from game.chat_models import ChatDelivery, ChatIntegration, ChatLink, ChatLinkCode, ChatThrottle
from game.models import Game, KillReport, Player
from game.services import GameError


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def event_tail(game):
    return game.events.aggregate(value=Max("seq"))["value"] or 0


def require_link(link):
    link.player.refresh_from_db()
    if (
        not link.active
        or not link.integration.enabled
        or link.epoch != link.player.session_epoch
        or link.player.game_id != link.integration.game_id
    ):
        # The original Django admin can move a player between games without
        # changing their epoch. A Slack identity must stay bound to its game.
        raise GameError("Your Slack link is no longer valid. Ask the host for a new linking code.")
    return link


@transaction.atomic
def consume_budget(team_id, user_id, *, linking=False):
    # Independent short transaction: failed code guesses must still consume the budget.
    from .runtime import bound_transaction

    bound_transaction()
    now = timezone.now()
    key = digest(f"{team_id}:{user_id}:{'link' if linking else 'command'}")
    ChatThrottle.objects.get_or_create(key=key)
    row = ChatThrottle.objects.select_for_update().get(key=key)
    window = timedelta(minutes=10 if linking else 1)
    limit = 5 if linking else 30
    if now - row.window_at >= window:
        row.window_at, row.count = now, 0
    if row.count >= limit:
        raise GameError("Too many attempts. Please wait before trying again.")
    row.count += 1
    row.save(update_fields=["window_at", "count"])


@transaction.atomic
def configure(host, game_id, *, enabled, public_channel_id="", host_channel_id=""):
    if not settings.CHAT_ENABLED:
        raise GameError("Chat is disabled in the application configuration.")
    game = Game.objects.select_for_update().get(pk=game_id, host=host)
    if not re.fullmatch(r"T[A-Z0-9]+", settings.SLACK_TEAM_ID):
        raise GameError("Configure SLACK_TEAM_ID before enabling this game.")
    for channel in (public_channel_id, host_channel_id):
        if channel and not re.fullmatch(r"[CG][A-Z0-9]+", channel):
            raise GameError("Use a Slack channel ID beginning with C or G.")
    integration, created = ChatIntegration.objects.get_or_create(
        game=game, defaults={"team_id": settings.SLACK_TEAM_ID, "last_seq": event_tail(game)}
    )
    integration = ChatIntegration.objects.select_for_update().get(pk=integration.pk)
    if integration.team_id != settings.SLACK_TEAM_ID:
        raise GameError("This game belongs to another workspace; do not silently reassign it.")
    changed = (
        integration.enabled != enabled
        or integration.public_channel_id != public_channel_id
        or integration.host_channel_id != host_channel_id
    )
    if changed and not created:
        integration.generation += 1
    previous_block = integration.blocked_reason
    integration.enabled = enabled
    integration.public_channel_id = public_channel_id
    integration.host_channel_id = host_channel_id
    integration.blocked_reason = ""
    integration.save()
    if enabled and previous_block:
        # An explicit host save is the recovery boundary after credentials/scopes
        # are fixed. Retry only current-generation failures from that block.
        integration.deliveries.filter(
            generation=integration.generation,
            status=ChatDelivery.Status.FAILED,
            last_error=previous_block,
        ).update(
            status=ChatDelivery.Status.RETRY,
            attempts=0,
            next_attempt_at=timezone.now(),
            last_error="",
        )
    if enabled and (created or changed):
        from .projection import reconcile_report, welcome_link

        for link in integration.links.filter(active=True).select_related("player"):
            if link.epoch == link.player.session_epoch:
                welcome_link(integration, link)
        for report in game.kills.filter(
            status__in=[KillReport.Status.PENDING, KillReport.Status.DISPUTED]
        ):
            reconcile_report(integration, report)
    return integration


@transaction.atomic
def issue_code(host, game_id, player_id):
    if not settings.CHAT_ENABLED:
        raise GameError("Chat is disabled in the application configuration.")
    game = Game.objects.select_for_update().get(pk=game_id, host=host)
    integration = (
        ChatIntegration.objects.select_for_update()
        .filter(game=game, enabled=True, team_id=settings.SLACK_TEAM_ID)
        .first()
    )
    if integration is None:
        raise GameError("Enable Slack for this game first.")
    player = Player.objects.get(pk=player_id, game=game)
    now = timezone.now()
    ChatLinkCode.objects.filter(integration=integration, player=player, used_at=None).update(
        used_at=now
    )
    code = secrets.token_urlsafe(24)
    ChatLinkCode.objects.create(
        integration=integration,
        player=player,
        digest=digest(code),
        epoch=player.session_epoch,
        issued_by=host,
        expires_at=now + timedelta(minutes=10),
    )
    return code


def redeem_locked(integration, user_id, code):
    """Caller owns game/integration locks; receipt and redemption share its transaction."""
    now = timezone.now()
    row = (
        ChatLinkCode.objects.select_for_update()
        .filter(integration=integration, digest=digest(code), used_at=None, expires_at__gt=now)
        .select_related("player")
        .first()
    )
    if (
        row is None
        or row.epoch != row.player.session_epoch
        or row.player.game_id != integration.game_id
    ):
        raise GameError("Invalid or expired linking code. Ask the host for a new one.")
    existing = list(
        ChatLink.objects.select_for_update()
        .filter(integration=integration, active=True)
        .filter(Q(user_id=user_id) | Q(player=row.player))
        .select_related("player")
    )
    same = None
    for link in existing:
        if link.epoch != link.player.session_epoch:
            link.active = False
            link.save(update_fields=["active"])
        elif link.user_id == user_id and link.player_id == row.player_id:
            same = link
        else:
            raise GameError("An active link already exists. Ask the host to revoke it first.")
    link = same or ChatLink.objects.create(
        integration=integration,
        player=row.player,
        user_id=user_id,
        epoch=row.epoch,
        after_seq=event_tail(integration.game),
    )
    row.used_at = now
    row.save(update_fields=["used_at"])
    from .projection import welcome_link

    welcome_link(integration, link)
    return link


@transaction.atomic
def revoke(host, game_id, link_id):
    game = Game.objects.select_for_update().get(pk=game_id, host=host)
    integration = ChatIntegration.objects.select_for_update().get(game=game)
    link = ChatLink.objects.select_for_update().get(pk=link_id, integration=integration)
    link.active = False
    link.save(update_fields=["active"])
    ChatLinkCode.objects.filter(integration=integration, player=link.player, used_at=None).update(
        used_at=timezone.now()
    )
