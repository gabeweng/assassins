from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import connection
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import services as svc
from .models import Game, KillReport, Player

OPEN = [KillReport.Status.PENDING, KillReport.Status.DISPUTED]


def _parse_local(value: str, game: Game) -> datetime:
    """A datetime-local form value, read in the game's timezone."""
    return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(game.timezone))


def _round_context(game: Game) -> dict:
    """What every page shows about the current round."""
    rnd = game.current_round
    overdue = bool(rnd and game.status == Game.Status.ACTIVE and rnd.ends_at <= timezone.now())
    return {
        "round": rnd,
        "round_overdue": overdue,  # deadline passed, waiting on open reports
        "open_count": game.kills.filter(status__in=OPEN).count() if overdue else 0,
    }


def _feed(game: Game, limit: int = 15) -> list[dict]:
    """Recent eliminations, newest first: confirmed kills and quota purges."""
    items = [
        {"when": k.occurred_at, "round": k.round, "killer": k.killer, "victim": k.victim}
        for k in game.kills.filter(status=KillReport.Status.CONFIRMED).select_related(
            "killer", "victim", "round"
        )[:limit]
    ]
    items += [
        {"when": p.died_at, "round": p.out_round, "killer": None, "victim": p}
        for p in game.players.filter(out_reason=Player.OutReason.PURGED).select_related("out_round")
    ]
    return sorted(items, key=lambda i: i["when"], reverse=True)[:limit]


# ---------- infra ----------


def healthz(request):
    with connection.cursor() as c:
        c.execute("SELECT 1")
    return JsonResponse({"ok": True})


# ---------- public ----------


def _alive_context(game):
    svc.run_due_jobs(game=game)
    game.refresh_from_db()
    order = {"alive": 0, "pending": 1, "dead": 2, "removed": 3}
    kills = svc.kill_counts(game)
    players = [p for p in game.players.select_related("killed_by", "out_round")]
    for p in players:
        p.kills = kills.get(p.pk, 0)
    # Alive first, most kills first; then the dead, most recently out first.
    players.sort(
        key=lambda p: (
            order[p.status],
            -p.kills,
            -(p.died_at.timestamp() if p.died_at else 0),
            p.display_name.lower(),
        )
    )
    counts = {s: sum(p.status == s for p in players) for s in order}
    return {
        "game": game,
        "players": [p for p in players if p.status != "removed"],
        "counts": counts,
        "feed": _feed(game),
        **_round_context(game),
    }


def alive_list(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    return render(request, "game/alive.html", _alive_context(game))


def alive_list_partial(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    return render(request, "game/_alive_table.html", _alive_context(game))


# ---------- player (display name + optional PIN) ----------

SESSION_KEY = "players"  # {game_id: [player_id, session_epoch]}


def _sign_in(request, player: Player) -> None:
    request.session.cycle_key()  # new session id on login (session fixation)
    logins = request.session.get(SESSION_KEY, {})
    logins[str(player.game_id)] = [player.pk, player.session_epoch]
    request.session[SESSION_KEY] = logins


def _current_player(request, game_id) -> Player | None:
    entry = request.session.get(SESSION_KEY, {}).get(str(game_id))
    if not entry:
        return None
    player = Player.objects.select_related("game").filter(pk=entry[0], game_id=game_id).first()
    if player is None or player.session_epoch != entry[1]:
        return None  # PIN was set or reset since this login
    return player


def player_required(view):
    @wraps(view)
    def wrapper(request, game_id, *args, **kwargs):
        player = _current_player(request, game_id)
        if player is None:
            return redirect("player_login", game_id=game_id)
        return view(request, player, *args, **kwargs)

    return wrapper


def player_login(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    if request.method == "POST":
        try:
            player = svc.login_player(
                game, request.POST.get("name", ""), request.POST.get("pin", "")
            )
        except svc.GameError as e:
            messages.error(request, str(e))
        else:
            _sign_in(request, player)
            if not player.has_pin:
                return redirect("player_pin", game_id=game.pk)
            return redirect("player_home", game_id=game.pk)
    return render(
        request, "game/player_login.html", {"game": game, "name": request.POST.get("name", "")}
    )


@require_POST
def player_logout(request, game_id):
    logins = request.session.get(SESSION_KEY, {})
    logins.pop(str(game_id), None)
    request.session[SESSION_KEY] = logins
    return redirect("player_login", game_id=game_id)


@player_required
def player_pin(request, player):
    if request.method == "POST":
        pin, again = request.POST.get("pin", ""), request.POST.get("pin_again", "")
        try:
            if pin != again:
                raise svc.GameError("PINs don't match.")
            svc.set_pin(player, pin, f"player:{player.id}")
        except svc.GameError as e:
            messages.error(request, str(e))
        else:
            player.refresh_from_db()
            _sign_in(request, player)  # keep this session; others are now signed out
            messages.success(request, "PIN set. You'll need it to log in from now on.")
            return redirect("player_home", game_id=player.game_id)
    return render(request, "game/player_pin.html", {"player": player, "game": player.game})


@player_required
def player_home(request, player):
    game = player.game
    svc.run_due_jobs(game=game)
    game.refresh_from_db()
    player.refresh_from_db()
    tz = ZoneInfo(game.timezone)
    rc = _round_context(game)
    round_kills = svc.kill_counts(game, rc["round"]).get(player.pk, 0) if rc["round"] else 0
    pending_round_kills = (
        player.kills_made.filter(round=rc["round"], status__in=OPEN).count() if rc["round"] else 0
    )
    return render(
        request,
        "game/player.html",
        {
            "player": player,
            "game": game,
            "target": svc.current_target(player),
            "others": game.players.filter(status=Player.Status.ALIVE)
            .exclude(pk=player.pk)
            .order_by("display_name"),
            "against_me": player.kills_suffered.filter(status__in=OPEN).select_related("killer"),
            "my_reports": player.kills_made.select_related("victim", "round")[:10],
            "total_kills": svc.kill_counts(game).get(player.pk, 0),
            "round_kills": round_kills,
            "pending_round_kills": pending_round_kills,
            "needs_kill": (
                game.status == Game.Status.ACTIVE
                and player.status == Player.Status.ALIVE
                and game.kill_quota
                and round_kills < game.kill_quota
            ),
            "alive_count": game.players.filter(status=Player.Status.ALIVE).count(),
            "now_local": timezone.now().astimezone(tz).strftime("%Y-%m-%dT%H:%M"),
            **rc,
        },
    )


@require_POST
@player_required
def player_report(request, player):
    try:
        victim = player.game.players.get(pk=request.POST["victim"])
        when = request.POST.get("occurred_at", "").strip()
        occurred = _parse_local(when, player.game) if when else timezone.now()
        svc.report_kill(player, victim, occurred, request.POST.get("location", "")[:200])
        messages.success(request, f"Kill on {victim} reported. Waiting for confirmation.")
    except (svc.GameError, Player.DoesNotExist, KeyError, ValueError) as e:
        messages.error(request, str(e) or "Invalid report.")
    return redirect("player_home", game_id=player.game_id)


@require_POST
@player_required
def player_respond(request, player, report_id, action):
    report = get_object_or_404(KillReport, pk=report_id, victim=player)
    actor = f"player:{player.id}"
    try:
        if action == "confirm":
            svc.confirm_kill(report, actor)
            messages.info(request, "You confirmed the kill. Thanks for playing!")
        elif action == "dispute":
            svc.dispute_kill(report, actor)
            messages.info(request, "Disputed. The host will decide.")
        else:
            raise Http404
    except svc.GameError as e:
        messages.error(request, str(e))
    return redirect("player_home", game_id=player.game_id)


# ---------- host ----------


def _host_game(request, game_id) -> Game:
    return get_object_or_404(Game, pk=game_id, host=request.user)


@login_required
def host_home(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        if name:
            game = svc.create_game(request.user, name)
            return redirect("host_game", game_id=game.pk)
    games = (
        Game.objects.filter(host=request.user)
        .annotate(
            total=Count("players"),
            alive=Count("players", filter=Q(players__status=Player.Status.ALIVE)),
        )
        .order_by("-created_at")
    )
    return render(request, "game/host_home.html", {"games": games})


@login_required
def host_game(request, game_id):
    game = _host_game(request, game_id)
    svc.run_due_jobs(game=game)
    game.refresh_from_db()
    rc = _round_context(game)
    kills = svc.kill_counts(game)
    round_kills = svc.kill_counts(game, rc["round"]) if rc["round"] else {}
    order = {"alive": 0, "pending": 1, "dead": 2, "removed": 3}
    players = sorted(
        game.players.select_related("killed_by", "out_round"),
        key=lambda p: (order[p.status], p.display_name.lower()),
    )
    for p in players:
        p.target = svc.current_target(p)
        p.kills = kills.get(p.pk, 0)
        p.round_kills = round_kills.get(p.pk, 0)
    short = (
        [p for p in players if p.status == Player.Status.ALIVE and p.round_kills < game.kill_quota]
        if game.status == Game.Status.ACTIVE and game.kill_quota
        else []
    )
    tz = ZoneInfo(game.timezone)
    rnd = rc["round"]
    suggested_end = (
        rnd.ends_at if rnd and game.status == Game.Status.ACTIVE else None
    ) or timezone.now() + timedelta(hours=game.round_length_hours)
    return render(
        request,
        "game/host_game.html",
        {
            "game": game,
            "players": players,
            "short": short,
            "counts": {s: sum(p.status == s for p in players) for s in order},
            "open_reports": game.kills.filter(status__in=OPEN).select_related("killer", "victim"),
            "closed_reports": game.kills.exclude(status__in=OPEN).select_related(
                "killer", "victim", "round"
            )[:50],
            "events": game.events.order_by("-seq")[:40],
            "chat_enabled": settings.CHAT_ENABLED,
            "public_url": request.build_absolute_uri(f"/g/{game.pk}/"),
            "login_url": request.build_absolute_uri(f"/g/{game.pk}/login"),
            "suggested_end_local": suggested_end.astimezone(tz).strftime("%Y-%m-%dT%H:%M"),
            **rc,
        },
    )


@login_required
@require_POST
def host_action(request, game_id, action):
    game = _host_game(request, game_id)
    actor = f"host:{request.user.username}"
    try:
        if action == "add_players":
            added = []
            for name in request.POST.get("names", "").splitlines():
                if name.strip():
                    added.append(str(svc.add_player(game, name.strip()[:100], actor)))
            if added:
                messages.success(request, f"Added {', '.join(added)}.")
        elif action in ("start", "start_round", "extend_round"):
            raw = request.POST.get("ends_at", "").strip()
            ends_at = _parse_local(raw, game) if raw else None
            if action == "start":
                svc.start_game(game, actor, ends_at)
                messages.success(request, "Round 1 is on. Targets are out.")
            elif action == "start_round":
                rnd = svc.start_round(game, actor, ends_at)
                messages.success(request, f"Round {rnd.number} is on. Fresh targets are out.")
            else:
                if ends_at is None:
                    raise svc.GameError("Pick a new deadline.")
                svc.extend_round(game, actor, ends_at)
                messages.success(request, "Deadline updated.")
        elif action == "end_round":
            purged = svc.end_round(game, actor)
            messages.success(
                request,
                "Round over."
                + (f" Out for missing quota: {', '.join(map(str, purged))}." if purged else ""),
            )
        elif action == "settings":
            fields = [
                "name",
                "rules",
                "confirm_timeout_min",
                "report_deadline_min",
                "round_length_hours",
                "kill_quota",
            ]
            changed = svc.update_settings(
                game, actor, **{f: request.POST[f] for f in fields if f in request.POST}
            )
            messages.success(request, "Settings saved." if changed else "No changes.")
        elif action in ("remove", "reset_pin", "revive"):
            player = get_object_or_404(Player, pk=request.POST["player"], game=game)
            if action == "remove":
                svc.remove_player(player, actor)
            elif action == "revive":
                svc.revive_player(player, actor)
                messages.success(request, f"{player} is back in.")
            else:
                svc.reset_pin(player, actor)
                messages.success(
                    request,
                    f"{player}'s PIN is cleared and they're signed out. "
                    "They can log in with their name and set a new one.",
                )
        elif action in ("confirm", "reject", "reverse"):
            report = get_object_or_404(KillReport, pk=request.POST["report"], game=game)
            {"confirm": svc.confirm_kill, "reject": svc.reject_kill, "reverse": svc.reverse_kill}[
                action
            ](report, actor)
        else:
            raise Http404
    except ValueError:
        messages.error(request, "That date doesn't look right.")
    except svc.GameError as e:
        messages.error(request, str(e))
    return redirect("host_game", game_id=game.pk)


def robots(request):
    return HttpResponse("User-agent: *\nDisallow: /\n", content_type="text/plain")
