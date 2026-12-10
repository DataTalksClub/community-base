import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.text import slugify

from community_base.kernel.access import LEVEL_OPEN

EVENT_STATUSES = (
    ("draft", "Draft"),
    ("upcoming", "Upcoming"),
    ("completed", "Completed"),
    ("cancelled", "Cancelled"),
    ("archived", "Archived"),
)
EVENT_KINDS = (
    ("standard", "Standard"),
    ("workshop", "Workshop"),
    ("meetup", "Meetup"),
    ("q_and_a", "Q&A"),
)
EVENT_PLATFORMS = (("zoom", "Zoom"), ("custom", "Custom URL"), ("in_person", "In person"))
HOST_KINDS = (("host", "Host"), ("instructor", "Instructor"), ("speaker", "Speaker"))
SERIES_CADENCES = (("weekly", "Weekly"), ("none", "No fixed cadence"))
WEEKDAYS = tuple(
    enumerate(("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))
)
PUBLIC_EVENT_STATUSES = ("upcoming", "completed")
WEEKLY_GAP_DAYS = 7
WEEKLY_GAP_TOLERANCE_DAYS = 1

# Issue #249 (donor: AI-Shipping-Labs/website #1660). A NEW, separate flag from
# ``is_active``: ``is_active`` only affects the series' own detail page (an inactive
# series is dropped from public listings and its own page 404s). ``visibility``
# controls whether the series' occurrences appear on discovery surfaces (public event
# listings, sitemaps, feeds) at all. A hidden series stays reachable by direct URL and
# keeps working for recaps and registration; only discovery is affected.
VISIBILITY_PUBLIC = "public"
VISIBILITY_HIDDEN = "hidden"
EVENT_SERIES_VISIBILITY_CHOICES = (
    (VISIBILITY_PUBLIC, "Public listing"),
    (VISIBILITY_HIDDEN, "Hidden series"),
)


class TimestampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Host(TimestampedModel):
    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=200, unique=True)
    kind = models.CharField(max_length=20, choices=HOST_KINDS, default="host")
    external_ref = models.CharField(max_length=255, blank=True, default="")
    title = models.CharField(max_length=200, blank=True, default="")
    bio = models.TextField(blank=True, default="")
    bio_html = models.TextField(blank=True, default="")
    photo_url = models.URLField(max_length=500, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class EventSeries(TimestampedModel):
    name = models.CharField(max_length=300)
    slug = models.SlugField(max_length=300, unique=True)
    description = models.TextField(blank=True, default="")
    description_html = models.TextField(blank=True, default="")
    cadence = models.CharField(max_length=20, choices=SERIES_CADENCES, default="weekly")
    day_of_week = models.IntegerField(choices=WEEKDAYS, null=True, blank=True)
    start_time = models.TimeField(null=True, blank=True)
    timezone = models.CharField(max_length=100, default="Europe/Berlin")
    required_level = models.IntegerField(default=LEVEL_OPEN)
    is_active = models.BooleanField(default=True)
    visibility = models.CharField(
        max_length=10,
        choices=EVENT_SERIES_VISIBILITY_CHOICES,
        default=VISIBILITY_PUBLIC,
        help_text=(
            "Issue #249: 'hidden' removes every occurrence of this series from "
            "discovery surfaces (public listings, sitemaps, feeds) for every viewer. "
            "This is separate from 'is_active', which only affects the series' own "
            "public page. The series and its events stay reachable by direct URL and "
            "keep working for recaps and registration."
        ),
    )

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:300]
        if self.description:
            from community_base.content_sync.rendering import render_markdown

            self.description_html = render_markdown(self.description)
        else:
            self.description_html = ""
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        from community_base.events.routing import event_series_url

        return event_series_url(self)

    def clean(self):
        super().clean()
        if self.cadence == "weekly" and (self.day_of_week is None or self.start_time is None):
            raise ValidationError("Weekly series require a day and start time.")
        if self.cadence == "none" and (self.day_of_week is not None or self.start_time is not None):
            raise ValidationError("Cadence-free series cannot define a day or start time.")

    @property
    def event_count(self):
        return self.events.count()

    @property
    def published_event_count(self):
        return self.events.filter(status__in=PUBLIC_EVENT_STATUSES).count()

    @property
    def is_hidden(self):
        """True when ``visibility='hidden'`` (issue #249).

        A hidden series is removed from discovery surfaces for every viewer. It stays
        reachable by direct URL, and its events keep working for recaps and
        registration.
        """
        return self.visibility == VISIBILITY_HIDDEN

    def is_publicly_visible(self):
        """Return True when a non-staff visitor may load the public series page."""
        return bool(self.is_active and self.published_event_count > 0)

    @property
    def cadence_prefix(self):
        """Short 'Every <weekday>' prefix for compact event cards."""
        if self.cadence == "weekly" and self.day_of_week is not None:
            return f"Every {self.get_day_of_week_display()}"
        return ""

    @property
    def list_badge_label(self):
        """Neutral pill label for a series occurrence on public timelines."""
        return "Series"

    def _visible_occurrences(self):
        return list(
            self.events.filter(status__in=PUBLIC_EVENT_STATUSES).order_by("start_datetime", "pk")
        )

    @staticmethod
    def _event_local_start(occurrence):
        try:
            zone = ZoneInfo(occurrence.timezone)
        except ZoneInfoNotFoundError:
            zone = ZoneInfo("UTC")
        return occurrence.start_datetime.astimezone(zone)

    @property
    def is_regular_cadence(self):
        """True only when visible occurrences follow the stored weekly cadence."""
        if self.cadence != "weekly" or self.day_of_week is None or self.start_time is None:
            return False
        occurrences = self._visible_occurrences()
        if len(occurrences) < 2:
            return False
        for occurrence in occurrences:
            local = self._event_local_start(occurrence)
            if local.weekday() != self.day_of_week:
                return False
            if (local.hour, local.minute) != (self.start_time.hour, self.start_time.minute):
                return False
        for earlier, later in zip(occurrences, occurrences[1:], strict=False):
            gap_days = (later.start_datetime - earlier.start_datetime).days
            if not (
                WEEKLY_GAP_DAYS - WEEKLY_GAP_TOLERANCE_DAYS
                <= gap_days
                <= WEEKLY_GAP_DAYS + WEEKLY_GAP_TOLERANCE_DAYS
            ):
                return False
        return True

    @property
    def schedule_label(self):
        """Human-readable schedule summary derived from visible occurrences."""
        if self.is_regular_cadence:
            return (
                f"{self.get_cadence_display()} on "
                f"{self.get_day_of_week_display()} at "
                f"{self.start_time.strftime('%H:%M')} {self.timezone}"
            )
        occurrences = self._visible_occurrences()
        if not occurrences:
            return ""
        count = len(occurrences)
        first = self._event_local_start(occurrences[0])
        last = self._event_local_start(occurrences[-1])
        noun = "session" if count == 1 else "sessions"
        first_str = first.strftime("%a, %b %d, %Y")
        if count == 1:
            return f"{count} {noun} · {first_str}"
        last_str = last.strftime("%a, %b %d, %Y")
        return f"{count} {noun} · {first_str} – {last_str}"


class Event(TimestampedModel):
    content_id = models.UUIDField(unique=True, null=True, blank=True)
    public_id = models.PositiveIntegerField(unique=True, null=True, blank=True, editable=False)
    slug = models.SlugField(max_length=300, db_index=True)
    title = models.CharField(max_length=1000)
    description = models.TextField(blank=True, default="")
    description_html = models.TextField(blank=True, default="")
    kind = models.CharField(max_length=20, choices=EVENT_KINDS, default="standard")
    platform = models.CharField(max_length=20, choices=EVENT_PLATFORMS, default="zoom")
    start_datetime = models.DateTimeField(db_index=True)
    end_datetime = models.DateTimeField(null=True, blank=True)
    timezone = models.CharField(max_length=100, default="Europe/Berlin")
    zoom_meeting_id = models.CharField(max_length=255, blank=True, default="")
    zoom_join_url = models.URLField(max_length=500, blank=True, default="")
    location = models.CharField(max_length=300, blank=True, default="")
    tags = models.JSONField(default=list, blank=True)
    required_level = models.IntegerField(default=LEVEL_OPEN)
    status = models.CharField(max_length=20, choices=EVENT_STATUSES, default="draft", db_index=True)
    max_participants = models.PositiveIntegerField(null=True, blank=True)
    recording_url = models.URLField(max_length=500, blank=True, default="")
    recording_s3_url = models.URLField(max_length=500, blank=True, default="")
    recording_embed_url = models.URLField(max_length=500, blank=True, default="")
    transcript_url = models.URLField(max_length=500, blank=True, default="")
    transcript_text = models.TextField(blank=True, default="")
    timestamps = models.JSONField(default=list, blank=True)
    materials = models.JSONField(default=list, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    ics_sequence = models.PositiveIntegerField(default=0)
    calendar_uid = models.CharField(max_length=400, unique=True, null=True, blank=True)
    source_repo = models.CharField(  # noqa: DJ001 -- provisional AISL schema compatibility.
        max_length=300, null=True, blank=True, default=None
    )
    source_path = models.CharField(  # noqa: DJ001 -- provisional AISL schema compatibility.
        max_length=500, null=True, blank=True, default=None
    )
    source_commit = models.CharField(  # noqa: DJ001 -- provisional AISL schema compatibility.
        max_length=64, null=True, blank=True, default=None
    )
    event_series = models.ForeignKey(
        EventSeries, null=True, blank=True, on_delete=models.SET_NULL, related_name="events"
    )
    series_position = models.PositiveIntegerField(null=True, blank=True)
    title_is_auto = models.BooleanField(default=True)
    hosts = models.ManyToManyField(Host, through="EventHost", related_name="events", blank=True)

    class Meta:
        ordering = ("-start_datetime", "pk")
        constraints = (
            models.CheckConstraint(
                condition=Q(end_datetime__isnull=True)
                | Q(end_datetime__gte=models.F("start_datetime")),
                name="events_event_end_after_start",
            ),
            models.CheckConstraint(
                condition=Q(public_id__isnull=True) | Q(public_id__gt=0),
                name="events_event_public_id_positive",
            ),
            models.UniqueConstraint(
                fields=("event_series", "series_position"),
                condition=Q(event_series__isnull=False, series_position__isnull=False),
                name="events_event_series_position_unique",
            ),
        )

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.title)[:70]
        if not self.calendar_uid:
            self.calendar_uid = f"event-{uuid.uuid4()}@community-base"
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).values("public_id").first()
            if original is not None and original["public_id"] != self.public_id:
                raise ValidationError("Event public_id is immutable.")
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        from community_base.events.routing import event_url

        return event_url(self)

    def clean(self):
        super().clean()
        if self.end_datetime is not None and self.end_datetime < self.start_datetime:
            raise ValidationError({"end_datetime": "Event end must not precede its start."})
        if bool(self.event_series_id) != bool(self.series_position):
            raise ValidationError("Series and series position must be set together.")

    @property
    def effective_end_datetime(self):
        return self.end_datetime or self.start_datetime + timedelta(hours=1)

    @property
    def is_upcoming(self):
        return self.status == "upcoming" and timezone.now() < self.effective_end_datetime

    @property
    def is_past(self):
        if self.status in {"completed", "cancelled", "archived"}:
            return True
        return self.status == "upcoming" and timezone.now() >= self.effective_end_datetime

    @property
    def ordered_hosts(self):
        return [
            link.host for link in self.event_host_links.select_related("host").order_by("position")
        ]


class EventHost(models.Model):
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="event_host_links")
    host = models.ForeignKey(Host, on_delete=models.PROTECT, related_name="event_host_links")
    position = models.PositiveIntegerField(default=0)
    role = models.CharField(max_length=20, choices=HOST_KINDS, default="host")

    class Meta:
        ordering = ("position", "pk")
        constraints = (
            models.UniqueConstraint(
                fields=("event", "host", "role"), name="events_event_host_role_unique"
            ),
            models.UniqueConstraint(
                fields=("event", "position"), name="events_event_host_position_unique"
            ),
        )

    def __str__(self):
        return f"{self.event} - {self.host} ({self.role})"


class EventPublicIdSequence(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    next_public_id = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = (
            models.CheckConstraint(condition=Q(id=1), name="events_public_id_sequence_singleton"),
            models.CheckConstraint(
                condition=Q(next_public_id__gt=0), name="events_public_id_sequence_positive"
            ),
        )

    def __str__(self):
        return f"Next public event ID: {self.next_public_id}"


class EventRegistration(models.Model):
    class Status(models.TextChoices):
        PENDING_VERIFICATION = "pending_verification", "Pending verification"
        CONFIRMED = "confirmed", "Confirmed"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"
        ATTENDED = "attended", "Attended"
        NO_SHOW = "no_show", "No show"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="registrations")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="event_registrations",
    )
    original_email = models.EmailField()
    normalized_email = models.EmailField()
    display_name = models.CharField(max_length=200, blank=True, default="")
    timezone = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.PENDING_VERIFICATION, db_index=True
    )
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    verification_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    attended_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(null=True, blank=True)
    privacy_notice_version = models.CharField(max_length=40, blank=True, default="")
    privacy_acknowledged_at = models.DateTimeField(null=True, blank=True)
    newsletter_consent = models.BooleanField(null=True, blank=True)
    newsletter_consent_version = models.CharField(max_length=40, blank=True, default="")
    newsletter_consent_source = models.CharField(max_length=80, blank=True, default="")
    newsletter_consented_at = models.DateTimeField(null=True, blank=True)
    acquisition_metadata = models.JSONField(default=dict, blank=True)
    abuse_metadata = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "id")
        constraints = (
            models.UniqueConstraint(
                fields=("event", "normalized_email"),
                name="events_registration_event_email_unique",
            ),
            models.UniqueConstraint(
                fields=("event", "user"),
                condition=Q(user__isnull=False),
                name="events_registration_event_user_unique",
            ),
            models.CheckConstraint(
                condition=Q(version__gt=0), name="events_registration_version_positive"
            ),
            models.CheckConstraint(
                condition=Q(normalized_email=Lower("normalized_email")),
                name="events_registration_email_normalized",
            ),
        )

    def __str__(self):
        return f"{self.normalized_email} - {self.event}"

    @property
    def is_active(self):
        return self.status in {self.Status.PENDING_VERIFICATION, self.Status.CONFIRMED}


class SeriesRegistration(models.Model):
    series = models.ForeignKey(
        EventSeries, on_delete=models.CASCADE, related_name="series_registrations"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="event_series_registrations",
    )
    registered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-registered_at", "pk")
        constraints = (
            models.UniqueConstraint(
                fields=("series", "user"), name="events_series_registration_unique"
            ),
        )

    def __str__(self):
        return f"{self.user} - {self.series}"


class SeriesOccurrenceOptOut(models.Model):
    series = models.ForeignKey(
        EventSeries, on_delete=models.CASCADE, related_name="occurrence_opt_outs"
    )
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="series_opt_outs")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="event_series_occurrence_opt_outs",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "pk")
        constraints = (
            models.UniqueConstraint(
                fields=("event", "user"), name="events_series_occurrence_opt_out_unique"
            ),
        )

    def __str__(self):
        return f"{self.user} - opted out of {self.event}"

    def clean(self):
        super().clean()
        if self.event_id and self.series_id and self.event.event_series_id != self.series_id:
            raise ValidationError("Opt-out event must belong to its series.")


class EventAudienceInvitation(models.Model):
    """One member of a derived audience invited to one event, once.

    A site names the audiences a series reaches (``EVENT_SERIES_AUDIENCE_PROVIDER``,
    for example the registrants of the course cohort the series belongs to).  When a
    session joins the series, each of them gets one row here: the row is the record
    that the person was invited, so a retry, a replay or a second audience never
    invites them twice.  It holds no seat: registering stays the person's own choice.

    ``status`` is what the site's mailer (``EVENT_AUDIENCE_INVITATION_MAILER``)
    reported; ``delivery`` is the mail it recorded.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        QUEUED = "queued", "Queued"
        SENT = "sent", "Sent"
        SUPPRESSED = "suppressed", "Suppressed"
        SKIPPED = "skipped", "Skipped"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="audience_invitations")
    audience_key = models.CharField(max_length=100)
    audience_label = models.CharField(max_length=300, blank=True, default="")
    recipient_email = models.EmailField(max_length=254)
    context = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    reason = models.CharField(max_length=128, blank=True, default="")
    delivery = models.ForeignKey(
        "cb_mail.EmailDelivery",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="event_audience_invitations",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = (
            # One invitation per person per session, whichever audience named them.
            models.UniqueConstraint(
                fields=("event", "recipient_email"),
                name="events_audience_invitation_recipient_unique",
            ),
        )

    def __str__(self):
        return f"{self.recipient_email} - invited to {self.event}"


class EventReminder(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed"
        SENT = "sent", "Sent"
        SKIPPED = "skipped", "Skipped"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    registration = models.ForeignKey(
        EventRegistration, on_delete=models.PROTECT, related_name="reminders"
    )
    registration_version = models.PositiveIntegerField()
    interval = models.CharField(max_length=32)
    scheduled_for = models.DateTimeField(db_index=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=128, blank=True, default="")
    delivery = models.ForeignKey(
        "cb_mail.EmailDelivery",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="event_reminders",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("scheduled_for", "id")
        constraints = (
            models.UniqueConstraint(
                fields=("registration", "registration_version", "interval"),
                name="events_reminder_registration_version_interval_unique",
            ),
        )

    def __str__(self):
        return f"{self.registration} ({self.interval})"


class EventFeedback(TimestampedModel):
    registration = models.OneToOneField(
        EventRegistration, on_delete=models.PROTECT, related_name="feedback"
    )
    rating = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=(MinValueValidator(1), MaxValueValidator(5)),
    )
    comment = models.TextField(blank=True, default="")
    would_change = models.TextField(blank=True, default="")

    class Meta:
        ordering = ("-created_at", "pk")

    def __str__(self):
        return f"{self.registration} ({self.rating or 'no rating'})"

    def clean(self):
        super().clean()
        if not (
            self.rating is not None
            or (self.comment or "").strip()
            or (self.would_change or "").strip()
        ):
            raise ValidationError("Please leave a rating or a comment.")


class EventIntegrationAttempt(TimestampedModel):
    class Status(models.TextChoices):
        STARTING = "starting", "Starting"
        PROVIDER_REQUESTED = "provider_requested", "Provider requested"
        SUCCEEDED = "succeeded", "Succeeded"
        AMBIGUOUS = "ambiguous", "Ambiguous"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, editable=False)
    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="integration_attempts")
    operation = models.CharField(max_length=64)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.STARTING)
    result_reference = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ("-created_at", "id")

    def __str__(self):
        return f"{self.operation}:{self.id} ({self.status})"
