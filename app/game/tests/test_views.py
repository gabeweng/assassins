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
    target_name = re.search(r"Your target: (\w)", page).group(1)
    target = Player.objects.get(display_name=target_name)

    a.post(
        f"/g/{game.pk}/me/report",
        {"victim": target.pk, "occurred_at": "2020-01-01T12:00", "location": "x"},
    )
    report = KillReport.objects.get()
    assert report.killer.display_name == "a" and "late" in report.flags

    victim = login(game, target_name)
    victim.post(f"/g/{game.pk}/me/kills/{report.pk}/confirm")
    target.refresh_from_db()
    assert target.status == Player.Status.DEAD

    assert "1 dead" in Client().get(f"/g/{game.pk}/table").content.decode()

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
