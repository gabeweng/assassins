"""Mutable chat state, kept separate from the immutable game audit history."""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class ChatIntegration(models.Model):
    game = models.OneToOneField("game.Game", on_delete=models.CASCADE, related_name="chat")
    team_id = models.CharField(max_length=64)
    enabled = models.BooleanField(default=True)
    public_channel_id = models.CharField(max_length=64, blank=True)
    host_channel_id = models.CharField(max_length=64, blank=True)
    blocked_reason = models.CharField(max_length=64, blank=True)
    last_seq = models.PositiveIntegerField(default=0)
    generation = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)


class ChatLinkCode(models.Model):
    integration = models.ForeignKey(ChatIntegration, on_delete=models.CASCADE)
    player = models.ForeignKey("game.Player", on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True)
    epoch = models.PositiveIntegerField()
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ChatLink(models.Model):
    integration = models.ForeignKey(ChatIntegration, on_delete=models.CASCADE, related_name="links")
    player = models.ForeignKey("game.Player", on_delete=models.CASCADE, related_name="chat_links")
    user_id = models.CharField(max_length=64)
    epoch = models.PositiveIntegerField()
    after_seq = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)
    notifications = models.BooleanField(default=True)
    dm_channel = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["integration", "user_id"], condition=Q(active=True), name="chat_active_user"
            ),
            models.UniqueConstraint(
                fields=["integration", "player"],
                condition=Q(active=True),
                name="chat_active_player",
            ),
        ]


class ChatReceipt(models.Model):
    key = models.CharField(max_length=64, unique=True)
    integration = models.ForeignKey(ChatIntegration, on_delete=models.CASCADE)
    user_id = models.CharField(max_length=64)
    kind = models.CharField(max_length=32)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class ChatDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        LEASED = "leased"
        RETRY = "retry"
        SENT = "sent"
        SUPERSEDED = "superseded"
        FAILED = "failed"

    integration = models.ForeignKey(
        ChatIntegration, on_delete=models.CASCADE, related_name="deliveries"
    )
    link = models.ForeignKey(ChatLink, on_delete=models.CASCADE, null=True, blank=True)
    dedupe_key = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=32)
    subject_id = models.PositiveBigIntegerField(null=True, blank=True)
    event_seq = models.PositiveIntegerField(null=True, blank=True)
    generation = models.PositiveIntegerField()
    expected_deadline = models.DateTimeField(null=True, blank=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    revision = models.PositiveIntegerField(default=1)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_owner = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=64, blank=True)
    provider_channel = models.CharField(max_length=64, blank=True)
    provider_ts = models.CharField(max_length=64, blank=True)
    action_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="chat_delivery_due"),
            models.Index(fields=["lease_until"], name="chat_delivery_lease"),
        ]


class ChatThrottle(models.Model):
    """Small database-backed per-user command/link attempt budget."""

    key = models.CharField(max_length=64, unique=True)
    window_at = models.DateTimeField(default=timezone.now)
    count = models.PositiveIntegerField(default=0)


class WorkerHeartbeat(models.Model):
    role = models.CharField(max_length=32)
    instance = models.CharField(max_length=128)
    release = models.CharField(max_length=128)
    connected = models.BooleanField(default=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["role", "instance"], name="chat_worker_instance")
        ]
