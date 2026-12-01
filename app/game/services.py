"""All game logic. Views and commands call these; nothing else mutates game state.

Every public function runs in one transaction, locks the game row, writes the
normal tables, and appends GameEvent rows describing what happened.

Ring model: each player in the ring has exactly one active assignment (their
target). A pending (frozen), dead or removed player is out of the ring.
  - remove_from_ring(p): p's hunter inherits p's target.
  - insert_into_ring(p, after=h): p takes h's target, h now targets p.
Kills, rejections, reversals and removals are all built from these two.
"""

import random
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .models import Assignment, Game, GameEvent, KillReport, Player

S = Player.Status
K = KillReport.Status


class GameError(Exception):
    """A request the rules don't allow (shown to the user)."""


# ---------- helpers ----------


def _lock(game_id: int) -> Game:
    return Game.objects.select_for_update().get(pk=game_id)


def _emit(game: Game, type_: str, actor: str, **payload) -> GameEvent:
    last = game.events.aggregate(m=Max("seq"))["m"] or 0
    return GameEvent.objects.create(
        game=game, seq=last + 1, type=type_, actor=actor, payload=payload
    )


def current_target(player: Player) -> Player | None:
    a = player.hunting.filter(active=True).select_related("target").first()
    return a.target if a else None


def _assign(game, hunter, target, source, event) -> None:
    Assignment.objects.create(
        game=game, hunter=hunter, target=target, source=source, created_by_event=event
    )
    _emit(game, "TARGET_ASSIGNED", "system", hunter=hunter.id, target=target.id, source=source)


def _remove_from_ring(game: Game, player: Player, event: GameEvent) -> Player | None:
    """Take player out of the ring. Returns their hunter (who inherited), if any."""
    own = player.hunting.filter(active=True).first()
    incoming = Assignment.objects.filter(target=player, active=True).first()
    for a in (own, incoming):
        if a:
            a.active = False
            a.save(update_fields=["active"])
    hunter = incoming.hunter if incoming else None
    if hunter and own and own.target_id != hunter.id:
        _assign(game, hunter, own.target, Assignment.Source.INHERITED, event)
    return hunter


def _insert_into_ring(game: Game, player: Player, after: Player | None, event) -> None:
    """Put player back in the ring right after `after` (or a random ring member)."""
    in_ring = [
        p
        for p in game.players.filter(status=S.ALIVE).exclude(pk=player.pk)
        if p.hunting.filter(active=True).exists()
    ]
    if after is not None:
        after.refresh_from_db()
        if after.status != S.ALIVE:
            after = None
    if after is None:
        # A lone survivor has no target but is still the ring.
        alive = list(game.players.filter(status=S.ALIVE).exclude(pk=player.pk))
        after = random.choice(in_ring or alive) if (in_ring or alive) else None
    if after is None:
        return
    link = after.hunting.filter(active=True).first()
    if link:
        link.active = False
        link.save(update_fields=["active"])
        nxt = link.target
    else:
        nxt = after
    _assign(game, after, player, Assignment.Source.MANUAL, event)
    _assign(game, player, nxt, Assignment.Source.MANUAL, event)


def _check_finished(game: Game) -> None:
    alive = list(game.players.filter(status=S.ALIVE))
    open_reports = game.kills.filter(status__in=[K.PENDING, K.DISPUTED]).exists()
    if game.status == Game.Status.ACTIVE and len(alive) == 1 and not open_reports:
        game.status = Game.Status.FINISHED
        game.winner = alive[0]
        game.save(update_fields=["status", "winner"])
        _emit(game, "GAME_FINISHED", "system", winner=alive[0].id)


def _reopen(game: Game) -> None:
    if game.status == Game.Status.FINISHED:
        game.status = Game.Status.ACTIVE
        game.winner = None
        game.save(update_fields=["status", "winner"])


def _kill_victim(game: Game, report: KillReport, now: datetime) -> None:
    v = report.victim
    v.status = S.DEAD
    v.died_at = report.occurred_at
    v.killed_by = report.killer
    v.save(update_fields=["status", "died_at", "killed_by"])
    _emit(game, "PLAYER_ELIMINATED", "system", player=v.id, report=report.id)


# ---------- setup ----------


@transaction.atomic
def create_game(host, name: str, **settings) -> Game:
    game = Game.objects.create(host=host, name=name, **settings)
    _emit(game, "GAME_CREATED", f"host:{host.username}", name=name)
    return game


@transaction.atomic
def add_player(game: Game, display_name: str, actor: str) -> Player:
    game = _lock(game.pk)
    if game.status == Game.Status.FINISHED:
        raise GameError("Game is finished.")
    if game.players.filter(display_name__iexact=display_name).exists():
        raise GameError(f"A player named {display_name!r} already exists.")
    p = Player.objects.create(game=game, display_name=display_name)
    ev = _emit(game, "PLAYER_ADDED", actor, player=p.id, name=display_name)
    if game.status == Game.Status.ACTIVE:
        _insert_into_ring(game, p, None, ev)
    return p


# ---------- player login (display name + optional PIN) ----------

PIN_MIN, PIN_MAX = 4, 8
MAX_PIN_ATTEMPTS = 5
LOCKOUT = timedelta(minutes=15)


def login_player(game: Game, name: str, pin: str, now: datetime | None = None) -> Player:
    """Check a login. Returns the player or raises GameError with a message to show.

    No PIN set: the name alone logs in (the player is then offered to set one).
    PIN set: it must match; 5 wrong tries lock the account for 15 minutes.
    """
    now = now or timezone.now()
    with transaction.atomic():
        player = game.players.select_for_update().filter(display_name__iexact=name.strip()).first()
        if player is None:
            raise GameError("No player with that name in this game.")
        if not player.has_pin:
            return player
        if player.locked_until and player.locked_until > now:
            raise GameError("Too many wrong PINs. Try again later or ask the host to reset it.")
        if player.check_pin(pin):
            if player.failed_pin_attempts:
                player.failed_pin_attempts = 0
                player.locked_until = None
                player.save(update_fields=["failed_pin_attempts", "locked_until"])
            return player
        player.failed_pin_attempts += 1
        if player.failed_pin_attempts >= MAX_PIN_ATTEMPTS:
            player.failed_pin_attempts = 0
            player.locked_until = now + LOCKOUT
        player.save(update_fields=["failed_pin_attempts", "locked_until"])
    raise GameError("Wrong PIN.")


@transaction.atomic
def set_pin(player: Player, pin: str, actor: str) -> None:
    """Set the player's PIN. Signs out every other session for this player."""
    if not (pin.isdigit() and PIN_MIN <= len(pin) <= PIN_MAX):
        raise GameError(f"PIN must be {PIN_MIN}–{PIN_MAX} digits.")
    game = _lock(player.game_id)
    player.refresh_from_db()
    player.set_pin_hash(pin)
    player.session_epoch += 1
    player.failed_pin_attempts = 0
    player.locked_until = None
    player.save(update_fields=["pin_hash", "session_epoch", "failed_pin_attempts", "locked_until"])
    _emit(game, "PIN_SET", actor, player=player.id)


@transaction.atomic
def reset_pin(player: Player, actor: str) -> None:
    """Host clears a PIN (forgotten or compromised) and signs out all the player's sessions."""
    game = _lock(player.game_id)
    player.refresh_from_db()
    player.set_pin_hash(None)
    player.session_epoch += 1
    player.failed_pin_attempts = 0
    player.locked_until = None
    player.save(update_fields=["pin_hash", "session_epoch", "failed_pin_attempts", "locked_until"])
    _emit(game, "PIN_RESET", actor, player=player.id)


@transaction.atomic
def start_game(game: Game, actor: str) -> None:
    game = _lock(game.pk)
    if game.status != Game.Status.SETUP:
        raise GameError("Game already started.")
    players = list(game.players.filter(status=S.ALIVE))
    if len(players) < 2:
        raise GameError("Need at least 2 players.")
    random.shuffle(players)
    game.status = Game.Status.ACTIVE
    game.save(update_fields=["status"])
    ev = _emit(game, "GAME_STARTED", actor, order=[p.id for p in players])
    for i, p in enumerate(players):
        _assign(game, p, players[(i + 1) % len(players)], Assignment.Source.AUTO, ev)


@transaction.atomic
def remove_player(player: Player, actor: str) -> None:
    game = _lock(player.game_id)
    player.refresh_from_db()
    if player.status in (S.DEAD, S.REMOVED):
        raise GameError("Player is already out.")
    ev = _emit(game, "PLAYER_REMOVED", actor, player=player.id)
    _remove_from_ring(game, player, ev)
    player.status = S.REMOVED
    player.save(update_fields=["status"])
    _check_finished(game)


# ---------- kills ----------


@transaction.atomic
def report_kill(
    killer: Player,
    victim: Player,
    occurred_at: datetime,
    location_text: str = "",
    now: datetime | None = None,
) -> KillReport:
    now = now or timezone.now()
    game = _lock(killer.game_id)
    killer.refresh_from_db()
    victim.refresh_from_db()
    if game.status != Game.Status.ACTIVE:
        raise GameError("Game is not active.")
    if victim.game_id != game.id or victim.pk == killer.pk:
        raise GameError("Invalid victim.")
    if killer.status != S.ALIVE:
        raise GameError("You can't report kills right now.")
    if occurred_at > now + timedelta(minutes=1):
        raise GameError("Kill time is in the future.")

    flags = []
    if now - occurred_at > timedelta(minutes=game.report_deadline_min):
        flags.append("late")
    if current_target(killer) != victim:
        flags.append("not_target")

    report = KillReport.objects.create(
        game=game,
        killer=killer,
        victim=victim,
        occurred_at=occurred_at,
        reported_at=now,
        location_text=location_text,
        flags=flags,
    )
    ev = _emit(
        game,
        "KILL_REPORTED",
        f"player:{killer.id}",
        report=report.id,
        killer=killer.id,
        victim=victim.id,
        occurred_at=occurred_at.isoformat(),
        flags=flags,
    )

    if victim.status != S.ALIVE:
        # Someone already claimed (or the victim is out). Flag everything; host decides.
        report.flags = [*flags, "conflict"]
        report.status = K.DISPUTED
        report.save(update_fields=["flags", "status"])
        for other in game.kills.filter(victim=victim, status__in=[K.PENDING, K.DISPUTED]):
            if "conflict" not in other.flags:
                other.flags = [*other.flags, "conflict"]
                other.save(update_fields=["flags"])
        return report

    report.victim_hunter = _remove_from_ring(game, victim, ev)
    report.applied = True
    report.save(update_fields=["victim_hunter", "applied"])
    victim.status = S.PENDING
    victim.save(update_fields=["status"])
    return report


def _confirm(game: Game, report: KillReport, actor: str, now: datetime) -> None:
    report.status = K.CONFIRMED
    report.save(update_fields=["status"])
    _emit(game, "KILL_CONFIRMED", actor, report=report.id)
    v = report.victim
    v.refresh_from_db()
    if report.applied:
        _kill_victim(game, report, now)
    elif v.status == S.ALIVE:
        # A conflicting claim the host chose to uphold: apply it now.
        ev = _emit(game, "KILL_APPLIED", actor, report=report.id)
        report.victim_hunter = _remove_from_ring(game, v, ev)
        report.applied = True
        report.save(update_fields=["victim_hunter", "applied"])
        _kill_victim(game, report, now)
    _check_finished(game)


def _undo_applied(game: Game, report: KillReport, ev: GameEvent) -> None:
    """Put the victim of an applied report back in the ring as alive."""
    v = report.victim
    v.refresh_from_db()
    v.status = S.ALIVE
    v.died_at = None
    v.killed_by = None
    v.save(update_fields=["status", "died_at", "killed_by"])
    _emit(game, "PLAYER_REVIVED", "system", player=v.id, report=report.id)
    _reopen(game)
    _insert_into_ring(game, v, report.victim_hunter, ev)


@transaction.atomic
def confirm_kill(report: KillReport, actor: str, now: datetime | None = None) -> None:
    game = _lock(report.game_id)
    report.refresh_from_db()
    if report.status not in (K.PENDING, K.DISPUTED):
        raise GameError("Report is not open.")
    _confirm(game, report, actor, now or timezone.now())


@transaction.atomic
def dispute_kill(report: KillReport, actor: str) -> None:
    game = _lock(report.game_id)
    report.refresh_from_db()
    if report.status != K.PENDING:
        raise GameError("Only pending reports can be disputed.")
    report.status = K.DISPUTED
    report.save(update_fields=["status"])
    _emit(game, "KILL_DISPUTED", actor, report=report.id)


@transaction.atomic
def reject_kill(report: KillReport, actor: str) -> None:
    game = _lock(report.game_id)
    report.refresh_from_db()
    if report.status not in (K.PENDING, K.DISPUTED):
        raise GameError("Report is not open.")
    report.status = K.REJECTED
    report.save(update_fields=["status"])
    ev = _emit(game, "KILL_REJECTED", actor, report=report.id)
    if report.applied:
        report.applied = False
        report.save(update_fields=["applied"])
        _undo_applied(game, report, ev)
    _check_finished(game)


@transaction.atomic
def reverse_kill(report: KillReport, actor: str) -> None:
    game = _lock(report.game_id)
    report.refresh_from_db()
    if report.status != K.CONFIRMED:
        raise GameError("Only confirmed kills can be reversed.")
    report.status = K.REVERSED
    report.save(update_fields=["status"])
    ev = _emit(game, "KILL_REVERSED", actor, report=report.id)
    if report.applied:
        report.applied = False
        report.save(update_fields=["applied"])
        _undo_applied(game, report, ev)


@transaction.atomic
def purge_game(game: Game) -> None:
    """Delete a game and all its data, events included (privacy: spec's risk table)."""
    from django.db import connection

    with connection.cursor() as c:
        c.execute("SET LOCAL assassins.allow_purge = 'on'")
    Game.objects.filter(pk=game.pk).delete()


def auto_confirm_expired(now: datetime | None = None, game: Game | None = None) -> int:
    """Confirm pending reports past the game's timeout. Safe to run repeatedly."""
    now = now or timezone.now()
    qs = KillReport.objects.filter(status=K.PENDING, game__status=Game.Status.ACTIVE)
    if game is not None:
        qs = qs.filter(game=game)
    count = 0
    for report in qs.select_related("game"):
        if now - report.reported_at < timedelta(minutes=report.game.confirm_timeout_min):
            continue
        with transaction.atomic():
            g = _lock(report.game_id)
            report.refresh_from_db()
            if report.status == K.PENDING:
                _confirm(g, report, "system:timeout", now)
                count += 1
    return count
