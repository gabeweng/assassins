from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.db.models.functions import Lower


class Game(models.Model):
    class Status(models.TextChoices):
        SETUP = "setup"
        ACTIVE = "active"  # a round is running
        INTERMISSION = "intermission"  # between rounds: no targets, no kills
        FINISHED = "finished"

    name = models.CharField(max_length=200)
    host = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    timezone = models.CharField(max_length=64, default="America/New_York")
    confirm_timeout_min = models.PositiveIntegerField(default=30)
    report_deadline_min = models.PositiveIntegerField(default=10)
    round_length_hours = models.PositiveIntegerField(default=24)
    # At the end of each round, alive players with fewer confirmed kills than this in that
    # round are eliminated. 0 turns the rule off.
    kill_quota = models.PositiveSmallIntegerField(default=1)
    rules = models.TextField(blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SETUP)
    winner = models.ForeignKey(
        "Player", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    @property
    def current_round(self) -> "Round | None":
        return self.rounds.order_by("-number").first()


class Round(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="rounds")
    number = models.PositiveIntegerField()
    started_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["game", "number"]
        constraints = [models.UniqueConstraint(fields=["game", "number"], name="uniq_round_number")]

    def __str__(self):
        return f"Round {self.number}"


class Player(models.Model):
    class Status(models.TextChoices):
        ALIVE = "alive"
        PENDING = "pending"
        DEAD = "dead"
        REMOVED = "removed"

    class OutReason(models.TextChoices):
        KILLED = "killed"
        PURGED = "purged"  # missed the round's kill quota

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="players")
    display_name = models.CharField(max_length=100)
    # Login is display name + optional PIN. Empty pin_hash = no PIN set yet.
    pin_hash = models.CharField(max_length=128, blank=True)
    failed_pin_attempts = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    # Bumped whenever the PIN is set or reset; sessions with an older value are signed out.
    session_epoch = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ALIVE)
    died_at = models.DateTimeField(null=True, blank=True)
    killed_by = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    out_reason = models.CharField(max_length=16, choices=OutReason.choices, blank=True)
    out_round = models.ForeignKey(
        "Round", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint("game", Lower("display_name"), name="uniq_player_name_ci")
        ]

    def __str__(self):
        return self.display_name

    @property
    def has_pin(self) -> bool:
        return bool(self.pin_hash)

    @property
    def is_locked(self) -> bool:
        from django.utils import timezone

        return bool(self.locked_until and self.locked_until > timezone.now())

    def check_pin(self, pin: str) -> bool:
        return self.has_pin and check_password(pin, self.pin_hash)

    def set_pin_hash(self, pin: str | None) -> None:
        self.pin_hash = make_password(pin) if pin else ""


class GameEvent(models.Model):
    """Append-only audit log. A DB trigger blocks UPDATE/DELETE (see migration 0002)."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="events")
    seq = models.PositiveIntegerField()
    type = models.CharField(max_length=32)
    payload = models.JSONField(default=dict)
    actor = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["game", "seq"]
        constraints = [models.UniqueConstraint(fields=["game", "seq"], name="uniq_event_seq")]


class Assignment(models.Model):
    class Source(models.TextChoices):
        AUTO = "auto"
        MANUAL = "manual"
        INHERITED = "inherited"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="assignments")
    hunter = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="hunting")
    target = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="hunted_by")
    source = models.CharField(max_length=16, choices=Source.choices)
    active = models.BooleanField(default=True)
    created_by_event = models.ForeignKey(GameEvent, on_delete=models.CASCADE)


class KillReport(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        CONFIRMED = "confirmed"
        DISPUTED = "disputed"
        REJECTED = "rejected"
        REVERSED = "reversed"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="kills")
    round = models.ForeignKey(
        Round, null=True, blank=True, on_delete=models.SET_NULL, related_name="kills"
    )
    killer = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="kills_made")
    victim = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="kills_suffered")
    occurred_at = models.DateTimeField()
    reported_at = models.DateTimeField()
    location_text = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    flags = models.JSONField(default=list)
    # True if this report took the victim out of the ring (froze them).
    applied = models.BooleanField(default=False)
    # Who was hunting the victim when they left the ring; a revive re-inserts after them.
    victim_hunter = models.ForeignKey(
        Player, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-reported_at"]


# Register chat models with this existing Django app; no second domain model.
from .chat_models import (  # noqa: E402,F401
    ChatDelivery,
    ChatIntegration,
    ChatLink,
    ChatLinkCode,
    ChatReceipt,
    ChatThrottle,
    WorkerHeartbeat,
)
