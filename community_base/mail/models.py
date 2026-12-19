from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class EmailDelivery(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        QUEUED = "queued", "Queued"
        LEASED = "leased", "Leased"
        PROVIDER_ACCEPTED = "provider_accepted", "Provider accepted"
        DELIVERED = "delivered", "Delivered"
        RETRYABLE = "retryable", "Retryable"
        AMBIGUOUS = "ambiguous", "Ambiguous"
        SUPPRESSED = "suppressed", "Suppressed"
        DEAD = "dead", "Dead"
        HARD_BOUNCED = "hard_bounced", "Hard bounced"
        COMPLAINED = "complained", "Complained"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    idempotency_key = models.CharField(max_length=200, unique=True)
    purpose = models.CharField(max_length=128)
    category = models.CharField(max_length=64, blank=True, default="")
    template_key = models.CharField(max_length=128)
    template_version = models.PositiveIntegerField(default=1)
    recipient_email = models.EmailField(max_length=254)
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="community_base_email_deliveries",
    )
    context_hash = models.CharField(max_length=64)
    context_data = models.JSONField(default=dict)
    transport_options = models.JSONField(default=dict)
    sender_id = models.CharField(max_length=128, blank=True, default="")
    state = models.CharField(max_length=32, choices=State.choices, default=State.PENDING)
    external_message_id = models.CharField(max_length=128, blank=True, default="")
    reason_code = models.CharField(max_length=128, blank=True, default="")
    job = models.ForeignKey(
        "cb_jobs.JobIntent",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="email_deliveries",
    )
    related_object_type = models.CharField(max_length=128, blank=True, default="")
    related_object_id = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "id")
        indexes = [
            models.Index(fields=("state", "created_at"), name="cb_mail_state_created"),
            models.Index(fields=("purpose", "created_at"), name="cb_mail_purpose_created"),
        ]

    def __str__(self) -> str:
        return f"{self.purpose}:{self.id}"


class PendingUnsubscribe(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPLIED = "applied", "Applied"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    unsubscribe_token = models.CharField(max_length=128, unique=True)
    token_fingerprint = models.CharField(max_length=32, db_index=True)
    scope = models.CharField(max_length=16)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    last_outcome = models.CharField(max_length=32, blank=True, default="")
    accepted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=("status", "accepted_at"), name="cb_mail_unsub_status")]

    def __str__(self) -> str:
        return self.token_fingerprint


class CallbackEvent(models.Model):
    event_id = models.CharField(max_length=128, unique=True)
    delivery = models.ForeignKey(
        EmailDelivery,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="callback_events",
    )
    event_type = models.CharField(max_length=64, default="delivery.updated")
    state = models.CharField(
        max_length=32,
        choices=EmailDelivery.State.choices,
        blank=True,
        default="",
    )
    reason_code = models.CharField(max_length=128, blank=True, default="")
    sequence = models.BigIntegerField(null=True, blank=True)
    occurred_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("received_at", "id")
        indexes = [models.Index(fields=("event_type", "occurred_at"), name="cb_mail_cb_type_time")]

    def __str__(self) -> str:
        return self.event_id


class ServiceAnnouncement(models.Model):
    """One staff-authored service announcement sent to an event, series, or cohort audience.

    The audience is frozen when the announcement is queued and submitted to Relay
    as one batch. `status` and the counts are a snapshot from the last time the
    package wrote the row; `announcements.summarize_announcements` returns what
    the delivery projection holds now, which is what Studio displays.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        QUEUED = "queued", "Queued"
        SENT = "sent", "Sent"
        PARTIAL = "partial", "Partially sent"
        FAILED = "failed", "Failed"
        SUPPRESSED = "suppressed", "All suppressed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    scope_type = models.CharField(max_length=32)
    scope_id = models.CharField(max_length=128)
    scope_label = models.CharField(max_length=300, blank=True, default="")
    audience_mode = models.CharField(max_length=32, default="confirmed")
    subject = models.CharField(max_length=200)
    body = models.TextField()
    body_html = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="authored_service_announcements",
    )
    idempotency_key = models.CharField(max_length=200, unique=True)
    recipient_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    suppressed_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    queued_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    submission_job = models.ForeignKey(
        "cb_jobs.JobIntent",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="service_announcements",
    )
    relay_submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "id")
        indexes = [
            models.Index(
                fields=("scope_type", "scope_id", "created_at"),
                name="cb_mail_ann_scope_created",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.scope_type}:{self.scope_id} - {self.subject}"


class ServiceAnnouncementRecipient(models.Model):
    """One member of an announcement's frozen audience.

    The row is the dedupe record and carries the consent decision made when the
    announcement was queued. `delivery` is the projection of the message Relay
    holds for this member, and its `state` is what Studio shows; `status` is a
    coarse snapshot, brought in line with the delivery each time the package
    stores the announcement. A member Relay holds is `pending` here until Relay
    reports the send.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        SUPPRESSED = "suppressed", "Suppressed"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    announcement = models.ForeignKey(
        ServiceAnnouncement,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    recipient_email = models.EmailField(max_length=254)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    reason_code = models.CharField(max_length=128, blank=True, default="")
    delivery = models.ForeignKey(
        EmailDelivery,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="service_announcement_recipients",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("announcement", "recipient_email"),
                name="cb_mail_ann_recipient_uq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.announcement_id}:{self.status}"


class SequenceEnrollment(models.Model):
    """One run of a named email sequence for a member."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.SlugField(max_length=100)
    started_at = models.DateTimeField()
    next_at = models.DateTimeField(null=True)
    stopped_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("user", "key"), name="cb_mail_sequence_once")
        ]
        indexes = [models.Index(fields=("key", "next_at"), name="cb_mail_sequence_due")]

    def __str__(self) -> str:
        return f"{self.key}:{self.pk}"


class SequenceStep(models.Model):
    """A scheduled step whose linked durable delivery owns its send state."""

    enrollment = models.ForeignKey(
        SequenceEnrollment, on_delete=models.CASCADE, related_name="steps"
    )

    class Trigger(models.TextChoices):
        DAY = "day", "Enrollment day"
        ACTIVITY = "activity", "Inactivity or stage completion"

    trigger = models.CharField(max_length=8, choices=Trigger.choices, default=Trigger.DAY)
    day = models.PositiveSmallIntegerField(null=True)
    event_key = models.CharField(max_length=64, blank=True)
    activity_revision = models.PositiveIntegerField(null=True)
    reply_to = models.EmailField(blank=True)
    scheduled_at = models.DateTimeField()
    purpose = models.CharField(max_length=128)
    template_key = models.CharField(max_length=128)
    category = models.CharField(max_length=64)
    sender = models.CharField(max_length=128, blank=True)
    context = models.JSONField(default=dict)
    delivery = models.OneToOneField(
        EmailDelivery, null=True, on_delete=models.PROTECT, related_name="sequence_step"
    )

    class Meta:
        ordering = ("day", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("enrollment", "day"), name="cb_mail_sequence_step_once"
            ),
            models.UniqueConstraint(
                fields=("enrollment", "event_key"),
                condition=~models.Q(event_key=""),
                name="cb_mail_sequence_event_once",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(trigger="day", day__isnull=False, event_key="")
                    | (models.Q(trigger="activity", day__isnull=True) & ~models.Q(event_key=""))
                ),
                name="cb_mail_sequence_trigger_shape",
            ),
        ]

    def __str__(self) -> str:
        key = self.event_key or f"day-{self.day}"
        return f"{self.enrollment_id}:{key}"


class SequencePace(models.Model):
    """Stall evaluation state for the current stage of a sequence run."""

    enrollment = models.OneToOneField(
        SequenceEnrollment, primary_key=True, on_delete=models.CASCADE, related_name="pace"
    )
    stages = models.JSONField()
    nudge_one = models.JSONField()
    nudge_two = models.JSONField()
    stage_index = models.PositiveIntegerField(default=0)
    stage_started_at = models.DateTimeField()
    last_progress_at = models.DateTimeField(null=True)
    last_reply_at = models.DateTimeField(null=True)
    nudge_one_at = models.DateTimeField(null=True)
    next_check_at = models.DateTimeField(null=True, db_index=True)
    revision = models.PositiveIntegerField(default=0)
    suppressed = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"{self.enrollment_id}:stage-{self.stage_index}"
