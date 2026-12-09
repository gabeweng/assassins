"""Host HTTP and process-readiness boundaries used by the Docker/ECS runbooks."""

from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone

from game import services
from game.chat import application, identity, runtime
from game.chat_models import ChatDelivery, ChatLinkCode, WorkerHeartbeat


@pytest.fixture
def host_game(db, settings):
    settings.CHAT_ENABLED = True
    settings.CHAT_TRANSPORT = "fake"
    settings.SLACK_TEAM_ID = "TLOCAL"
    settings.PUBLIC_BASE_URL = "http://localhost:8000"
    host = User.objects.create_user("operations-host")
    game = services.create_game(host, "Operations demo")
    player = services.add_player(game, "Private name", "host:operations-host")
    return host, game, player


def test_host_slack_page_requires_owning_host(host_game):
    host, game, _ = host_game
    url = f"/host/games/{game.pk}/slack/"
    anonymous = Client()
    assert anonymous.get(url).status_code == 302
    outsider = Client()
    outsider.force_login(User.objects.create_user("other-host"))
    assert outsider.get(url).status_code == 404
    assert outsider.post(url, {"action": "configure", "enabled": "on"}).status_code == 404
    own = Client()
    own.force_login(host)
    assert own.get(url).status_code == 200


def test_host_code_post_requires_csrf_and_response_is_never_cached(host_game):
    host, game, player = host_game
    identity.configure(host, game.pk, enabled=True)
    client = Client(enforce_csrf_checks=True)
    client.force_login(host)
    url = f"/host/games/{game.pk}/slack/"
    page = client.get(url)
    assert page.status_code == 200
    assert "no-store" in page.headers["Cache-Control"]
    denied = client.post(url, {"action": "issue_code", "player": player.pk})
    assert denied.status_code == 403
    assert not ChatLinkCode.objects.exists()
    response = client.post(
        url,
        {"action": "issue_code", "player": player.pk},
        HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
    )
    assert response.status_code == 200
    code = response.context["code"]
    assert code and ChatLinkCode.objects.get().digest == identity.digest(code)
    assert code.encode() in response.content
    assert "no-store" in response.headers["Cache-Control"]
    assert code.encode() not in client.get(url).content


def test_host_panel_escapes_player_content_and_hides_private_delivery_payloads(host_game):
    host, game, player = host_game
    player.display_name = '<script>alert("private")</script>'
    player.save(update_fields=["display_name"])
    integration = identity.configure(host, game.pk, enabled=True)
    ChatDelivery.objects.create(
        integration=integration,
        generation=integration.generation,
        dedupe_key="a" * 64,
        kind="feedback",
        payload={"text": "PRIVATE-MESSAGE-CONTENT"},
        last_error="invalid_auth",
    )
    client = Client()
    client.force_login(host)
    content = client.get(f"/host/games/{game.pk}/slack/").content
    assert player.display_name.encode() not in content
    assert b"&lt;script&gt;" in content
    assert b"PRIVATE-MESSAGE-CONTENT" not in content
    assert b"invalid_auth" in content


def test_host_crafted_revoke_without_integration_is_safe_and_disabled_code_is_refused(
    host_game, settings
):
    host, game, player = host_game
    client = Client()
    client.force_login(host)
    url = f"/host/games/{game.pk}/slack/"
    assert client.post(url, {"action": "revoke", "link": "999"}).status_code == 200
    settings.CHAT_ENABLED = False
    response = client.post(url, {"action": "issue_code", "player": player.pk})
    assert response.status_code == 200
    assert not ChatLinkCode.objects.exists()


def test_health_cannot_be_satisfied_by_another_instance_release_or_role(db, settings, monkeypatch):
    settings.RELEASE_ID = "release-new"
    monkeypatch.setenv("HOSTNAME", "current-container")
    WorkerHeartbeat.objects.create(
        role="notify", instance="old-container", release="release-new", connected=True
    )
    WorkerHeartbeat.objects.create(
        role="notify", instance="current-container", release="release-old", connected=True
    )
    runtime.heartbeat("slack")
    with pytest.raises(CommandError, match="heartbeat"):
        call_command("chat_health", role="notify")
    runtime.heartbeat("notify")
    call_command("chat_health", role="notify")
    assert runtime.healthy("notify")
    runtime.heartbeat("notify", connected=False)
    assert not runtime.healthy("notify")
    runtime.heartbeat("notify")
    WorkerHeartbeat.objects.filter(role="notify", instance="current-container").update(
        updated_at=timezone.now() - timedelta(seconds=91)
    )
    assert not runtime.healthy("notify")


def test_worker_startup_fails_closed_without_required_configuration(settings):
    settings.CHAT_ENABLED = False
    with pytest.raises(CommandError, match="disabled"):
        runtime.validate_configuration("notify")
    settings.CHAT_ENABLED = True
    settings.CHAT_TRANSPORT = "slack"
    settings.SLACK_TEAM_ID = "TLOCAL"
    settings.SLACK_APP_ID = "ALOCAL"
    settings.SLACK_BOT_TOKEN = ""
    settings.PUBLIC_BASE_URL = "http://localhost:8000"
    with pytest.raises(CommandError, match="bot token"):
        runtime.validate_configuration("notify")
    settings.CHAT_TRANSPORT = "fake"
    runtime.validate_configuration("notify")
    settings.PUBLIC_BASE_URL = "https://user:password@example.com"
    with pytest.raises(CommandError, match="origin"):
        runtime.validate_configuration("notify")


@pytest.mark.django_db(transaction=True)
def test_notify_once_runs_fake_pipeline_and_marks_its_stopped_state(settings, monkeypatch):
    settings.CHAT_ENABLED = True
    settings.CHAT_TRANSPORT = "fake"
    settings.SLACK_TEAM_ID = "TLOCAL"
    settings.PUBLIC_BASE_URL = "http://localhost:8000"
    settings.RELEASE_ID = "command-test"
    monkeypatch.setenv("HOSTNAME", "notify-command-instance")
    host = User.objects.create_user("notify-command-host")
    game = services.create_game(host, "Command demo")
    player = services.add_player(game, "Hidden name", "host:notify-command-host")
    identity.configure(host, game.pk, enabled=True)
    code = identity.issue_code(host, game.pk, player.pk)
    application.dispatch(
        team_id="TLOCAL",
        user_id="UTEST",
        request_type="slash_commands",
        payload={"command": "/assassins", "text": f"link {game.pk} {code}"},
        operation_key="setup-link",
    )
    assert ChatDelivery.objects.get(kind="welcome").status == "pending"
    call_command("notify", once=True, stdout=StringIO())
    assert ChatDelivery.objects.get(kind="welcome").status == "sent"
    beat = WorkerHeartbeat.objects.get(role="notify", instance="notify-command-instance")
    assert beat.release == "command-test" and not beat.connected
