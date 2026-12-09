"""Provider-free contract tests for the Socket Mode boundary and Slack rendering."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.management.base import CommandError
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.request import SocketModeRequest

from game.chat.renderers import render_delivery, render_reply
from game.chat.slack import SlackTransport, SocketAdapter, TransportError, make_web_client


@pytest.fixture(autouse=True)
def isolate_database_connection_lifecycle(monkeypatch):
    # Provider-free tests may run after database tests. Do not inspect or close a
    # connection retained by pytest-django while exercising mocked SDK callbacks.
    monkeypatch.setattr("game.chat.slack.close_old_connections", Mock())
    monkeypatch.setattr("game.management.commands.slack_listener.close_old_connections", Mock())
    monkeypatch.setattr("game.management.commands.slack_listener.connections.close_all", Mock())


@pytest.fixture
def slash():
    return SocketModeRequest(
        type="slash_commands",
        envelope_id="env-original",
        accepts_response_payload=True,
        payload={
            "team_id": "T123",
            "user_id": "U123",
            "api_app_id": "A123",
            "command": "/assassins",
            "text": "me 12",
            "trigger_id": "trigger-123",
            "response_url": "https://hooks.slack.com/private-capability",
        },
    )


@pytest.fixture
def action():
    return SocketModeRequest(
        type="interactive",
        envelope_id="env-action",
        accepts_response_payload=True,
        payload={
            "type": "block_actions",
            "team": {"id": "T123"},
            "user": {"id": "U123"},
            "api_app_id": "A123",
            "channel": {"id": "D123"},
            "container": {"type": "message", "channel_id": "D123", "message_ts": "123.0001"},
            "actions": [
                {
                    "action_id": "assassins_confirm",
                    "action_ts": "124.0002",
                    "value": "server-issued-action-token",
                }
            ],
        },
    )


def adapter(dispatch):
    return SocketAdapter(dispatch, team_id="T123", app_id="A123")


def test_slash_response_is_always_ephemeral(slash):
    client = Mock()
    dispatch = Mock(return_value={"text": "Your target", "response_type": "in_channel"})
    adapter(dispatch)(client, slash)
    response = client.send_socket_mode_response.call_args.args[0]
    assert response.envelope_id == slash.envelope_id
    assert response.payload["response_type"] == "ephemeral"
    assert dispatch.call_args.kwargs["team_id"] == "T123"
    assert dispatch.call_args.kwargs["user_id"] == "U123"


def test_documented_socket_slash_without_app_id_is_supported(slash):
    # The authenticated app-token connection establishes application provenance.
    del slash.payload["api_app_id"]
    dispatch = Mock(return_value={"text": "ok"})
    adapter(dispatch)(Mock(), slash)
    dispatch.assert_called_once()


@pytest.mark.parametrize(
    ("key", "value"),
    [("team_id", "T999"), ("api_app_id", "A999"), ("user_id", "not-an-id"), ("command", "/other")],
)
def test_invalid_tenant_app_actor_command_never_dispatches(slash, key, value):
    slash.payload[key] = value
    dispatch, client = Mock(), Mock()
    adapter(dispatch)(client, slash)
    dispatch.assert_not_called()
    client.send_socket_mode_response.assert_called_once()


def test_interaction_requires_app_identity(action):
    action.payload.pop("api_app_id")
    dispatch, client = Mock(), Mock()
    adapter(dispatch)(client, action)
    dispatch.assert_not_called()
    client.send_socket_mode_response.assert_not_called()


@pytest.mark.parametrize("channel_id", ["C123", "G123"])
def test_victim_action_cannot_be_invoked_from_a_public_or_group_channel(action, channel_id):
    action.payload["channel"]["id"] = channel_id
    action.payload["container"]["channel_id"] = channel_id
    dispatch, client = Mock(), Mock()
    adapter(dispatch)(client, action)
    dispatch.assert_not_called()
    client.send_socket_mode_response.assert_not_called()


def test_inconsistent_message_context_is_rejected(action):
    action.payload["channel"]["id"] = "D999"
    dispatch = Mock()
    adapter(dispatch)(Mock(), action)
    dispatch.assert_not_called()


def test_socket_retries_have_same_operation_key_despite_new_envelope(slash):
    dispatch = Mock(return_value={"text": "ok"})
    listener = adapter(dispatch)
    listener(Mock(), slash)
    slash.envelope_id = "retry-envelope"
    listener(Mock(), slash)
    assert (
        dispatch.call_args_list[0].kwargs["operation_key"]
        == dispatch.call_args_list[1].kwargs["operation_key"]
    )


def test_action_identity_distinguishes_a_new_click(action):
    dispatch = Mock(return_value={"text": "queued"})
    listener = adapter(dispatch)
    listener(Mock(), action)
    first = dispatch.call_args.kwargs["operation_key"]
    listener(Mock(), action)
    assert dispatch.call_args.kwargs["operation_key"] == first
    action.payload["actions"][0]["action_ts"] = "125.0002"
    listener(Mock(), action)
    assert dispatch.call_args.kwargs["operation_key"] != first


def test_button_ack_follows_durable_dispatch_and_has_no_fake_visible_text(action):
    order = []
    client = Mock()
    client.send_socket_mode_response.side_effect = lambda _r: order.append("ack")

    def dispatch(**_kwargs):
        order.append("committed")
        return {"text": "Feedback is queued"}

    adapter(dispatch)(client, action)
    assert order == ["committed", "ack"]
    assert client.send_socket_mode_response.call_args.args[0].payload is None


def test_button_failure_does_not_acknowledge_uncommitted_work_or_log_secrets(action, caplog):
    client = Mock()
    dispatch = Mock(side_effect=RuntimeError("xoxb-secret https://hooks.slack.com/secret"))
    adapter(dispatch)(client, action)
    client.send_socket_mode_response.assert_not_called()
    assert "slack_dispatch_failed" in caplog.text
    assert "xoxb-secret" not in caplog.text
    assert "server-issued-action-token" not in caplog.text
    assert "hooks.slack.com" not in caplog.text


def test_slash_failure_returns_safe_private_retry_message(slash):
    client = Mock()
    adapter(Mock(side_effect=RuntimeError("database password")))(client, slash)
    response = client.send_socket_mode_response.call_args.args[0]
    assert response.payload["response_type"] == "ephemeral"
    assert "try again" in response.payload["text"]
    assert "password" not in response.payload["text"]


def test_url_button_acknowledges_without_running_a_game_command(action):
    action.payload["actions"][0] = {"action_id": "assassins_open_web"}
    dispatch, client = Mock(), Mock()
    adapter(dispatch)(client, action)
    dispatch.assert_not_called()
    client.send_socket_mode_response.assert_called_once()


def test_public_round_renderer_ignores_private_fields_and_neutralizes_mentions():
    message = render_delivery(
        "round",
        {
            "game_name": "<!here> Game",
            "event_type": "ROUND_STARTED",
            "round_number": 2,
            "status": "active",
            "alive": 8,
            "pending": 1,
            "dead": 3,
            "deadline": "12:00 UTC",
            "winner": None,
            "target": "DO_NOT_PUBLISH_TARGET",
            "location_text": "DO_NOT_PUBLISH_LOCATION",
            "token": "xoxb-DO_NOT_PUBLISH_TOKEN",
            "url": "https://example.test/g/12/",
        },
    )
    serialized = json.dumps(message)
    assert "DO_NOT_PUBLISH" not in serialized
    assert "<!here>" not in message["text"]
    assert "&lt;!here&gt;" in message["text"]
    for block in message["blocks"]:
        if "text" in block:
            assert block["text"]["type"] == "plain_text"


def test_rule_blocks_respect_slack_text_limits():
    message = render_reply("rules", {"game_name": "G", "rules": "a" * 5000})
    sections = [b for b in message["blocks"] if b["type"] == "section"]
    assert len(sections) == 2
    assert sum(len(b["text"]["text"]) for b in sections) == 5000
    assert all(len(b["text"]["text"]) <= 2800 for b in sections)


def test_private_mission_explains_game_state_when_target_is_hidden():
    result = render_reply(
        "mission",
        {
            "game_id": 1,
            "game_name": "G",
            "game_status": "intermission",
            "status": "alive",
            "round_number": 2,
            "target": None,
            "confirmed": 1,
            "pending": 0,
            "quota": 1,
        },
    )
    assert "Game status: intermission" in result["text"]
    assert "No current target is available" in result["text"]


def test_host_review_card_is_updated_after_resolution():
    result = render_delivery(
        "host_review",
        {"game_name": "G", "report_id": 4, "resolved": True, "status": "rejected"},
    )
    assert "Host review updated" in result["text"]
    assert "Report #4 is rejected." in result["text"]
    assert "needs review" not in result["text"]


def test_host_review_card_retains_open_review_instructions():
    result = render_delivery("host_review", {"game_name": "G", "report_id": 4})
    assert "Host review needed" in result["text"]
    assert "Report #4 needs review." in result["text"]


def report_data(**overrides):
    return {
        "game_id": 1,
        "game_name": "G",
        "report_id": 4,
        "killer": "Ava",
        "status": "pending",
        "flags": [],
        "auto_confirm_at": "12:30 UTC",
        "actionable": True,
        **overrides,
    }


def test_report_buttons_use_server_action_token_and_stale_card_removes_actions():
    current = render_delivery("report", report_data(), action_token="signed-reference")
    actions = [b for b in current["blocks"] if b["type"] == "actions"][0]["elements"]
    assert {b["action_id"] for b in actions} == {"assassins_confirm", "assassins_dispute"}
    assert all(b["value"] == "signed-reference" for b in actions)
    resolved = render_delivery(
        "report", report_data(status="confirmed", actionable=False), action_token="old-reference"
    )
    assert not any(b["type"] == "actions" for b in resolved["blocks"])


def test_flagged_card_preserves_website_timer_but_has_no_slack_response_buttons():
    result = render_delivery(
        "report", report_data(flags=["conflict"], actionable=True), action_token="stale-token"
    )
    assert "needs host review" in result["text"]
    assert "Slack response buttons are unavailable" in result["text"]
    assert "open the website to review or respond" in result["text"]
    assert "Scheduled for auto-confirmation after 12:30 UTC" in result["text"]
    assert "while the game is active" in result["text"]
    assert "will not auto-confirm while flagged" not in result["text"]
    assert not any(b["type"] == "actions" for b in result["blocks"])


def test_resolved_card_ignores_an_erroneously_actionable_snapshot():
    result = render_delivery(
        "report", report_data(status="disputed", actionable=True), action_token="stale-token"
    )
    assert not any(b["type"] == "actions" for b in result["blocks"])
    assert "will not auto-confirm while disputed" in result["text"]
    assert "Scheduled for auto-confirmation" not in result["text"]


def test_resolved_flagged_card_does_not_still_claim_host_review_is_needed():
    result = render_delivery("report", report_data(status="rejected", flags=["conflict"]))
    assert "Status: rejected" in result["text"]
    assert "needs host review" not in result["text"]
    assert "auto-confirm" not in result["text"]


def test_url_validation_does_not_create_javascript_or_credential_links():
    for url in ["javascript:alert(1)", "https://name:password@example.test/"]:
        message = render_reply("report_link", {"game_id": 1, "url": url})
        assert not any(b["type"] == "actions" for b in message["blocks"])


def test_private_briefing_keeps_untrusted_names_literal_and_readable_in_fallback():
    result = render_reply(
        "mission",
        {
            "game_id": 12,
            "game_name": "<!channel> *League*",
            "game_status": "active",
            "status": "alive",
            "round_number": 2,
            "target": "<@U123> & Co",
            "confirmed": 1,
            "pending": 2,
            "quota": 3,
            "deadline": "Dec 08, 2026 10:00 PM EST",
            "url": "https://example.test/g/12/me/",
        },
    )
    assert "<!channel>" not in result["text"]
    assert "<@U123>" not in result["text"]
    assert "Current target: &lt;@U123&gt; &amp; Co" in result["text"]
    assert "Confirmed kills: 1 / 3" in result["text"]
    assert "Pending reports: 2 (not counted as confirmed kills)" in result["text"]
    assert "\n\n" in result["text"]
    assert "Only visible to you" in result["text"]
    for block in result["blocks"]:
        if "text" in block:
            assert block["text"]["type"] == "plain_text"
        if block["type"] == "context":
            assert all(element["type"] == "plain_text" for element in block["elements"])


def test_unlink_presentation_retains_signed_action_and_native_confirmation():
    result = render_reply("unlink_confirmation", {"game_id": 12, "value": "signed-link-reference"})
    actions = next(block["elements"] for block in result["blocks"] if block["type"] == "actions")
    assert len(actions) == 1
    button = actions[0]
    assert button["action_id"] == "assassins_unlink"
    assert button["value"] == "signed-link-reference"
    assert button["style"] == "danger"
    assert button["confirm"]["text"]["type"] == "plain_text"
    assert button["confirm"]["deny"]["text"] == "Keep linked"
    assert "Your game progress will remain" in result["text"]
    assert "/assassins me 12" in result["text"]


class ApiResponse(dict):
    def __init__(self, data, status_code=200, headers=None):
        super().__init__(data)
        self.status_code = status_code
        self.headers = headers or {}


def test_transport_honors_retry_after_without_hidden_retries():
    response = ApiResponse({"ok": False, "error": "ratelimited"}, 429, {"retry-after": ["17"]})
    client = Mock()
    client.chat_postMessage.side_effect = SlackApiError("request rejected", response)
    with pytest.raises(TransportError) as error:
        SlackTransport(client=client).send("D123", {"text": "hello"})
    assert error.value.retry_after == 17
    assert not error.value.permanent
    assert client.chat_postMessage.call_count == 1


@pytest.mark.parametrize(
    ("code", "permanent", "configuration"),
    [
        ("missing_scope", True, True),
        ("channel_not_found", True, False),
        ("internal_error", False, False),
    ],
)
def test_transport_inspects_api_error_inside_http_200(code, permanent, configuration):
    client = Mock()
    client.chat_postMessage.return_value = ApiResponse({"ok": False, "error": code})
    with pytest.raises(TransportError) as error:
        SlackTransport(client=client).send("D123", {"text": "hello"})
    assert error.value.permanent is permanent
    assert error.value.configuration is configuration


def test_transport_timeout_is_sanitized_and_retryable():
    client = Mock()
    client.chat_postMessage.side_effect = TimeoutError("xoxb-never-print-this")
    with pytest.raises(TransportError) as error:
        SlackTransport(client=client).send("D123", {"text": "hello"})
    assert str(error.value) == "network_error"
    assert not error.value.permanent


def test_transport_opens_private_conversation_and_updates_known_card():
    client = Mock()
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "D123"}}
    client.chat_update.return_value = {"ok": True, "channel": "D123", "ts": "123.0001"}
    transport = SlackTransport(client=client)
    assert transport.open_dm("U123") == "D123"
    result = transport.send("D123", {"text": "Updated", "blocks": []}, ts="123.0001")
    assert result == {"channel": "D123", "ts": "123.0001"}
    client.chat_postMessage.assert_not_called()
    assert client.chat_update.call_args.kwargs["blocks"] == []
    assert client.chat_update.call_args.kwargs["link_names"] is False


def test_transport_rejects_non_dm_result_instead_of_leaking_private_content():
    client = Mock()
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "C123"}}
    with pytest.raises(TransportError) as error:
        SlackTransport(client=client).open_dm("U123")
    assert error.value.code == "invalid_dm_channel"
    client.chat_postMessage.assert_not_called()


def test_web_client_disables_retries_and_sdk_payload_logging(monkeypatch):
    factory = Mock(return_value=SimpleNamespace())
    monkeypatch.setattr("game.chat.slack.WebClient", factory)
    make_web_client("xoxb-placeholder")
    assert factory.call_args.kwargs["retry_handlers"] == []
    logger = factory.call_args.kwargs["logger"]
    assert not logger.isEnabledFor(50)
    assert factory.call_args.kwargs["timeout"] == 5


@pytest.fixture
def listener_dependencies(monkeypatch, settings):
    from game.chat import runtime
    from game.management.commands import slack_listener

    settings.CHAT_ENABLED = True
    settings.CHAT_TRANSPORT = "slack"
    settings.SLACK_TEAM_ID = "T123"
    settings.SLACK_APP_ID = "A123"
    settings.SLACK_APP_TOKEN = "xapp-test-placeholder"
    settings.SLACK_BOT_TOKEN = "xoxb-test-placeholder"
    settings.RELEASE_ID = "test-release"
    calls = []
    stop = Mock()
    stop.is_set.side_effect = [False, True]
    client = Mock()
    client.socket_mode_request_listeners = []
    client.is_connected.return_value = True
    client.connect.side_effect = lambda: calls.append("connect")
    client.close.side_effect = lambda: calls.append("close")
    transport = Mock()
    transport.verify_team.side_effect = lambda _team: calls.append("verify_team")
    validate = Mock(side_effect=lambda _role: calls.append("validate"))
    schema = Mock(side_effect=lambda **_kwargs: calls.append("schema"))
    heartbeat = Mock(side_effect=lambda *_args, **_kwargs: calls.append("heartbeat"))
    factory = Mock(return_value=client)
    monkeypatch.setattr(runtime, "validate_configuration", validate)
    monkeypatch.setattr(runtime, "wait_for_schema", schema)
    monkeypatch.setattr(runtime, "heartbeat", heartbeat)
    monkeypatch.setattr(slack_listener, "make_web_client", Mock())
    monkeypatch.setattr(slack_listener, "SlackTransport", Mock(return_value=transport))
    monkeypatch.setattr(slack_listener, "SocketModeClient", factory)
    monkeypatch.setattr(slack_listener.threading, "Event", Mock(return_value=stop))
    monkeypatch.setattr(slack_listener.signal, "getsignal", Mock())
    monkeypatch.setattr(slack_listener.signal, "signal", Mock())
    monkeypatch.setattr(slack_listener.time, "monotonic", Mock(return_value=100))
    return SimpleNamespace(
        command=slack_listener.Command(),
        module=slack_listener,
        calls=calls,
        client=client,
        factory=factory,
        stop=stop,
        schema=schema,
        validate=validate,
        heartbeat=heartbeat,
    )


def test_listener_gates_connection_on_schema_heartbeats_and_shuts_down(listener_dependencies):
    dependencies = listener_dependencies
    dependencies.command.handle()
    assert dependencies.calls == [
        "validate",
        "schema",
        "verify_team",
        "connect",
        "heartbeat",
        "close",
    ]
    dependencies.validate.assert_called_once_with("slack")
    dependencies.schema.assert_called_once_with(timeout=120)
    dependencies.heartbeat.assert_called_once_with("slack", "test-release", connected=True)
    assert len(dependencies.client.socket_mode_request_listeners) == 1
    dependencies.client.close.assert_called_once()
    kwargs = dependencies.factory.call_args.kwargs
    assert not kwargs["logger"].isEnabledFor(50)
    assert kwargs["trace_enabled"] is False
    assert kwargs["all_message_trace_enabled"] is False


def test_listener_never_connects_with_pending_migrations(listener_dependencies):
    dependencies = listener_dependencies
    dependencies.schema.side_effect = CommandError("schema unavailable")
    with pytest.raises(CommandError, match="schema unavailable"):
        dependencies.command.handle()
    dependencies.factory.assert_not_called()
    dependencies.client.connect.assert_not_called()


def test_listener_exits_after_extended_disconnect_for_supervisor_restart(listener_dependencies):
    dependencies = listener_dependencies
    dependencies.stop.is_set.side_effect = [False, False]
    dependencies.client.is_connected.return_value = False
    dependencies.module.time.monotonic.side_effect = [100, 220]
    with pytest.raises(CommandError, match="did not recover"):
        dependencies.command.handle()
    assert dependencies.heartbeat.call_args.kwargs["connected"] is False
    dependencies.client.close.assert_called_once()
