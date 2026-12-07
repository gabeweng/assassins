import re

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client

from game.models import Game, KillReport, Player


@pytest.fixture
def host_client(client, db):
    User.objects.create_user("h", password="pw-123456789")
    client.login(username="h", password="pw-123456789")
    return client


def login(game, name, pin=""):
    c = Client()
    c.post(f"/g/{game.pk}/login", {"name": name, "pin": pin})
    return c


def test_healthz(client, db):
    assert client.get("/healthz").json() == {"ok": True}


def test_full_game_through_http(host_client):
    host_client.post("/host/", {"name": "G"})
    game = Game.objects.get()
    host_client.post(f"/host/games/{game.pk}/add_players", {"names": "a\nb\nc"})
    host_client.post(f"/host/games/{game.pk}/start")

    a = login(game, "A")  # case-insensitive
    page = a.get(f"/g/{game.pk}/me/").content.decode()
    target_name = re.search(r'Your target</div>\s*<div class="name">(\w)', page).group(1)
    target = Player.objects.get(display_name=target_name)

    a.post(f"/g/{game.pk}/me/report", {"victim": target.pk, "location": "x"})  # time = now
    report = KillReport.objects.get()
    assert report.killer.display_name == "a" and report.flags == []

    victim = login(game, target_name)
    victim.post(f"/g/{game.pk}/me/kills/{report.pk}/confirm")
    target.refresh_from_db()
    assert target.status == Player.Status.DEAD

    table = Client().get(f"/g/{game.pk}/table").content.decode()
    assert re.search(r"<b>1</b><span>out</span>", table)

    host_client.post(f"/host/games/{game.pk}/reverse", {"report": report.pk})
    target.refresh_from_db()
    assert target.status == Player.Status.ALIVE


def test_first_login_offers_pin_then_requires_it(host_client):
    host_client.post("/host/", {"name": "G"})
    game = Game.objects.get()
    host_client.post(f"/host/games/{game.pk}/add_players", {"names": "ava"})

    c = Client()
    r = c.post(f"/g/{game.pk}/login", {"name": "ava", "pin": ""})
    assert r.url == f"/g/{game.pk}/me/pin"
    c.post(f"/g/{game.pk}/me/pin", {"pin": "4821", "pin_again": "4821"})
    assert c.get(f"/g/{game.pk}/me/").status_code == 200  # setter stays signed in

    # Without the PIN: refused. With it: in.
    r = Client().post(f"/g/{game.pk}/login", {"name": "ava", "pin": ""})
    assert r.status_code == 200 and b"Wrong PIN" in r.content
    r = Client().post(f"/g/{game.pk}/login", {"name": "ava", "pin": "4821"})
    assert r.url == f"/g/{game.pk}/me/"


def test_setting_pin_signs_out_other_sessions(host_client):
    host_client.post("/host/", {"name": "G"})
    game = Game.objects.get()
    host_client.post(f"/host/games/{game.pk}/add_players", {"names": "ava"})

    impostor = login(game, "ava")  # no PIN yet, so the name alone works
    owner = login(game, "ava")
    owner.post(f"/g/{game.pk}/me/pin", {"pin": "4821", "pin_again": "4821"})
    assert impostor.get(f"/g/{game.pk}/me/").status_code == 302


def test_host_reset_pin_signs_player_out(host_client):
    host_client.post("/host/", {"name": "G"})
    game = Game.objects.get()
    host_client.post(f"/host/games/{game.pk}/add_players", {"names": "ava"})
    c = login(game, "ava")
    c.post(f"/g/{game.pk}/me/pin", {"pin": "4821", "pin_again": "4821"})

    ava = Player.objects.get()
    host_client.post(f"/host/games/{game.pk}/reset_pin", {"player": ava.pk})
    assert c.get(f"/g/{game.pk}/me/").status_code == 302
    assert login(game, "ava").get(f"/g/{game.pk}/me/").status_code == 200


def test_login_is_per_game(host_client):
    host_client.post("/host/", {"name": "G1"})
    host_client.post("/host/", {"name": "G2"})
    g1, g2 = Game.objects.order_by("pk")
    host_client.post(f"/host/games/{g1.pk}/add_players", {"names": "ava"})
    c = login(g1, "ava")
    assert c.get(f"/g/{g1.pk}/me/").status_code == 200
    assert c.get(f"/g/{g2.pk}/me/").status_code == 302


def test_host_cannot_see_other_hosts_game(host_client, db):
    other = User.objects.create_user("o", password="x")
    g = Game.objects.create(name="X", host=other)
    assert host_client.get(f"/host/games/{g.pk}/").status_code == 404


def test_seed_and_tick(db):
    call_command("seed")
    assert Game.objects.get().status == Game.Status.ACTIVE
    call_command("tick")


def test_rounds_through_http(host_client):
    """Walk a game through every state, rendering the host, player and public pages each time."""
    host_client.post("/host/", {"name": "G"})
    game = Game.objects.get()
    host_client.post(f"/host/games/{game.pk}/add_players", {"names": "a\nb\nc\nd"})
    players = {name: login(game, name) for name in "abcd"}

    def render_all():
        assert host_client.get(f"/host/games/{game.pk}/").status_code == 200
        assert host_client.get("/host/").status_code == 200
        assert Client().get(f"/g/{game.pk}/").status_code == 200
        for c in players.values():
            assert c.get(f"/g/{game.pk}/me/").status_code == 200

    render_all()  # setup
    host_client.post(
        f"/host/games/{game.pk}/settings", {"rules": "No kills in class.", "kill_quota": "1"}
    )
    host_client.post(f"/host/games/{game.pk}/start", {"ends_at": "2099-01-01T18:00"})
    game.refresh_from_db()
    assert game.status == "active" and game.current_round.number == 1
    assert "No kills in class." in players["a"].get(f"/g/{game.pk}/me/").content.decode()
    render_all()  # active

    # Every alive player's target, from the ring.
    from game import services as svc

    a = Player.objects.get(display_name="a")
    victim = svc.current_target(a)
    players["a"].post(f"/g/{game.pk}/me/report", {"victim": victim.pk})
    render_all()  # pending report
    report = KillReport.objects.get()
    host_client.post(f"/host/games/{game.pk}/confirm", {"report": report.pk})

    host_client.post(f"/host/games/{game.pk}/extend_round", {"ends_at": "2099-02-01T18:00"})
    game.refresh_from_db()
    assert game.current_round.ends_at.month == 2

    host_client.post(f"/host/games/{game.pk}/end_round")
    game.refresh_from_db()
    # a got a kill; the other two survivors didn't, so a wins outright.
    assert game.status == "finished" and game.winner == a
    render_all()  # finished

    # Revive one purged player: back to a break, then a new round.
    purged = Player.objects.filter(out_reason="purged").first()
    host_client.post(f"/host/games/{game.pk}/revive", {"player": purged.pk})
    game.refresh_from_db()
    assert game.status == "intermission"
    render_all()  # intermission
    host_client.post(f"/host/games/{game.pk}/start_round", {"ends_at": "2099-03-01T18:00"})
    game.refresh_from_db()
    assert game.status == "active" and game.current_round.number == 2
    render_all()


def test_host_bad_input_shows_error(host_client):
    host_client.post("/host/", {"name": "G"})
    game = Game.objects.get()
    r = host_client.post(f"/host/games/{game.pk}/settings", {"kill_quota": "99"}, follow=True)
    assert b"between 0 and 10" in r.content
    r = host_client.post(f"/host/games/{game.pk}/start", {"ends_at": "nope"}, follow=True)
    assert b"date" in r.content
