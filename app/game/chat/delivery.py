"""Leased delivery attempts with bounded retries. No network I/O in database transactions."""

import logging
import random
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from game import services
from game.chat_models import ChatDelivery, ChatIntegration, ChatLink
from game.models import Game, KillReport, Player

from .renderers import render_delivery
from .selectors import local_time, mission_snapshot, page_url, public_snapshot
from .slack import TransportError

log = logging.getLogger("game.chat.delivery")
S = ChatDelivery.Status
MAX_ATTEMPTS = 8


class FakeTransport:
    """Provider-free test/demo transport; logs never print rendered private messages."""

    def __init__(self):
        self.messages = []

    def open_dm(self, user_id):
        return "DFAKE" + user_id

    def send(self, channel, message, ts=None):
        ts = ts or f"{time.time_ns()}.fake"
        self.messages.append({"channel": channel, "message": message, "ts": ts})
        return {"channel": channel, "ts": ts}


@transaction.atomic
def claim(now=None):
    now = now or timezone.now()
    # A claim never locks joined integration/link rows. It commits before any such work.
    expired = Q(status=S.LEASED, lease_until__lte=now)
    ready = Q(status__in=[S.PENDING, S.RETRY], next_attempt_at__lte=now)
    row = (
        ChatDelivery.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(
            expired | ready,
            integration__enabled=True,
            integration__blocked_reason="",
            integration__team_id=settings.SLACK_TEAM_ID,
        )
        .order_by("next_attempt_at", "pk")
        .first()
    )
    if row is None:
        return None
    if row.attempts >= MAX_ATTEMPTS:
        # A crash can leave the last attempt leased without reaching finish().
        # Reclaiming it must not bypass the retry bound indefinitely.
        row.status = S.FAILED
        row.last_error = "retry_limit_exceeded"
        row.lease_owner, row.lease_until = None, None
        row.save(update_fields=["status", "last_error", "lease_owner", "lease_until"])
        return None
    row.status = S.LEASED
    row.lease_owner = uuid.uuid4()
    row.lease_until = now + timedelta(seconds=30)
    row.attempts += 1
    row.save(update_fields=["status", "lease_owner", "lease_until", "attempts"])
    return row


def _valid_link(row):
    link = row.link
    return bool(
        link
        and link.active
        and link.notifications
        and link.integration_id == row.integration_id
        and link.player.game_id == row.integration.game_id
        and link.epoch == link.player.session_epoch
    )


def current_data(row, now=None):
    now = now or timezone.now()
    integration, game = row.integration, row.integration.game
    if (
        not settings.CHAT_ENABLED
        or not integration.enabled
        or integration.team_id != settings.SLACK_TEAM_ID
        or row.generation != integration.generation
    ):
        return None
    if row.link_id and not _valid_link(row):
        return None
    if row.kind == "welcome":
        return {
            "text": f"Slack is linked to game #{game.pk}. "
            f"Use /assassins me {game.pk} for your private briefing. "
            "Use /assassins notifications off GAME to mute notifications.",
            "url": page_url(game.pk),
        }
    if row.kind == "assignment":
        snapshot = mission_snapshot(row.link.player, now)
        if not snapshot["target"]:
            return None
        return {
            "text": f"Your assignment changed in game #{game.pk}. "
            f"Use /assassins me {game.pk} to see your current briefing.",
            "url": page_url(game.pk),
        }
    if row.kind == "feedback":
        return {"text": row.payload["text"]}
    if row.kind in {"report", "report_reminder"}:
        report = (
            game.kills.select_related("killer", "victim", "round")
            .filter(pk=row.subject_id, victim_id=row.link.player_id)
            .first()
        )
        if report is None or (
            report.killer.game_id != game.pk
            or report.victim.game_id != game.pk
            or (report.round_id is not None and report.round.game_id != game.pk)
        ):
            return None
        clean = report.status == KillReport.Status.PENDING and not report.flags
        deadline = report.reported_at + timedelta(minutes=game.confirm_timeout_min)
        if row.kind == "report_reminder" and (
            not clean
            or game.status != Game.Status.ACTIVE
            or deadline != row.expected_deadline
            or deadline <= now
        ):
            return None
        # Never introduce an old, already-resolved card after an outage. Existing messages
        # do need updates so stale buttons disappear after web/tick actions.
        if (
            row.kind == "report"
            and not row.provider_ts
            and report.status not in {KillReport.Status.PENDING, KillReport.Status.DISPUTED}
        ):
            return None
        return {
            "game_id": game.pk,
            "game_name": game.name,
            "report_id": report.pk,
            "killer": report.killer.display_name,
            "status": report.status,
            "flags": report.flags,
            # Preserve the original website's timer policy: pending reports can
            # auto-confirm even when flagged. Only Slack's buttons require clean
            # pending reports; presentation must not promise a stopped timer.
            "auto_confirm_at": local_time(deadline, game)
            if report.status == KillReport.Status.PENDING and game.status == Game.Status.ACTIVE
            else None,
            "actionable": clean
            and report.applied
            and report.victim.status == Player.Status.PENDING,
            "url": page_url(game.pk),
        }
    if row.kind == "quota":
        rnd = game.current_round
        if (
            not rnd
            or rnd.pk != row.subject_id
            or rnd.ends_at != row.expected_deadline
            or (
                game.status != Game.Status.ACTIVE
                or rnd.ends_at <= now
                or row.link.player.status != Player.Status.ALIVE
                or not game.kill_quota
            )
        ):
            return None
        count = services.kill_counts(game, rnd).get(row.link.player_id, 0)
        if count >= game.kill_quota:
            return None
        return {
            "game_name": game.name,
            "round_number": rnd.number,
            "confirmed": count,
            "quota": game.kill_quota,
            "deadline": local_time(rnd.ends_at, game),
            "url": page_url(game.pk),
        }
    if row.kind == "host_review":
        data = {
            "game_name": game.name,
            "report_id": row.subject_id,
            "url": page_url(game.pk, host=True),
        }
        if row.subject_id:
            report = game.kills.filter(pk=row.subject_id).first()
            if report is None:
                return None
            open_report = report.status in {KillReport.Status.PENDING, KillReport.Status.DISPUTED}
            if not open_report and not row.provider_ts:
                return None
            data.update(resolved=not open_report, status=report.status)
        else:
            rnd = game.current_round
            count = game.kills.filter(
                status__in=[KillReport.Status.PENDING, KillReport.Status.DISPUTED]
            ).count()
            if (
                not rnd
                or rnd.ends_at != row.expected_deadline
                or rnd.ends_at > now
                or (not count or game.status != Game.Status.ACTIVE)
            ):
                return None
            data["open_count"] = count
        return data
    if row.kind == "round":
        rnd = game.current_round
        if row.subject_id != (rnd.pk if rnd else None):
            return None
        event_type = row.payload.get("event_type")
        if event_type == "GAME_FINISHED" and game.status != Game.Status.FINISHED:
            return None
        if event_type in {"ROUND_STARTED", "ROUND_DEADLINE_CHANGED"} and (
            game.status != Game.Status.ACTIVE
        ):
            return None
        if event_type == "ROUND_ENDED" and (not rnd or rnd.ended_at is None):
            return None
        if event_type == "GAME_REOPENED" and game.status not in {
            Game.Status.ACTIVE,
            Game.Status.INTERMISSION,
        }:
            return None
        return public_snapshot(game, event_type)
    raise ValueError("Unknown delivery kind")


@transaction.atomic
def finish(claimed, status, *, result=None, error="", delay=0, defer=False):
    row = ChatDelivery.objects.select_for_update().filter(pk=claimed.pk).first()
    if row is None or row.lease_owner != claimed.lease_owner:
        return False
    if result:
        row.provider_channel, row.provider_ts = result["channel"], result["ts"]
        row.sent_at = timezone.now()
    changed = row.revision != claimed.revision
    row.status = S.PENDING if changed else status
    row.next_attempt_at = timezone.now() + timedelta(seconds=0 if changed else delay)
    row.lease_owner, row.lease_until = None, None
    row.last_error = error
    if defer:
        row.attempts = max(0, row.attempts - 1)
    row.save()
    return True


@transaction.atomic
def cache_channel(integration_id, link_id, channel):
    initial = ChatIntegration.objects.get(pk=integration_id)
    Game.objects.select_for_update().get(pk=initial.game_id)
    ChatIntegration.objects.select_for_update().get(pk=integration_id)
    link = ChatLink.objects.select_for_update().get(pk=link_id)
    if link.active:
        link.dm_channel = channel
        link.save(update_fields=["dm_channel"])


@transaction.atomic
def block_integration(integration_id, error):
    initial = ChatIntegration.objects.get(pk=integration_id)
    Game.objects.select_for_update().get(pk=initial.game_id)
    ChatIntegration.objects.select_for_update().filter(pk=integration_id).update(
        blocked_reason=error
    )


class DeliveryWorker:
    def __init__(self, transport):
        self.transport = transport
        self.next_channel = {}
        self.provider_wait_until = 0.0

    def send_one(self):
        if time.monotonic() < self.provider_wait_until:
            return False
        claimed = claim()
        if claimed is None:
            return False
        started = time.monotonic()
        try:
            row = ChatDelivery.objects.select_related("integration__game", "link__player").get(
                pk=claimed.pk
            )
            data = current_data(row)
            if data is None:
                finish(claimed, S.SUPERSEDED)
                return True
            if row.link_id:
                channel = row.link.dm_channel
                if not channel:
                    channel = self.transport.open_dm(row.link.user_id)
                    cache_channel(row.integration_id, row.link_id, channel)
                    row = ChatDelivery.objects.select_related(
                        "integration__game", "link__player"
                    ).get(pk=row.pk)
                    data = current_data(row)
                    if data is None:
                        finish(claimed, S.SUPERSEDED)
                        return True
            else:
                channel = (
                    row.integration.host_channel_id
                    if row.kind == "host_review"
                    else row.integration.public_channel_id
                )
                if not channel:
                    finish(claimed, S.SUPERSEDED)
                    return True
            wait = self.next_channel.get(channel, 0) - time.monotonic()
            if wait > 0:
                finish(claimed, S.RETRY, delay=wait, defer=True)
                return True
            message = render_delivery(row.kind, data, action_token=str(row.action_token))
            result = self.transport.send(channel, message, ts=row.provider_ts or None)
            self.next_channel[channel] = time.monotonic() + 1.1
            finish(claimed, S.SENT, result=result)
            log.info(
                "chat_delivery_sent",
                extra={
                    "event": "chat_delivery_sent",
                    "delivery_id": row.pk,
                    "game_id": row.integration.game_id,
                    "kind": row.kind,
                    "attempt": claimed.attempts,
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )
        except TransportError as exc:
            failed = exc.permanent or claimed.attempts >= MAX_ATTEMPTS
            delay = exc.retry_after or min(60, 2 ** min(claimed.attempts, 6)) + random.random()
            if exc.retry_after:
                # One configured workspace. A workspace pause conservatively respects all
                # method/channel limits; do not probe other queued messages during Retry-After.
                self.provider_wait_until = time.monotonic() + delay
            finish(claimed, S.FAILED if failed else S.RETRY, error=exc.code, delay=delay)
            if exc.configuration:
                block_integration(claimed.integration_id, exc.code)
            log.warning(
                "chat_delivery_failed" if failed else "chat_delivery_retry",
                extra={
                    "event": "chat_delivery_failed" if failed else "chat_delivery_retry",
                    "delivery_id": claimed.pk,
                    "code": exc.code,
                    "attempt": claimed.attempts,
                },
            )
        except Exception:
            # Safe bounded retry, without rendering exception arguments that may contain
            # a provider body or private game data. The host panel exposes the failure.
            finish(
                claimed,
                S.FAILED if claimed.attempts >= MAX_ATTEMPTS else S.RETRY,
                error="internal_error",
                delay=30,
            )
            log.error(
                "chat_delivery_internal_error",
                extra={"event": "chat_delivery_internal_error", "delivery_id": claimed.pk},
            )
        return True
