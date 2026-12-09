"""Shared current-state reads. A stored assignment alone is not permission to show it."""

from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from game import services
from game.models import Game, KillReport, Player


def page_url(game_id, *, host=False, public=False):
    path = (
        f"/host/games/{game_id}/" if host else (f"/g/{game_id}/" if public else f"/g/{game_id}/me/")
    )
    return settings.PUBLIC_BASE_URL.rstrip("/") + path


def local_time(value, game):
    return (
        value.astimezone(ZoneInfo(game.timezone)).strftime("%b %d, %Y %I:%M %p %Z")
        if value
        else None
    )


def mission_snapshot(player, now=None):
    now = now or timezone.now()
    player.refresh_from_db()
    game = Game.objects.get(pk=player.game_id)
    rnd = game.current_round
    eligible = (
        game.status == Game.Status.ACTIVE
        and player.status == Player.Status.ALIVE
        and rnd
        and rnd.ended_at is None
        and rnd.ends_at > now
    )
    target = services.current_target(player) if eligible else None
    if target is not None and target.game_id != game.pk:
        # Preserve the original editable admin, but never expose another game's
        # player through a cross-game assignment entered there.
        target = None
    confirmed = services.kill_counts(game, rnd).get(player.pk, 0) if rnd else 0
    pending = (
        player.kills_made.filter(
            round=rnd, status__in=[KillReport.Status.PENDING, KillReport.Status.DISPUTED]
        ).count()
        if rnd
        else 0
    )
    return {
        "game_id": game.pk,
        "game_name": game.name,
        "status": player.status,
        "game_status": game.status,
        "round_number": rnd.number if rnd else None,
        "target": target.display_name if target else None,
        "deadline": local_time(rnd.ends_at, game) if rnd else None,
        "confirmed": confirmed,
        "pending": pending,
        "quota": game.kill_quota,
        "url": page_url(game.pk),
    }


def public_snapshot(game, event_type=""):
    game.refresh_from_db()
    rnd = game.current_round
    winner = game.winner if game.winner_id else None
    if winner is not None and winner.game_id != game.pk:
        winner = None
    return {
        "game_id": game.pk,
        "game_name": game.name,
        "status": game.status,
        "round_number": rnd.number if rnd else None,
        "deadline": local_time(rnd.ends_at, game) if rnd else None,
        "alive": game.players.filter(status=Player.Status.ALIVE).count(),
        "pending": game.players.filter(status=Player.Status.PENDING).count(),
        "dead": game.players.filter(status=Player.Status.DEAD).count(),
        "winner": winner.display_name if winner else None,
        "url": page_url(game.pk, public=True),
        "event_type": event_type,
    }
