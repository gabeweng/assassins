from datetime import UTC, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from freezegun import freeze_time

from game import services as svc
from game.models import Game, KillReport, Player

S = Player.Status
G = Game.Status
HOST = "host:h"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def at(minutes=0, hours=0):
    return T0 + timedelta(minutes=minutes, hours=hours)


@pytest.fixture
def game(db):
    host = User.objects.create_user("h", password="x" * 10)
    return svc.create_game(host, "Test", round_length_hours=24)


@pytest.fixture(autouse=True)
def _ordered_shuffle(monkeypatch):
    monkeypatch.setattr(svc.random, "shuffle", lambda xs: xs.sort(key=lambda p: p.pk))


def ring(game, names):
    """Start at T0 with ring order names[0]→names[1]→…"""
    ps = {n: svc.add_player(game, n, HOST) for n in names}
    svc.start_game(game, HOST, now=T0)
    return ps


def kill(killer, victim, minutes):
    """Report and confirm a kill `minutes` after T0."""
    r = svc.report_kill(killer, victim, at(minutes), now=at(minutes))
    svc.confirm_kill(r, HOST, now=at(minutes))
    return r


def fresh(*objs):
    for o in objs:
        o.refresh_from_db()
    return objs[0] if len(objs) == 1 else objs


def tgt(p):
    t = svc.current_target(fresh(p))
    return t.display_name if t else None


def test_start_creates_round_one_with_default_deadline(game):
    ps = ring(game, ["a", "b", "c"])
    rnd = fresh(game).current_round
    assert rnd.number == 1 and rnd.ends_at == at(hours=24)
    r = svc.report_kill(ps["a"], ps["b"], at(5), now=at(5))
    assert r.round == rnd


def test_end_round_purges_players_without_a_kill(game):
    ps = ring(game, ["a", "b", "c", "d", "e"])
    kill(ps["a"], ps["b"], 10)  # a: 1 kill; c, d, e: none
    with freeze_time(at(hours=2)):
        purged = svc.end_round(game, HOST)
    assert {p.display_name for p in purged} == {"c", "d", "e"}
    # Only a survived, so a wins.
    game = fresh(game)
    assert game.status == G.FINISHED and game.winner == ps["a"]
    c = fresh(ps["c"])
    assert c.status == S.DEAD and c.out_reason == "purged" and c.out_round.number == 1


def test_round_end_goes_to_intermission_then_next_round_reshuffles(game):
    ps = ring(game, ["a", "b", "c", "d", "e", "f"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["c"], ps["d"], 20)
    with freeze_time(at(hours=2)):
        svc.end_round(game, HOST)
    game = fresh(game)
    assert game.status == G.INTERMISSION
    assert {p.display_name for p in game.players.filter(status=S.ALIVE)} == {"a", "c"}
    assert tgt(ps["a"]) is None  # no targets between rounds

    with pytest.raises(svc.GameError, match="between rounds"):
        svc.report_kill(ps["a"], ps["c"], at(hours=3), now=at(hours=3))

    rnd = svc.start_round(game, HOST, now=at(hours=10))
    assert rnd.number == 2 and rnd.ends_at == at(hours=34)
    assert fresh(game).status == G.ACTIVE
    assert tgt(ps["a"]) == "c" and tgt(ps["c"]) == "a"


def test_quota_waived_when_nobody_kills(game):
    ps = ring(game, ["a", "b", "c"])
    with freeze_time(at(hours=2)):
        assert svc.end_round(game, HOST) == []
    assert fresh(game).status == G.INTERMISSION
    assert all(fresh(p).status == S.ALIVE for p in ps.values())
    assert game.events.filter(type="ROUND_ENDED").get().payload["quota_waived"] is True


def test_quota_zero_means_no_purge(game):
    svc.update_settings(game, HOST, kill_quota=0)
    ps = ring(game, ["a", "b", "c", "d"])
    kill(ps["a"], ps["b"], 10)
    with freeze_time(at(hours=2)):
        assert svc.end_round(game, HOST) == []
    assert fresh(ps["c"]).status == S.ALIVE


def test_quota_of_two(game):
    svc.update_settings(game, HOST, kill_quota=2)
    ps = ring(game, ["a", "b", "c", "d", "e"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["a"], ps["c"], 20)
    kill(ps["d"], ps["e"], 30)  # d has only one
    with freeze_time(at(hours=2)):
        purged = svc.end_round(game, HOST)
    assert [p.display_name for p in purged] == ["d"]
    assert fresh(game).winner == ps["a"]


def test_kills_from_earlier_rounds_dont_count_toward_quota(game):
    ps = ring(game, ["a", "b", "c", "d", "e", "f"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["c"], ps["d"], 20)
    kill(ps["e"], ps["f"], 30)
    with freeze_time(at(hours=2)):
        svc.end_round(game, HOST)
    svc.start_round(game, HOST, now=at(hours=3))  # ring a→c→e→a
    kill(ps["a"], ps["c"], 4 * 60)
    with freeze_time(at(hours=5)):
        purged = svc.end_round(game, HOST)
    assert [p.display_name for p in purged] == ["e"]  # e's kill was in round 1


def test_end_round_blocked_by_open_reports(game):
    ps = ring(game, ["a", "b", "c"])
    svc.report_kill(ps["a"], ps["b"], at(10), now=at(10))
    with pytest.raises(svc.GameError, match="open kill reports"), freeze_time(at(20)):
        svc.end_round(game, HOST)


def test_deadline_ends_round_after_pending_reports_settle(game):
    ps = ring(game, ["a", "b", "c", "d"])
    deadline = at(hours=24)
    # Reported 10 minutes before the deadline; confirm timeout is 30 minutes.
    svc.report_kill(
        ps["a"], ps["b"], deadline - timedelta(minutes=10), now=deadline - timedelta(minutes=10)
    )
    assert svc.run_due_jobs(now=deadline) == {"auto_confirmed": 0, "rounds_ended": 0}
    assert fresh(game).status == G.ACTIVE
    late = deadline + timedelta(minutes=20)
    assert svc.run_due_jobs(now=late) == {"auto_confirmed": 1, "rounds_ended": 1}
    # a made quota thanks to the confirmed kill; c and d didn't.
    game = fresh(game)
    assert game.status == G.FINISHED and game.winner == ps["a"]
    assert svc.run_due_jobs(now=late) == {"auto_confirmed": 0, "rounds_ended": 0}


def test_disputed_report_holds_round_open(game):
    ps = ring(game, ["a", "b", "c"])
    r = svc.report_kill(ps["a"], ps["b"], at(10), now=at(10))
    svc.dispute_kill(r, "player:b")
    assert svc.end_expired_rounds(now=at(hours=48)) == 0
    svc.reject_kill(r, HOST)
    assert svc.end_expired_rounds(now=at(hours=48)) == 1


def test_report_after_deadline_refused(game):
    ps = ring(game, ["a", "b", "c"])
    with pytest.raises(svc.GameError, match="over"):
        svc.report_kill(ps["a"], ps["b"], at(hours=24), now=at(hours=24, minutes=1))


def test_report_before_round_started_refused(game):
    ps = ring(game, ["a", "b", "c"])
    with pytest.raises(svc.GameError, match="before round 1"):
        svc.report_kill(ps["a"], ps["b"], at(-5), now=at(5))
    # Within the one-minute grace (datetime-local has no seconds) is fine.
    svc.report_kill(ps["a"], ps["b"], at(-1), now=at(5))


def test_extend_round(game):
    ring(game, ["a", "b"])
    svc.extend_round(game, HOST, at(hours=48), now=at(1))
    assert fresh(game).current_round.ends_at == at(hours=48)
    with pytest.raises(svc.GameError):
        svc.extend_round(game, HOST, at(0), now=at(1))


def test_revive_purged_player_rejoins_next_round(game):
    ps = ring(game, ["a", "b", "c", "d", "e"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["c"], ps["d"], 20)
    with freeze_time(at(hours=2)):
        svc.end_round(game, HOST)  # e purged
    svc.revive_player(ps["e"], HOST)
    e = fresh(ps["e"])
    assert e.status == S.ALIVE and e.out_reason == "" and tgt(e) is None
    svc.start_round(game, HOST, now=at(hours=3))
    assert {tgt(ps[n]) for n in "ace"} == {"a", "c", "e"}


def test_revive_brings_back_finished_game(game):
    ps = ring(game, ["a", "b", "c"])
    kill(ps["a"], ps["b"], 10)
    with freeze_time(at(hours=2)):
        svc.end_round(game, HOST)  # c purged, a wins
    assert fresh(game).status == G.FINISHED
    with freeze_time(at(hours=3)):
        svc.revive_player(ps["c"], HOST)
    game = fresh(game)
    assert game.status == G.INTERMISSION and game.winner is None


def test_cannot_revive_killed_player(game):
    ps = ring(game, ["a", "b", "c"])
    kill(ps["a"], ps["b"], 10)
    with pytest.raises(svc.GameError, match="kill quota"):
        svc.revive_player(ps["b"], HOST)


def test_remove_in_intermission_can_finish_game(game):
    ps = ring(game, ["a", "b", "c", "d"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["c"], ps["d"], 20)
    with freeze_time(at(hours=2)):
        svc.end_round(game, HOST)
    svc.remove_player(ps["c"], HOST)
    game = fresh(game)
    assert game.status == G.FINISHED and game.winner == ps["a"]


def test_add_player_in_intermission_joins_next_round(game):
    ps = ring(game, ["a", "b", "c", "d"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["c"], ps["d"], 20)
    with freeze_time(at(hours=2)):
        svc.end_round(game, HOST)
    z = svc.add_player(game, "z", HOST)
    assert tgt(z) is None
    svc.start_round(game, HOST, now=at(hours=3))
    assert tgt(z) is not None


def test_reverse_kill_after_round_ended_returns_to_intermission(game):
    ps = ring(game, ["a", "b"])
    r = kill(ps["a"], ps["b"], 10)  # a wins mid-round
    assert fresh(game).current_round.ended_at is not None
    with freeze_time(at(hours=30)):  # round 1's deadline has passed
        svc.reverse_kill(r, HOST)
    game = fresh(game)
    assert game.status == G.INTERMISSION
    assert fresh(ps["b"]).status == S.ALIVE and tgt(ps["b"]) is None


def test_update_settings_validates(game):
    assert svc.update_settings(game, HOST, kill_quota="2", rules=" no guns ") == [
        "kill_quota",
        "rules",
    ]
    game = fresh(game)
    assert game.kill_quota == 2 and game.rules == "no guns"
    for bad in ({"kill_quota": "-1"}, {"round_length_hours": "0"}, {"name": "  "}, {"x": 1}):
        with pytest.raises(svc.GameError):
            svc.update_settings(game, HOST, **bad)
    assert svc.update_settings(game, HOST, kill_quota=2) == []


def test_kill_counts(game):
    ps = ring(game, ["a", "b", "c", "d"])
    kill(ps["a"], ps["b"], 10)
    kill(ps["a"], ps["c"], 20)
    r = svc.report_kill(ps["d"], ps["a"], at(30), now=at(30))
    assert svc.kill_counts(game) == {ps["a"].pk: 2}
    svc.reject_kill(r, HOST)
    assert KillReport.objects.filter(killer=ps["d"]).get().status == "rejected"
    assert svc.kill_counts(game) == {ps["a"].pk: 2}
