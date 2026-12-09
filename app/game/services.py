"""All game logic. Views and commands call these; nothing else mutates game state.

Every public function runs in one transaction, locks the game row, writes the
normal tables, and appends GameEvent rows describing what happened.

Ring model: each player in the ring has exactly one active assignment (their
target). A pending (frozen), dead or removed player is out of the ring.
  - remove_from_ring(p): p's hunter inherits p's target.
  - insert_into_ring(p, after=h): p takes h's target, h now targets p.
Kills, rejections, reversals and removals are all built from these two.

Rounds: the game runs in rounds, each with a deadline. When a round ends, alive
players short of the game's kill quota for that round are eliminated ("purged"),
then the game sits in INTERMISSION (no targets, no kills) until the host starts
the next round, which deals a fresh ring.
"""

import random
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone

from .models import Assignment, Game, GameEvent, KillReport, Player, Round

S = Player.Status
K = KillReport.Status
G = Game.Status
OPEN = [K.PENDING, K.DISPUTED]
# datetime-local inputs have minute precision, so allow a kill timestamped up to a minute
# before the round's start (the round may have started at 12:00:40, the kill says 12:00).
ROUND_START_GRACE = timedelta(minutes=1)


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
    """Put player back in the ring right after `after` (or a random ring member).

    Only while a round is running; between rounds the next round's deal includes them.
    """
    if game.status != G.ACTIVE:
        return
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


def _finish(game: Game, winner: Player | None, now: datetime) -> None:
    rnd = game.current_round
    if rnd and rnd.ended_at is None:
        rnd.ended_at = now
        rnd.save(update_fields=["ended_at"])
    game.status = G.FINISHED
    game.winner = winner
    game.save(update_fields=["status", "winner"])
    _emit(game, "GAME_FINISHED", "system", winner=winner.id if winner else None)


def _check_finished(game: Game, now: datetime | None = None) -> None:
    alive = list(game.players.filter(status=S.ALIVE))
    open_reports = game.kills.filter(status__in=OPEN).exists()
    if game.status in (G.ACTIVE, G.INTERMISSION) and len(alive) == 1 and not open_reports:
        _finish(game, alive[0], now or timezone.now())


def _reopen(game: Game, now: datetime | None = None) -> None:
    """A finished game got a player back.

    If the game ended mid-round (someone won) and the round is still on the clock, resume
    it. If the round had been closed (deadline or host), go back to intermission.
    """
    if game.status != G.FINISHED:
        return
    previous_winner = game.winner_id
    now = now or timezone.now()
    rnd = game.current_round
    closed = rnd and game.events.filter(type="ROUND_ENDED", payload__round=rnd.number).exists()
    if rnd and not closed and rnd.ends_at > now:
        rnd.ended_at = None
        rnd.save(update_fields=["ended_at"])
        game.status = G.ACTIVE
    else:
        game.status = G.INTERMISSION
    game.winner = None
    game.save(update_fields=["status", "winner"])
    _emit(game, "GAME_REOPENED", "system", previous_winner=previous_winner, status=game.status)


def _kill_victim(game: Game, report: KillReport, now: datetime) -> None:
    v = report.victim
    v.status = S.DEAD
    v.died_at = report.occurred_at
    v.killed_by = report.killer
    v.out_reason = Player.OutReason.KILLED
    v.out_round = report.round
    v.save(update_fields=["status", "died_at", "killed_by", "out_reason", "out_round"])
    _emit(game, "PLAYER_ELIMINATED", "system", player=v.id, report=report.id, reason="killed")


def _deal_ring(game: Game, event: GameEvent) -> None:
    """Shuffle the alive players into one fresh ring."""
    Assignment.objects.filter(game=game, active=True).update(active=False)
    players = list(game.players.filter(status=S.ALIVE))
    random.shuffle(players)
    for i, p in enumerate(players):
        _assign(game, p, players[(i + 1) % len(players)], Assignment.Source.AUTO, event)


def _new_round(game: Game, ends_at: datetime | None, actor: str, now: datetime) -> Round:
    ends_at = ends_at or now + timedelta(hours=game.round_length_hours)
    if ends_at <= now + timedelta(minutes=1):
        raise GameError("The round deadline must be in the future.")
    prev = game.current_round
    rnd = Round.objects.create(
        game=game, number=(prev.number + 1) if prev else 1, started_at=now, ends_at=ends_at
    )
    game.status = G.ACTIVE
    game.save(update_fields=["status"])
    ev = _emit(game, "ROUND_STARTED", actor, round=rnd.number, ends_at=ends_at.isoformat())
    _deal_ring(game, ev)
    return rnd


def kill_counts(game: Game, rnd: Round | None = None) -> dict[int, int]:
    """Confirmed kills per player id, in one round or the whole game."""
    qs = game.kills.filter(status=K.CONFIRMED)
    if rnd is not None:
        qs = qs.filter(round=rnd)
    return dict(qs.values_list("killer").annotate(n=Count("id")).values_list("killer", "n"))


def _close_round(game: Game, rnd: Round, actor: str, now: datetime) -> list[Player]:
    """End the running round: apply the kill quota, then finish or go to intermission."""
    alive = list(game.players.filter(status=S.ALIVE))
    purged: list[Player] = []
    waived = False
    if game.kill_quota:
        counts = kill_counts(game, rnd)
        short = [p for p in alive if counts.get(p.id, 0) < game.kill_quota]
        # If nobody made quota, purging would end the game with no winner: skip it.
        if len(short) < len(alive):
            purged = short
        else:
            waived = bool(short)

    rnd.ended_at = now
    rnd.save(update_fields=["ended_at"])
    ev = _emit(
        game,
        "ROUND_ENDED",
        actor,
        round=rnd.number,
        purged=[p.id for p in purged],
        quota_waived=waived,
    )
    for p in purged:
        _remove_from_ring(game, p, ev)
        p.status = S.DEAD
        p.died_at = now
        p.out_reason = Player.OutReason.PURGED
        p.out_round = rnd
        p.save(update_fields=["status", "died_at", "out_reason", "out_round"])
        _emit(game, "PLAYER_ELIMINATED", "system", player=p.id, reason="purged")

    remaining = [p for p in alive if p not in purged]
    if len(remaining) <= 1:
        _finish(game, remaining[0] if remaining else None, now)
    else:
        Assignment.objects.filter(game=game, active=True).update(active=False)
        game.status = G.INTERMISSION
        game.save(update_fields=["status"])
    return purged


# ---------- setup ----------


@transaction.atomic
def create_game(host, name: str, **settings) -> Game:
    game = Game.objects.create(host=host, name=name, **settings)
    _emit(game, "GAME_CREATED", f"host:{host.username}", name=name)
    return game


SETTING_LIMITS = {
    "confirm_timeout_min": (1, 24 * 60),
    "report_deadline_min": (1, 24 * 60),
    "round_length_hours": (1, 24 * 14),
    "kill_quota": (0, 10),
}


@transaction.atomic
def update_settings(game: Game, actor: str, **values) -> list[str]:
    """Change game settings. Numbers are range-checked. Returns the names that changed."""
    game = _lock(game.pk)
    if game.status == G.FINISHED:
        raise GameError("Game is finished.")
    changed = []
    for key, raw in values.items():
        if key in SETTING_LIMITS:
            lo, hi = SETTING_LIMITS[key]
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise GameError(f"{key.replace('_', ' ')} must be a whole number.") from None
            if not lo <= value <= hi:
                raise GameError(f"{key.replace('_', ' ')} must be between {lo} and {hi}.")
        elif key == "name":
            value = str(raw).strip()[:200]
            if not value:
                raise GameError("Game name can't be empty.")
        elif key == "rules":
            value = str(raw).strip()[:5000]
        else:
            raise GameError(f"Unknown setting {key!r}.")
        if getattr(game, key) != value:
            setattr(game, key, value)
            changed.append(key)
    if changed:
        game.save(update_fields=changed)
        _emit(game, "SETTINGS_CHANGED", actor, changed=changed)
    return changed


@transaction.atomic
def add_player(game: Game, display_name: str, actor: str) -> Player:
    game = _lock(game.pk)
    if game.status == G.FINISHED:
        raise GameError("Game is finished.")
    if not display_name.strip():
        raise GameError("Name can't be empty.")
    if game.players.filter(display_name__iexact=display_name).exists():
        raise GameError(f"A player named {display_name!r} already exists.")
    p = Player.objects.create(game=game, display_name=display_name)
    ev = _emit(game, "PLAYER_ADDED", actor, player=p.id, name=display_name)
    _insert_into_ring(game, p, None, ev)  # no-op unless a round is running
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
def start_game(
    game: Game, actor: str, ends_at: datetime | None = None, now: datetime | None = None
) -> Round:
    """Start round 1. ends_at defaults to now + the game's round length."""
    now = now or timezone.now()
    game = _lock(game.pk)
    if game.status != G.SETUP:
        raise GameError("Game already started.")
    if game.players.filter(status=S.ALIVE).count() < 2:
        raise GameError("Need at least 2 players.")
    _emit(game, "GAME_STARTED", actor)
    return _new_round(game, ends_at, actor, now)


@transaction.atomic
def start_round(
    game: Game, actor: str, ends_at: datetime | None = None, now: datetime | None = None
) -> Round:
    """Start the next round from intermission, with a freshly shuffled ring."""
    now = now or timezone.now()
    game = _lock(game.pk)
    if game.status != G.INTERMISSION:
        raise GameError("You can only start a round between rounds.")
    return _new_round(game, ends_at, actor, now)


@transaction.atomic
def end_round(game: Game, actor: str, now: datetime | None = None) -> list[Player]:
    """End the running round now (host), applying the kill quota. Returns who was purged."""
    now = now or timezone.now()
    game = _lock(game.pk)
    if game.status != G.ACTIVE:
        raise GameError("No round is running.")
    if game.kills.filter(status__in=OPEN).exists():
        raise GameError("Resolve the open kill reports before ending the round.")
    return _close_round(game, game.current_round, actor, now)


@transaction.atomic
def extend_round(game: Game, actor: str, ends_at: datetime, now: datetime | None = None) -> None:
    """Move the running round's deadline (earlier or later, but not into the past)."""
    now = now or timezone.now()
    game = _lock(game.pk)
    if game.status != G.ACTIVE:
        raise GameError("No round is running.")
    if ends_at <= now + timedelta(minutes=1):
        raise GameError("The round deadline must be in the future.")
    rnd = game.current_round
    rnd.ends_at = ends_at
    rnd.save(update_fields=["ends_at"])
    _emit(game, "ROUND_DEADLINE_CHANGED", actor, round=rnd.number, ends_at=ends_at.isoformat())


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


@transaction.atomic
def revive_player(player: Player, actor: str) -> None:
    """Bring back a player purged for missing quota (killed players: reverse the kill)."""
    game = _lock(player.game_id)
    player.refresh_from_db()
    if player.status != S.DEAD or player.out_reason != Player.OutReason.PURGED:
        raise GameError("Only players eliminated for missing the kill quota can be revived.")
    player.status = S.ALIVE
    player.died_at = None
    player.out_reason = ""
    player.out_round = None
    player.save(update_fields=["status", "died_at", "out_reason", "out_round"])
    ev = _emit(game, "PLAYER_REVIVED", actor, player=player.id)
    _reopen(game)
    _insert_into_ring(game, player, None, ev)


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
    if game.status == G.INTERMISSION:
        raise GameError("It's between rounds. Kills don't count until the next round starts.")
    if game.status != G.ACTIVE:
        raise GameError("Game is not active.")
    rnd = game.current_round
    if rnd and now >= rnd.ends_at:
        raise GameError(f"Round {rnd.number} is over. Kills after the deadline don't count.")
    if victim.game_id != game.id or victim.pk == killer.pk:
        raise GameError("Invalid victim.")
    if killer.status != S.ALIVE:
        raise GameError("You can't report kills right now.")
    if occurred_at > now + timedelta(minutes=1):
        raise GameError("Kill time is in the future.")
    if rnd and occurred_at < rnd.started_at - ROUND_START_GRACE:
        raise GameError(f"That's before round {rnd.number} started.")

    flags = []
    if now - occurred_at > timedelta(minutes=game.report_deadline_min):
        flags.append("late")
    if current_target(killer) != victim:
        flags.append("not_target")

    report = KillReport.objects.create(
        game=game,
        round=rnd,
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
                _emit(
                    game,
                    "KILL_FLAGS_CHANGED",
                    "system",
                    report=other.pk,
                    victim=victim.pk,
                    flags=other.flags,
                )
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
    v.out_reason = ""
    v.out_round = None
    v.save(update_fields=["status", "died_at", "killed_by", "out_reason", "out_round"])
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
def respond_as_player(player: Player, report_id: int, action: str) -> KillReport:
    """Authorize a Slack victim response without changing website adjudication.

    The Slack caller authenticates and binds the player before this call. Recheck
    their epoch, report and current victim state under the game lock because old
    Slack cards can remain visible after the host edits the game. The website and
    host keep their original confirm_kill/dispute_kill behavior.
    """
    epoch = player.session_epoch
    game = _lock(player.game_id)
    player.refresh_from_db()
    if player.session_epoch != epoch or player.game_id != game.pk:
        raise GameError("Your player session changed. Sign in or link your account again.")
    if action not in ("confirm", "dispute"):
        raise GameError("Invalid report response.")
    report = (
        game.kills.select_related("killer", "round").filter(pk=report_id, victim=player).first()
    )
    if report is None:
        raise GameError("This report is not available to this player.")
    if report.killer.game_id != game.pk or (report.round_id and report.round.game_id != game.pk):
        raise GameError("This report needs host review before responding in Slack.")
    if report.status != K.PENDING or report.flags:
        raise GameError("This report is resolved or needs host review.")
    actor = f"player:{player.pk}"
    if action == "confirm":
        # These guards belong to the optional Slack boundary. Applying them in
        # _confirm would also restrict the original host, website and timer APIs.
        competing = game.kills.filter(
            victim=player, applied=True, status__in=[*OPEN, K.CONFIRMED]
        ).exclude(pk=report.pk)
        if competing.exists():
            raise GameError("Resolve the existing applied claim before confirming this report.")
        if report.applied:
            if player.status != S.PENDING:
                raise GameError("The victim is no longer pending under this report.")
        elif player.status != S.ALIVE:
            raise GameError("The victim must be alive before this claim can be applied.")
        _confirm(game, report, actor, timezone.now())
    else:
        dispute_kill(report, actor)
        report.refresh_from_db()
    return report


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
    qs = KillReport.objects.filter(status=K.PENDING, game__status=G.ACTIVE)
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


def end_expired_rounds(now: datetime | None = None, game: Game | None = None) -> int:
    """End rounds whose deadline passed. A round with open kill reports waits for them
    (pending ones auto-confirm; disputed ones need the host). Safe to run repeatedly."""
    now = now or timezone.now()
    qs = Round.objects.filter(ended_at__isnull=True, ends_at__lte=now, game__status=G.ACTIVE)
    if game is not None:
        qs = qs.filter(game=game)
    count = 0
    for rnd in qs:
        with transaction.atomic():
            g = _lock(rnd.game_id)
            rnd.refresh_from_db()
            current = g.current_round
            if (
                g.status == G.ACTIVE
                and current is not None
                and current.pk == rnd.pk
                and rnd.ended_at is None
                and not g.kills.filter(status__in=OPEN).exists()
            ):
                _close_round(g, rnd, "system:deadline", now)
                count += 1
    return count


def run_due_jobs(now: datetime | None = None, game: Game | None = None) -> dict[str, int]:
    """Everything time-based: auto-confirm stale reports, then end overdue rounds.
    The tick service runs this every minute; pages also run it for their own game."""
    now = now or timezone.now()
    return {
        "auto_confirmed": auto_confirm_expired(now, game),
        "rounds_ended": end_expired_rounds(now, game),
    }
