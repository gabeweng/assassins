"""Authorized command execution. Transport receipt and mutation commit together."""

import re
import shlex
import time

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import F
from django.utils import timezone

from game import services
from game.chat_models import ChatDelivery, ChatIntegration, ChatLink, ChatLinkCode, ChatReceipt
from game.models import Game
from game.services import GameError

from .identity import consume_budget, digest, event_tail, redeem_locked, require_link
from .projection import enqueue, welcome_link
from .renderers import render_reply
from .runtime import bound_transaction
from .selectors import mission_snapshot, page_url, public_snapshot


def _budget(start):
    if time.monotonic() - start > 2:
        # Before leaving atomic(): roll back rather than acknowledge an uncertain late action.
        raise OperationalError("Chat request exceeded its database response budget.")


def _integration_id(team_id, user_id, game_id=None):
    qs = ChatIntegration.objects.filter(enabled=True, team_id=team_id)
    if game_id is not None:
        result = qs.filter(game_id=game_id).first()
    else:
        choices = list(
            qs.filter(
                links__active=True,
                links__user_id=user_id,
                links__epoch=F("links__player__session_epoch"),
            ).distinct()[:2]
        )
        if len(choices) > 1:
            raise GameError("Specify your game ID, for example /assassins me 12.")
        result = choices[0] if choices else None
    if result is None:
        raise GameError("No enabled linked game was found. Ask your host for a linking code.")
    return result.pk


def _lock_context(integration_id, team_id):
    initial = ChatIntegration.objects.get(pk=integration_id)
    Game.objects.select_for_update().get(pk=initial.game_id)
    integration = (
        ChatIntegration.objects.select_for_update().select_related("game").get(pk=integration_id)
    )
    if not integration.enabled or integration.team_id != team_id:
        raise GameError("This game integration is disabled or belongs to another workspace.")
    return integration


def _link(integration, user_id):
    link = (
        ChatLink.objects.select_for_update(of=("self",))
        .select_related("player", "integration")
        .filter(integration=integration, user_id=user_id, active=True)
        .first()
    )
    if link is None:
        raise GameError("Link your account with a host-issued code first.")
    return require_link(link)


def _number(value):
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise GameError("Use a numeric game ID.") from None
    if not 0 < result < 2**63:
        raise GameError("Invalid game ID.")
    return result


def dispatch(*, team_id, user_id, request_type, payload, operation_key):
    start = time.monotonic()
    if not settings.CHAT_ENABLED or team_id != settings.SLACK_TEAM_ID:
        raise GameError("Slack is not enabled for this workspace.")
    if not re.fullmatch(r"[UW][A-Z0-9]+", user_id):
        raise GameError("Invalid Slack identity.")
    key = digest(f"{team_id}:{user_id}:{operation_key}")
    if request_type == "interactive":
        consume_budget(team_id, user_id)
        return _action(team_id, user_id, payload, key, start)
    if request_type != "slash_commands" or payload.get("command") != "/assassins":
        raise GameError("Unsupported Slack request.")
    try:
        text = payload.get("text", "")
        if not isinstance(text, str) or len(text) > 1000:
            raise GameError("Command is too long.")
        try:
            args = shlex.split(text)
        except ValueError:
            raise GameError("Invalid quoting. Use /assassins help.") from None
        command = args.pop(0).lower() if args else "help"
        consume_budget(team_id, user_id, linking=command == "link")
        if command == "help":
            return render_reply("help", {})
        if command == "link":
            if len(args) != 2:
                raise GameError("Use /assassins link GAME CODE.")
            game_id, code = _number(args[0]), args[1]
        elif command == "notifications":
            if len(args) != 2 or args[0] not in {"on", "off"}:
                raise GameError("Use /assassins notifications on|off GAME.")
            game_id = _number(args[1])
        elif command in {"me", "status", "rules", "report", "unlink"}:
            if len(args) > 1:
                raise GameError("Specify at most one game ID.")
            game_id = _number(args[0]) if args else None
        else:
            raise GameError("Unknown command. Use /assassins help.")
        with transaction.atomic():
            bound_transaction()
            integration_id = _integration_id(team_id, user_id, game_id)
            integration = _lock_context(integration_id, team_id)
            _budget(start)
            if command == "link":
                old = ChatReceipt.objects.filter(key=key, integration=integration).first()
                if old:
                    return old.result
                link = redeem_locked(integration, user_id, code)
                result = render_reply(
                    "success",
                    {
                        "text": f"Linked to game {integration.game_id}. "
                        "Private notifications are on. Use /assassins me."
                    },
                )
                ChatReceipt.objects.create(
                    key=key, integration=integration, user_id=user_id, kind=command, result=result
                )
            else:
                link = _link(integration, user_id)
                if command == "me":
                    result = render_reply("mission", mission_snapshot(link.player))
                elif command == "status":
                    result = render_reply("status", public_snapshot(integration.game))
                elif command == "rules":
                    result = render_reply(
                        "rules",
                        {
                            "game_name": integration.game.name,
                            "rules": integration.game.rules,
                            "url": page_url(integration.game_id),
                        },
                    )
                elif command == "report":
                    result = render_reply(
                        "report_link",
                        {"game_id": integration.game_id, "url": page_url(integration.game_id)},
                    )
                elif command == "unlink":
                    value = signing.dumps(
                        {"link": link.pk, "epoch": link.epoch}, salt="chat.unlink"
                    )
                    result = render_reply(
                        "unlink_confirmation", {"game_id": integration.game_id, "value": value}
                    )
                else:
                    old = ChatReceipt.objects.filter(key=key, integration=integration).first()
                    if old:
                        return old.result
                    link.notifications = args[0] == "on"
                    if link.notifications:
                        link.after_seq = event_tail(integration.game)
                    link.save(update_fields=["notifications", "after_seq"])
                    if link.notifications:
                        welcome_link(integration, link)
                    result = render_reply(
                        "success",
                        {"text": f"Private notifications are now {args[0]} for this game."},
                    )
                    ChatReceipt.objects.create(
                        key=key,
                        integration=integration,
                        user_id=user_id,
                        kind=command,
                        result=result,
                    )
            _budget(start)
            return result
    except GameError as exc:
        return render_reply("error", {"text": str(exc)})


@transaction.atomic
def _action(team_id, user_id, payload, key, start):
    # Bound the initial nonce/link lookup as well as the subsequent locked mutation.
    bound_transaction()
    actions = payload.get("actions", [])
    if payload.get("type") != "block_actions" or len(actions) != 1:
        raise GameError("Unsupported interaction.")
    action = actions[0]
    action_id, value = action.get("action_id"), action.get("value", "")
    delivery = None
    if action_id == "assassins_unlink":
        try:
            data = signing.loads(value, salt="chat.unlink", max_age=600)
            initial_link = ChatLink.objects.get(pk=data["link"])
        except (signing.BadSignature, KeyError, TypeError, ValueError, ChatLink.DoesNotExist):
            raise GameError("This unlink confirmation has expired.") from None
        integration_id = initial_link.integration_id
    elif action_id in {"assassins_confirm", "assassins_dispute"}:
        try:
            delivery = ChatDelivery.objects.select_related("link").get(
                action_token=value, kind="report"
            )
        except (ValueError, ValidationError, ChatDelivery.DoesNotExist):
            raise GameError("Unknown report action.") from None
        integration_id = delivery.integration_id
    else:
        raise GameError("Unsupported action.")
    with transaction.atomic():
        bound_transaction()
        integration = _lock_context(integration_id, team_id)
        if action_id == "assassins_unlink":
            # A committed unlink deliberately makes the active link disappear.
            # Its exact actor-bound retry must still receive the durable receipt.
            old = ChatReceipt.objects.filter(
                key=key, integration=integration, user_id=user_id, kind=action_id
            ).first()
            if old:
                return old.result
        link = _link(integration, user_id)
        if delivery:
            if (
                delivery.link_id != link.pk
                or delivery.generation != integration.generation
                or not link.notifications
            ):
                raise GameError("This report action is no longer valid for this account.")
            container = payload.get("container", {})
            if (
                delivery.provider_channel
                and container.get("channel_id") != delivery.provider_channel
            ):
                raise GameError("Invalid message context.")
            if delivery.provider_ts and container.get("message_ts") != delivery.provider_ts:
                raise GameError("Invalid message context.")
        elif data["epoch"] != link.epoch or initial_link.pk != link.pk:
            raise GameError("This unlink action is no longer valid.")
        old = ChatReceipt.objects.filter(key=key, integration=integration).first()
        if old:
            return old.result
        _budget(start)
        if action_id == "assassins_unlink":
            link.active = False
            link.save(update_fields=["active"])
            ChatLinkCode.objects.filter(
                integration=integration, player_id=link.player_id, used_at=None
            ).update(used_at=timezone.now())
            text = "Your Slack link was revoked. Ask the host for a new code to reconnect."
            # The interaction ACK is empty. Do not queue to a revoked identity;
            # the confirmation copy explains how to verify with the next command.
        else:
            try:
                with transaction.atomic():
                    report = services.respond_as_player(
                        link.player, delivery.subject_id, action_id.removeprefix("assassins_")
                    )
                text = f"Report #{report.pk} is now {report.status}."
            except GameError as exc:
                text = str(exc)
            enqueue(integration, "feedback", key, link=link, payload={"text": text})
        result = {"text": text}
        ChatReceipt.objects.create(
            key=key, integration=integration, user_id=user_id, kind=action_id, result=result
        )
        _budget(start)
        return result
