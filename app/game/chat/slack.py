"""Socket Mode boundary and outbound Slack calls.

Socket envelopes arrive over an app-token-authenticated connection. These functions
still enforce workspace/app/user context; the application layer owns game permissions.
No provider response, callback body, token, or exception string is logged.
"""

import hashlib
import json
import logging
import math
import re
import time
from urllib.error import URLError

from django.db import close_old_connections
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackClientError
from slack_sdk.socket_mode.response import SocketModeResponse

from .renderers import render_reply

log = logging.getLogger("game.slack")
_ERROR = re.compile(r"^[a-z0-9_]{1,64}$")
_CONFIG_ERRORS = {
    "invalid_auth",
    "not_authed",
    "token_revoked",
    "account_inactive",
    "missing_scope",
    "not_allowed_token_type",
    "team_access_not_granted",
    "org_login_required",
}
_PERMANENT_ERRORS = {
    "channel_not_found",
    "not_in_channel",
    "is_archived",
    "user_not_found",
    "user_is_bot",
    "cannot_dm_bot",
    "cannot_dm_user",
    "restricted_action",
    "no_permission",
    "message_not_found",
    "cant_update_message",
    "invalid_blocks",
    "invalid_arguments",
    "no_text",
    "msg_too_long",
}


class TransportError(Exception):
    def __init__(self, code, retry_after=None, permanent=False, configuration=False):
        self.code = code if isinstance(code, str) and _ERROR.fullmatch(code) else "api_error"
        self.retry_after = retry_after
        self.permanent = permanent
        self.configuration = configuration
        super().__init__(self.code)


def quiet_sdk_logger():
    # The SDK can include WebSocket URLs, raw envelopes, and API response bodies in logs.
    # Pass an isolated disabled logger rather than depending on the root LOG_LEVEL.
    logger = logging.Logger("slack_sdk_private", level=logging.CRITICAL + 1)
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


def make_web_client(token):
    return WebClient(token=token, timeout=5, retry_handlers=[], logger=quiet_sdk_logger())


def _retry_seconds(headers):
    value = next((v for k, v in (headers or {}).items() if str(k).lower() == "retry-after"), 1)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else 1
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 1.0
    return max(1.0, value) if math.isfinite(value) else 1.0


def _provider_error(response):
    code = response.get("error", "api_error")
    code = code if isinstance(code, str) and _ERROR.fullmatch(code) else "api_error"
    status = getattr(response, "status_code", 200)
    if status == 429 or code in {"ratelimited", "rate_limited"}:
        return TransportError(
            "ratelimited", retry_after=_retry_seconds(getattr(response, "headers", {}))
        )
    return TransportError(
        code,
        permanent=code in _PERMANENT_ERRORS or code in _CONFIG_ERRORS,
        configuration=code in _CONFIG_ERRORS,
    )


class SlackTransport:
    def __init__(self, token=None, *, client=None):
        self.client = client if client is not None else make_web_client(token)

    def _call(self, method, **kwargs):
        try:
            response = getattr(self.client, method)(**kwargs)
        except SlackApiError as exc:
            raise _provider_error(exc.response) from None
        except (SlackClientError, TimeoutError, OSError, URLError):
            raise TransportError("network_error") from None
        if not response.get("ok", False):
            raise _provider_error(response)
        return response

    def verify_team(self, expected_team):
        response = self._call("auth_test")
        if response.get("team_id") != expected_team or not response.get("bot_id"):
            raise TransportError("wrong_workspace_or_token", permanent=True, configuration=True)

    def open_dm(self, user_id):
        if not isinstance(user_id, str) or not re.fullmatch(r"[UW][A-Z0-9]{1,63}", user_id):
            raise TransportError("invalid_recipient", permanent=True)
        response = self._call("conversations_open", users=user_id)
        channel = response.get("channel", {}).get("id", "")
        if not re.fullmatch(r"D[A-Z0-9]{1,63}", channel):
            raise TransportError("invalid_dm_channel", permanent=True)
        return channel

    def send(self, channel, message, ts=None):
        if not isinstance(channel, str) or not re.fullmatch(r"[CDG][A-Z0-9]{1,63}", channel):
            raise TransportError("invalid_channel", permanent=True)
        kwargs = {
            "channel": channel,
            "text": message["text"],
            "blocks": message.get("blocks", []),
            "parse": "none",
            "link_names": False,
        }
        if ts:
            response = self._call("chat_update", ts=ts, **kwargs)
        else:
            response = self._call(
                "chat_postMessage",
                mrkdwn=False,
                unfurl_links=False,
                unfurl_media=False,
                **kwargs,
            )
        result = {"channel": response.get("channel", channel), "ts": response.get("ts", ts)}
        if not result["ts"]:
            raise TransportError("invalid_message_response")
        return result


class InvalidEnvelope(Exception):
    pass


def _identity(request, expected_team, expected_app):
    payload = request.payload
    if not isinstance(payload, dict):
        raise InvalidEnvelope
    if request.type == "slash_commands":
        team = payload.get("team_id")
        user = payload.get("user_id")
        if payload.get("command") != "/assassins":
            raise InvalidEnvelope
        if not isinstance(payload.get("text", ""), str) or len(payload.get("text", "")) > 2048:
            raise InvalidEnvelope
        if not isinstance(payload.get("trigger_id"), str) or not payload["trigger_id"]:
            raise InvalidEnvelope
    elif request.type == "interactive":
        team_data, user_data = payload.get("team"), payload.get("user")
        if not isinstance(team_data, dict) or not isinstance(user_data, dict):
            raise InvalidEnvelope
        team, user = team_data.get("id"), user_data.get("id")
        if payload.get("type") != "block_actions" or payload.get("api_app_id") != expected_app:
            raise InvalidEnvelope
        actions = payload.get("actions")
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            raise InvalidEnvelope
        if actions[0].get("action_id") not in {
            "assassins_confirm",
            "assassins_dispute",
            "assassins_unlink",
            "assassins_open_web",
        }:
            raise InvalidEnvelope
        if actions[0].get("action_id") in {"assassins_confirm", "assassins_dispute"}:
            container, channel = payload.get("container", {}), payload.get("channel", {})
            if not isinstance(container, dict) or not isinstance(channel, dict):
                raise InvalidEnvelope
            channel_id = container.get("channel_id")
            if (
                not isinstance(channel_id, str)
                or not re.fullmatch(r"D[A-Z0-9]{1,63}", channel_id)
                or channel.get("id") != channel_id
                or not isinstance(container.get("message_ts"), str)
            ):
                raise InvalidEnvelope
    else:
        raise InvalidEnvelope
    if (
        team != expected_team
        or not isinstance(user, str)
        or not re.fullmatch(r"[UW][A-Z0-9]{1,63}", user)
        or (payload.get("api_app_id") is not None and payload["api_app_id"] != expected_app)
    ):
        raise InvalidEnvelope
    return team, user


def operation_key(request, team_id, user_id):
    payload = request.payload
    if request.type == "slash_commands":
        values = [request.type, team_id, user_id, payload["command"], payload["trigger_id"]]
    else:
        action = payload["actions"][0]
        container = payload.get("container", {})
        channel = payload.get("channel", {})
        if not isinstance(container, dict) or not isinstance(channel, dict):
            raise InvalidEnvelope
        if (
            not isinstance(action.get("action_id"), str)
            or not isinstance(action.get("action_ts"), str)
            or not isinstance(action.get("value", ""), str)
            or len(action.get("value", "")) > 2048
        ):
            raise InvalidEnvelope
        values = [
            request.type,
            team_id,
            user_id,
            action["action_id"],
            action["action_ts"],
            container.get("channel_id", channel.get("id")),
            container.get("message_ts"),
            action.get("value", ""),
        ]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


class SocketAdapter:
    def __init__(self, dispatch, *, team_id, app_id):
        if not re.fullmatch(r"T[A-Z0-9]{1,63}", team_id or "") or not re.fullmatch(
            r"A[A-Z0-9]{1,63}", app_id or ""
        ):
            raise ValueError("Configured Slack IDs are invalid")
        self.dispatch = dispatch
        self.team_id, self.app_id = team_id, app_id

    def __call__(self, client, request):
        started = time.monotonic()
        close_old_connections()
        try:
            try:
                team, user = _identity(request, self.team_id, self.app_id)
                # A URL button opens the existing website; it does not mutate game state.
                if (
                    request.type == "interactive"
                    and request.payload["actions"][0].get("action_id") == "assassins_open_web"
                ):
                    client.send_socket_mode_response(
                        SocketModeResponse(envelope_id=request.envelope_id)
                    )
                    return
                key = operation_key(request, team, user)
            except (InvalidEnvelope, KeyError, TypeError, ValueError):
                log.warning("slack_envelope_rejected", extra={"event": "slack_envelope_rejected"})
                if request.type == "slash_commands" and request.accepts_response_payload:
                    client.send_socket_mode_response(
                        SocketModeResponse(
                            envelope_id=request.envelope_id,
                            payload={
                                **render_reply(
                                    "error", {"text": "This command could not be verified."}
                                ),
                                "response_type": "ephemeral",
                            },
                        )
                    )
                elif request.type not in {"slash_commands", "interactive"}:
                    client.send_socket_mode_response(
                        SocketModeResponse(envelope_id=request.envelope_id)
                    )
                return
            try:
                reply = self.dispatch(
                    team_id=team,
                    user_id=user,
                    request_type=request.type,
                    payload=request.payload,
                    operation_key=key,
                )
                if not isinstance(reply, dict) or not isinstance(reply.get("text"), str):
                    raise ValueError("Invalid application reply")
            except Exception:
                # A missing ACK lets Slack surface/retry a failed button operation.
                # Never claim success if a database commit or durable feedback is uncertain.
                log.error("slack_dispatch_failed", extra={"event": "slack_dispatch_failed"})
                if request.type == "slash_commands" and request.accepts_response_payload:
                    client.send_socket_mode_response(
                        SocketModeResponse(
                            envelope_id=request.envelope_id,
                            payload={
                                **render_reply(
                                    "error",
                                    {"text": "The request failed. Please try again."},
                                ),
                                "response_type": "ephemeral",
                            },
                        )
                    )
                return
            response = (
                {
                    "text": reply["text"],
                    **({"blocks": reply["blocks"]} if "blocks" in reply else {}),
                    "response_type": "ephemeral",
                }
                if request.type == "slash_commands" and request.accepts_response_payload
                else None
            )
            client.send_socket_mode_response(
                SocketModeResponse(envelope_id=request.envelope_id, payload=response)
            )
            duration = round((time.monotonic() - started) * 1000)
            log.log(
                logging.WARNING if duration >= 2500 else logging.INFO,
                "slack_ack",
                extra={"event": "slack_ack", "duration_ms": duration},
            )
        finally:
            close_old_connections()
