"""Committed game events -> durable intents. All writers lock game before integration."""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from game.chat_models import ChatDelivery, ChatIntegration
from game.models import Game, KillReport, Player

from .identity import digest

S = ChatDelivery.Status
REPORT_EVENTS = {
    "KILL_REPORTED",
    "KILL_CONFIRMED",
    "KILL_DISPUTED",
    "KILL_REJECTED",
    "KILL_REVERSED",
    "KILL_FLAGS_CHANGED",
}
ROUND_EVENTS = {
    "ROUND_STARTED",
    "ROUND_ENDED",
    "ROUND_DEADLINE_CHANGED",
    "GAME_FINISHED",
    "GAME_REOPENED",
}


def enqueue(
    integration,
    kind,
    key,
    *,
    link=None,
    subject_id=None,
    event_seq=None,
    expected_deadline=None,
    payload=None,
    refresh=False,
):
    """Caller owns game/integration locks. Refresh a card without stealing its active lease."""
    dedupe = digest(f"{integration.pk}:{integration.generation}:{kind}:{key}")
    values = {
        "integration": integration,
        "generation": integration.generation,
        "kind": kind,
        "link": link,
        "subject_id": subject_id,
        "event_seq": event_seq,
        "expected_deadline": expected_deadline,
        "payload": payload or {},
    }
    row, created = ChatDelivery.objects.get_or_create(dedupe_key=dedupe, defaults=values)
    if refresh and not created:
        row = ChatDelivery.objects.select_for_update().get(pk=row.pk)
        for field, value in values.items():
            setattr(row, field, value)
        row.revision = F("revision") + 1
        row.attempts = 0
        row.next_attempt_at = timezone.now()
        row.last_error = ""
        if row.status != S.LEASED:
            row.status = S.PENDING
        row.save()
        row.refresh_from_db()
    return row


def active_links(integration, seq=None):
    links = integration.links.filter(
        active=True, notifications=True, epoch=F("player__session_epoch")
    ).select_related("player")
    if seq is not None:
        links = links.filter(after_seq__lt=seq)
    return links


def reconcile_report(integration, report, seq=None):
    for link in active_links(integration, seq).filter(player_id=report.victim_id):
        # Existing reports receive a current-state card through explicit welcome reconciliation.
        enqueue(
            integration,
            "report",
            f"{link.pk}:{report.pk}",
            link=link,
            subject_id=report.pk,
            event_seq=seq,
            refresh=True,
        )
    needs_host = report.status in {KillReport.Status.PENDING, KillReport.Status.DISPUTED} and (
        report.flags or report.status == KillReport.Status.DISPUTED
    )
    existing_host_card = integration.deliveries.filter(
        kind="host_review", subject_id=report.pk, generation=integration.generation
    ).exists()
    if integration.host_channel_id and (needs_host or existing_host_card):
        enqueue(
            integration,
            "host_review",
            f"report:{report.pk}",
            subject_id=report.pk,
            event_seq=seq,
            refresh=True,
        )


def welcome_link(integration, link):
    if not link.notifications:
        return
    enqueue(integration, "welcome", str(link.pk), link=link, refresh=True)
    for report in integration.game.kills.filter(
        victim_id=link.player_id, status__in=[KillReport.Status.PENDING, KillReport.Status.DISPUTED]
    ):
        enqueue(
            integration,
            "report",
            f"{link.pk}:{report.pk}",
            link=link,
            subject_id=report.pk,
            refresh=True,
        )


@transaction.atomic
def project_game(integration_id, batch_size=40):
    initial = ChatIntegration.objects.get(pk=integration_id)
    game = Game.objects.select_for_update().get(pk=initial.game_id)
    integration = ChatIntegration.objects.select_for_update().get(pk=integration_id)
    if not integration.enabled or integration.team_id != settings.SLACK_TEAM_ID:
        return 0
    events = list(game.events.filter(seq__gt=integration.last_seq).order_by("seq")[:batch_size])
    for event in events:
        payload = event.payload
        if event.type == "TARGET_ASSIGNED":
            for link in active_links(integration, event.seq).filter(
                player_id=payload.get("hunter")
            ):
                enqueue(
                    integration,
                    "assignment",
                    str(link.pk),
                    link=link,
                    event_seq=event.seq,
                    refresh=True,
                )
        elif event.type in REPORT_EVENTS:
            report = game.kills.filter(pk=payload.get("report")).first()
            if report:
                reconcile_report(integration, report, event.seq)
                if event.type in {"KILL_REPORTED", "KILL_FLAGS_CHANGED"}:
                    # A second report may have flagged an already-delivered first card.
                    for other in game.kills.filter(victim_id=report.victim_id).exclude(
                        pk=report.pk
                    ):
                        if other.status in {KillReport.Status.PENDING, KillReport.Status.DISPUTED}:
                            reconcile_report(integration, other, event.seq)
        elif event.type in ROUND_EVENTS and integration.public_channel_id:
            # One current-state message per transition; repeated deadline events coalesce.
            rnd = (
                game.rounds.filter(number=payload["round"]).first()
                if payload.get("round")
                else game.current_round
            )
            subject = payload.get("round") or (rnd.number if rnd else 0)
            enqueue(
                integration,
                "round",
                f"{event.type}:{subject}",
                event_seq=event.seq,
                subject_id=rnd.pk if rnd else None,
                payload={"event_type": event.type},
                refresh=True,
            )
        integration.last_seq = event.seq
    if events:
        integration.save(update_fields=["last_seq"])
    return len(events)


def project_all():
    if not settings.CHAT_ENABLED:
        return 0
    count = 0
    for pk in ChatIntegration.objects.filter(
        enabled=True, team_id=settings.SLACK_TEAM_ID
    ).values_list("pk", flat=True):
        count += project_game(pk)
    return count


@transaction.atomic
def schedule_game(integration_id, now):
    initial = ChatIntegration.objects.get(pk=integration_id)
    game = Game.objects.select_for_update().get(pk=initial.game_id)
    integration = ChatIntegration.objects.select_for_update().get(pk=integration_id)
    if (
        not integration.enabled
        or integration.team_id != settings.SLACK_TEAM_ID
        or game.status != Game.Status.ACTIVE
    ):
        return 0
    from game.services import kill_counts

    rnd = game.current_round
    count = 0
    if rnd and rnd.ended_at is None and now < rnd.ends_at <= now + timedelta(minutes=30):
        scores = kill_counts(game, rnd)
        if game.kill_quota:
            for link in active_links(integration).filter(player__status=Player.Status.ALIVE):
                if scores.get(link.player_id, 0) < game.kill_quota:
                    enqueue(
                        integration,
                        "quota",
                        f"{rnd.pk}:{link.pk}:{rnd.ends_at.isoformat()}",
                        link=link,
                        subject_id=rnd.pk,
                        expected_deadline=rnd.ends_at,
                    )
                    count += 1
    for report in game.kills.filter(status=KillReport.Status.PENDING, flags=[]):
        deadline = report.reported_at + timedelta(minutes=game.confirm_timeout_min)
        if game.confirm_timeout_min > 5 and now < deadline <= now + timedelta(minutes=5):
            for link in active_links(integration).filter(player_id=report.victim_id):
                enqueue(
                    integration,
                    "report_reminder",
                    f"{report.pk}:{link.pk}:{deadline.isoformat()}",
                    link=link,
                    subject_id=report.pk,
                    expected_deadline=deadline,
                )
                count += 1
    if (
        rnd
        and rnd.ends_at <= now
        and integration.host_channel_id
        and game.kills.filter(
            status__in=[KillReport.Status.PENDING, KillReport.Status.DISPUTED]
        ).exists()
    ):
        enqueue(
            integration,
            "host_review",
            f"overdue:{rnd.pk}:{rnd.ends_at.isoformat()}",
            expected_deadline=rnd.ends_at,
        )
        count += 1
    return count


def schedule_reminders(now=None):
    if not settings.CHAT_ENABLED:
        return 0
    now = now or timezone.now()
    return sum(
        schedule_game(pk, now)
        for pk in ChatIntegration.objects.filter(
            enabled=True, team_id=settings.SLACK_TEAM_ID
        ).values_list("pk", flat=True)
    )
