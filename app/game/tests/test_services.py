from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from freezegun import freeze_time

from game import services as svc
from game.models import Game, GameEvent, KillReport, Player

S = Player.Status
K = KillReport.Status
HOST = "host:h"


@pytest.fixture
def game(db):
    host = User.objects.create_user("h", password="x" * 10)
    return svc.create_game(host, "Test")


@pytest.fixture(autouse=True)
def _ordered_shuffle(monkeypatch):
    """start_game's ring follows insertion order, so tests can name it."""
    monkeypatch.setattr(svc.random, "shuffle", lambda xs: xs.sort(key=lambda p: p.pk))


def make_ring(game, names):
    """Add players and start the game with ring order names[0]→names[1]→…"""
    players = [svc.add_player(game, n, HOST) for n in names]
    svc.start_game(game, HOST)
    return {p.display_name: p for p in players}


def tgt(p):
    p.refresh_from_db()
    t = svc.current_target(p)
    return t.display_name if t else None


def status(p):
    p.refresh_from_db()
    return p.status


def test_start_builds_ring(game):
    ps = make_ring(game, ["a", "b", "c"])
    assert [tgt(ps[n]) for n in "abc"] == ["b", "c", "a"]


def test_kill_inherits_and_freezes(game):
    ps = make_ring(game, ["a", "b", "c", "d"])
    r = svc.report_kill(ps["a"], ps["b"], timezone.now())
    assert r.flags == []
    assert status(ps["b"]) == S.PENDING
    assert tgt(ps["a"]) == "c"
    assert tgt(ps["b"]) is None
    svc.confirm_kill(r, "player:b")
    assert status(ps["b"]) == S.DEAD
    ps["b"].refresh_from_db()
    assert ps["b"].killed_by == ps["a"]


def test_frozen_player_cannot_report(game):
    ps = make_ring(game, ["a", "b", "c"])
    svc.report_kill(ps["a"], ps["b"], timezone.now())
    with pytest.raises(svc.GameError):
        svc.report_kill(ps["b"], ps["c"], timezone.now())


def test_reject_restores_ring(game):
    ps = make_ring(game, ["a", "b", "c", "d"])
    r = svc.report_kill(ps["a"], ps["b"], timezone.now())
    svc.dispute_kill(r, "player:b")
    svc.reject_kill(r, HOST)
    assert status(ps["b"]) == S.ALIVE
    assert [tgt(ps[n]) for n in "abcd"] == ["b", "c", "d", "a"]


def test_reverse_after_later_kills(game):
    ps = make_ring(game, ["a", "b", "c", "d"])
    r1 = svc.report_kill(ps["a"], ps["b"], timezone.now())
    svc.confirm_kill(r1, HOST)
    r2 = svc.report_kill(ps["a"], ps["c"], timezone.now())
    svc.confirm_kill(r2, HOST)
    assert tgt(ps["a"]) == "d"
    svc.reverse_kill(r1, HOST)
    assert status(ps["b"]) == S.ALIVE
    # b re-inserted after its killer a: a→b→d→a
    assert [tgt(ps["a"]), tgt(ps["b"]), tgt(ps["d"])] == ["b", "d", "a"]


def test_reverse_when_killer_dead_uses_pool(game):
    ps = make_ring(game, ["a", "b", "c", "d"])
    r1 = svc.report_kill(ps["a"], ps["b"], timezone.now())
    svc.confirm_kill(r1, HOST)
    r2 = svc.report_kill(ps["d"], ps["a"], timezone.now())
    svc.confirm_kill(r2, HOST)
    svc.reverse_kill(r1, HOST)
    alive = [p for p in ps.values() if status(p) == S.ALIVE]
    assert {p.display_name for p in alive} == {"b", "c", "d"}
    # Still a single ring covering all alive players.
    seen, cur = [], alive[0]
    for _ in range(len(alive)):
        seen.append(cur.display_name)
        cur = svc.current_target(cur)
    assert cur.display_name == seen[0] and len(set(seen)) == 3


def test_not_target_flagged_and_victims_hunter_inherits(game):
    ps = make_ring(game, ["a", "b", "c", "d"])
    r = svc.report_kill(ps["a"], ps["c"], timezone.now())
    assert "not_target" in r.flags
    assert status(ps["c"]) == S.PENDING
    assert tgt(ps["b"]) == "d"  # c's hunter inherits c's target
    assert tgt(ps["a"]) == "b"  # killer unchanged


def test_late_flag(game):
    with freeze_time("2026-12-01 12:00:00"):
        ps = make_ring(game, ["a", "b", "c"])
    with freeze_time("2026-12-01 12:20:00"):
        r = svc.report_kill(ps["a"], ps["b"], timezone.now() - timedelta(minutes=11))
    assert "late" in r.flags


def test_future_kill_rejected(game):
    ps = make_ring(game, ["a", "b", "c"])
    with pytest.raises(svc.GameError):
        svc.report_kill(ps["a"], ps["b"], timezone.now() + timedelta(minutes=5))


def test_conflicting_claims(game):
    ps = make_ring(game, ["a", "b", "c", "d"])
    r1 = svc.report_kill(ps["a"], ps["b"], timezone.now())
    r2 = svc.report_kill(ps["d"], ps["b"], timezone.now())
    r1.refresh_from_db()
    assert "conflict" in r1.flags and "conflict" in r2.flags
    assert r2.status == K.DISPUTED and not r2.applied
    # Host rejects the first and upholds the second.
    svc.reject_kill(r1, HOST)
    svc.confirm_kill(r2, HOST)
    ps["b"].refresh_from_db()
    assert ps["b"].status == S.DEAD and ps["b"].killed_by == ps["d"]


def test_auto_confirm_after_timeout(game):
    with freeze_time("2026-12-01 12:00:00"):
        ps = make_ring(game, ["a", "b", "c"])
        r = svc.report_kill(ps["a"], ps["b"], timezone.now())
    with freeze_time("2026-12-01 12:29:00"):
        assert svc.auto_confirm_expired() == 0
    with freeze_time("2026-12-01 12:30:00"):
        assert svc.auto_confirm_expired() == 1
        assert svc.auto_confirm_expired() == 0  # idempotent
    r.refresh_from_db()
    assert r.status == K.CONFIRMED and status(ps["b"]) == S.DEAD


def test_disputed_not_auto_confirmed(game):
    with freeze_time("2026-12-01 12:00:00"):
        ps = make_ring(game, ["a", "b", "c"])
        r = svc.report_kill(ps["a"], ps["b"], timezone.now())
        svc.dispute_kill(r, "player:b")
    with freeze_time("2026-12-01 14:00:00"):
        assert svc.auto_confirm_expired() == 0


def test_last_two_finishes_game(game):
    ps = make_ring(game, ["a", "b"])
    r = svc.report_kill(ps["a"], ps["b"], timezone.now())
    game.refresh_from_db()
    assert game.status == Game.Status.ACTIVE  # still pending
    svc.confirm_kill(r, HOST)
    game.refresh_from_db()
    assert game.status == Game.Status.FINISHED and game.winner == ps["a"]
    svc.reverse_kill(r, HOST)
    game.refresh_from_db()
    assert game.status == Game.Status.ACTIVE and game.winner is None
    assert tgt(ps["a"]) == "b" and tgt(ps["b"]) == "a"


def test_remove_player_hunter_inherits(game):
    ps = make_ring(game, ["a", "b", "c"])
    svc.remove_player(ps["b"], HOST)
    assert status(ps["b"]) == S.REMOVED
    assert tgt(ps["a"]) == "c"


def test_add_player_mid_game_joins_ring(game):
    make_ring(game, ["a", "b", "c"])
    e = svc.add_player(game, "e", HOST)
    assert svc.current_target(e) is not None
    assert e.hunted_by.filter(active=True).count() == 1


def test_events_are_sequential(game):
    ps = make_ring(game, ["a", "b", "c"])
    svc.report_kill(ps["a"], ps["b"], timezone.now())
    seqs = list(GameEvent.objects.filter(game=game).values_list("seq", flat=True))
    assert seqs == list(range(1, len(seqs) + 1))


def test_events_append_only(game):
    from django.db import DatabaseError, transaction

    ev = GameEvent.objects.filter(game=game).first()
    for op in (
        lambda: GameEvent.objects.filter(pk=ev.pk).update(type="X"),
        lambda: GameEvent.objects.filter(pk=ev.pk).delete(),
    ):
        with pytest.raises(DatabaseError, match="append-only"), transaction.atomic():
            op()


def test_purge_game_deletes_events(game):
    make_ring(game, ["a", "b"])
    svc.purge_game(game)
    assert not GameEvent.objects.exists() and not Game.objects.exists()


def test_duplicate_name_case_insensitive(game):
    svc.add_player(game, "Ava", HOST)
    with pytest.raises(svc.GameError):
        svc.add_player(game, "ava", HOST)


def test_login_without_pin_by_name_any_case(game):
    p = svc.add_player(game, "Ava", HOST)
    assert svc.login_player(game, "  ava ", "") == p
    with pytest.raises(svc.GameError):
        svc.login_player(game, "nobody", "")


def test_login_requires_pin_once_set(game):
    p = svc.add_player(game, "Ava", HOST)
    svc.set_pin(p, "4821", "player")
    assert svc.login_player(game, "Ava", "4821") == p
    for bad in ("", "0000"):
        with pytest.raises(svc.GameError, match="Wrong PIN"):
            svc.login_player(game, "Ava", bad)


def test_pin_must_be_4_to_8_digits(game):
    p = svc.add_player(game, "Ava", HOST)
    for bad in ("123", "123456789", "12a4"):
        with pytest.raises(svc.GameError):
            svc.set_pin(p, bad, "player")


def test_lockout_after_5_wrong_pins(game):
    p = svc.add_player(game, "Ava", HOST)
    svc.set_pin(p, "4821", "player")
    with freeze_time("2026-12-01 12:00:00"):
        for _ in range(5):
            with pytest.raises(svc.GameError, match="Wrong PIN"):
                svc.login_player(game, "Ava", "0000")
        # Locked: even the right PIN is refused.
        with pytest.raises(svc.GameError, match="Too many"):
            svc.login_player(game, "Ava", "4821")
    with freeze_time("2026-12-01 12:16:00"):
        assert svc.login_player(game, "Ava", "4821") == p


def test_reset_pin_clears_and_bumps_epoch(game):
    p = svc.add_player(game, "Ava", HOST)
    svc.set_pin(p, "4821", "player")
    epoch = Player.objects.get(pk=p.pk).session_epoch
    svc.reset_pin(p, HOST)
    p.refresh_from_db()
    assert not p.has_pin and p.session_epoch == epoch + 1
    assert svc.login_player(game, "Ava", "") == p
