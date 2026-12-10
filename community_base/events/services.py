from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import Count, Exists, OuterRef
from django.utils import timezone
from django.utils.text import slugify

from community_base.events.audiences import queue_audience_invitations
from community_base.events.models import (
    PUBLIC_EVENT_STATUSES,
    VISIBILITY_HIDDEN,
    Event,
    EventPublicIdSequence,
    EventRegistration,
    EventReminder,
    EventSeries,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.events.registration import enroll_series_registrants_in_event
from community_base.events.series_lookup import (
    EventSeriesLookupResult,
    EventSeriesLookupStatus,
    resolve_event_series,
)
from community_base.events.signals import event_cancelled, event_published, event_rescheduled
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.kernel.access import can_access
from community_base.kernel.conf import get
from community_base.kernel.hooks import resolve


def _locked_public_id_sequence():
    sequence, _created = EventPublicIdSequence.objects.get_or_create(
        pk=1, defaults={"next_public_id": 1}
    )
    return EventPublicIdSequence.objects.select_for_update().get(pk=sequence.pk)


def can_register_for_event(user, event):
    return event.status == "upcoming" and event.is_upcoming and can_access(user, event)


def host_profile_url(host):
    configured = get("HOST_PROFILE_RESOLVER")
    if configured is None:
        return None
    callback = resolve(configured) if isinstance(configured, str) else configured
    value = callback(host)
    return str(value) if value else None


@transaction.atomic
def allocate_public_id(event):
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.public_id is not None:
        return event.public_id
    sequence = _locked_public_id_sequence()
    candidate = sequence.next_public_id
    while Event.objects.filter(public_id=candidate).exists():
        candidate += 1
    Event.objects.filter(pk=event.pk, public_id__isnull=True).update(public_id=candidate)
    sequence.next_public_id = candidate + 1
    sequence.save(update_fields=("next_public_id", "updated_at"))
    return candidate


@transaction.atomic
def reserve_public_id(event, public_id):
    if not isinstance(public_id, int) or isinstance(public_id, bool) or public_id < 1:
        raise ValidationError("public_id must be a positive integer")
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.public_id not in {None, public_id}:
        raise ValidationError("Event public_id is immutable.")
    if Event.objects.exclude(pk=event.pk).filter(public_id=public_id).exists():
        raise ValidationError("public_id is already allocated")
    Event.objects.filter(pk=event.pk).update(public_id=public_id)
    sequence = _locked_public_id_sequence()
    if sequence.next_public_id <= public_id:
        sequence.next_public_id = public_id + 1
        sequence.save(update_fields=("next_public_id", "updated_at"))
    return public_id


def _after_commit(signal, event, **values):
    transaction.on_commit(lambda: signal.send(sender=Event, event=event, **values))


@transaction.atomic
def publish_event(event, *, previous_status=None):
    """Publish a session; forms supply the status before their transactional save."""
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.status not in {"draft", "upcoming"}:
        raise ValidationError("Only draft or upcoming events can be published.")
    previous_status = event.status if previous_status is None else previous_status
    first_publication = previous_status == "draft" and event.published_at is None
    event.status = "upcoming"
    event.published_at = event.published_at or timezone.now()
    event.save(update_fields=("status", "published_at", "updated_at"))
    event.public_id = allocate_public_id(event)
    if previous_status != "upcoming":
        series_occurrence_joined(event, invite_audiences=first_publication)
    _after_commit(event_published, event)
    return event


def _seat_standing_registrants_if_uncontended(event):
    if connection.features.has_select_for_update:
        # A caller may already hold the occurrence lock. Never wait here for
        # a signup or cancellation that locked the series first.
        try:
            with transaction.atomic():
                EventSeries.objects.select_for_update(no_key=True, nowait=True).get(
                    pk=event.event_series_id
                )
        except OperationalError as error:
            cause = error.__cause__
            if (getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)) != "55P03":
                raise
            return
    enroll_series_registrants_in_event(event)


@transaction.atomic
def series_occurrence_joined(event, *, invite_audiences=True):
    """A session that is still to come joined its series: seat, then invite.

    The one step every "a session joined a series" path shares (publishing it,
    attaching it, a site putting it there).  Standing registrants are seated
    in the caller's transaction if the series lock is available. The durable
    job covers concurrent standing signups and cancellations before inviting
    derived audiences.
    """
    if event.event_series_id is None or not event.is_upcoming:
        return event
    _seat_standing_registrants_if_uncontended(event)
    if not (invite_audiences and queue_audience_invitations(event)):
        handler = "events.reconcile_series_occurrence"
        dispatch_after_commit(
            handler,
            f"{handler}:{event.pk}:{event.event_series_id}",
            {"event_id": event.pk, "series_id": event.event_series_id},
        )
    return event


def finalize_event_edit(event, *, previous_status, previous_series_id):
    """Apply lifecycle changes common to API and Studio event edits."""
    if event.status == "upcoming":
        if previous_status != "upcoming":
            return publish_event(event, previous_status=previous_status or "draft")
        if event.public_id is None:
            event.public_id = allocate_public_id(event)
        if event.event_series_id != previous_series_id:
            series_occurrence_joined(event)
    elif event.status == "cancelled" and previous_status != "cancelled":
        return cancel_event(event)
    return event


@transaction.atomic
def cancel_event(event, *, reason=""):
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.status in {"completed", "archived"}:
        raise ValidationError("Completed or archived events cannot be cancelled.")
    if event.status == "cancelled":
        return event
    event.status = "cancelled"
    event.ics_sequence += 1
    event.save(update_fields=("status", "ics_sequence", "updated_at"))
    now = timezone.now()
    EventReminder.objects.filter(
        registration__event_id=event.pk, status=EventReminder.Status.PENDING
    ).update(
        status=EventReminder.Status.SKIPPED,
        reason="event_cancelled",
        completed_at=now,
        updated_at=now,
    )
    dispatch_after_commit(
        "events.notify_cancellation",
        f"events.cancellation:{event.pk}:{event.ics_sequence}",
        {"event_id": event.pk},
    )
    _after_commit(event_cancelled, event, reason=str(reason)[:500])
    return event


@transaction.atomic
def reschedule_event(event, *, start_datetime, end_datetime=None, reason=""):
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.status in {"completed", "cancelled", "archived"}:
        raise ValidationError("Closed events cannot be rescheduled.")
    if end_datetime is not None and end_datetime < start_datetime:
        raise ValidationError("Event end must not precede its start.")
    old_start = event.start_datetime
    old_end = event.end_datetime
    event.start_datetime = start_datetime
    event.end_datetime = end_datetime
    event.ics_sequence += 1
    event.save(update_fields=("start_datetime", "end_datetime", "ics_sequence", "updated_at"))
    _after_commit(
        event_rescheduled,
        event,
        old_start=old_start,
        old_end=old_end,
        reason=str(reason)[:500],
    )
    return event


@transaction.atomic
def create_weekly_occurrences(series, *, first_date, count, duration=timedelta(hours=1)):
    series = EventSeries.objects.select_for_update(no_key=True).get(pk=series.pk)
    if series.cadence != "weekly" or series.day_of_week is None or series.start_time is None:
        raise ValidationError("Series must define a weekly cadence.")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 104:
        raise ValidationError("count must be between 1 and 104")
    if duration <= timedelta(0):
        raise ValidationError("duration must be positive")
    try:
        zone = ZoneInfo(series.timezone)
    except ZoneInfoNotFoundError as error:
        raise ValidationError("Series timezone is invalid.") from error
    days_ahead = (series.day_of_week - first_date.weekday()) % 7
    first_day = first_date + timedelta(days=days_ahead)
    created = []
    next_position = (
        series.events.order_by("-series_position").values_list("series_position", flat=True).first()
        or 0
    ) + 1
    for offset in range(count):
        local_start = datetime.combine(
            first_day + timedelta(days=7 * offset), series.start_time, zone
        )
        position = next_position + offset
        created.append(
            Event.objects.create(
                event_series=series,
                series_position=position,
                title=f"{series.name} #{position}",
                slug=slugify(f"{series.name}-{position}")[:70],
                start_datetime=local_start,
                end_datetime=local_start + duration,
                timezone=series.timezone,
                required_level=series.required_level,
                status="draft",
            )
        )
    return tuple(created)


@transaction.atomic
def attach_event_to_series(event, series, *, position=None):
    """Attach an existing ``Event`` to an ``EventSeries``, assigning ``series_position``."""
    original_event = event
    series = EventSeries.objects.select_for_update(no_key=True).get(pk=series.pk)
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.event_series_id == series.pk and (
        position is None or event.series_position == position
    ):
        original_event.event_series = series
        original_event.series_position = event.series_position
        return event
    newly_attached = event.event_series_id != series.pk
    if position is None:
        last_position = (
            series.events.filter(series_position__isnull=False)
            .order_by("-series_position")
            .values_list("series_position", flat=True)
            .first()
            or 0
        )
        position = last_position + 1
    else:
        if not isinstance(position, int) or isinstance(position, bool) or position < 1:
            raise ValidationError("series_position must be a positive integer.")
        if series.events.exclude(pk=event.pk).filter(series_position=position).exists():
            raise ValidationError("series_position is already taken in this series.")
    event.event_series = series
    event.series_position = position
    event.save(update_fields=("event_series", "series_position", "updated_at"))
    original_event.event_series = series
    original_event.series_position = position
    if newly_attached and event.is_upcoming:
        series_occurrence_joined(event)
    return event


@transaction.atomic
def detach_event_from_series(event):
    """Detach an ``Event`` from its ``EventSeries`` and clear ``series_position``."""
    original_event = event
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.event_series_id is None and event.series_position is None:
        original_event.event_series = None
        original_event.series_position = None
        return event
    event.event_series = None
    event.series_position = None
    event.save(update_fields=("event_series", "series_position", "updated_at"))
    original_event.event_series = None
    original_event.series_position = None
    return event


@transaction.atomic
def publish_series_drafts(series):
    """Publish all draft occurrences belonging to ``series``."""
    series = EventSeries.objects.select_for_update(no_key=True).get(pk=series.pk)
    drafts = list(series.events.filter(status="draft").order_by("start_datetime", "pk"))
    published = [publish_event(item) for item in drafts]
    return tuple(published)


def is_entitled_for_series(user, series):
    """Return whether ``user`` may access a hidden series' gated pages.

    Staff are always entitled. Consuming sites can supply additional domain
    rules (for example cohort or sprint enrollment) through
    ``COMMUNITY_BASE["EVENT_SERIES_ENTITLEMENT_CHECK"]``.
    """
    if series is None or user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False):
        return True
    configured = get("EVENT_SERIES_ENTITLEMENT_CHECK")
    if configured is None:
        return False
    callback = resolve(configured) if isinstance(configured, str) else configured
    return bool(callback(user, series))


def public_series_queryset(*, include_hidden=False):
    """Return active ``EventSeries`` with at least one published occurrence."""
    published_events = Event.objects.filter(
        event_series_id=OuterRef("pk"),
        status__in=PUBLIC_EVENT_STATUSES,
    )
    qs = (
        EventSeries.objects.filter(is_active=True)
        .annotate(
            _has_published_events=Exists(published_events),
        )
        .filter(_has_published_events=True)
    )
    if not include_hidden:
        qs = qs.exclude(visibility=VISIBILITY_HIDDEN)
    return qs.order_by("-created_at")


def get_public_series(identifier, *, user=None):
    """Resolve an ``EventSeries`` by instance, pk, or slug enforcing visibility gates.

    Returns ``None`` when the series does not exist or is not visible to ``user``.
    Staff bypass both ``is_publicly_visible()`` and ``is_hidden``.
    """
    if isinstance(identifier, EventSeries):
        series = identifier
    else:
        lookup = resolve_event_series(identifier)
        if lookup.status != EventSeriesLookupStatus.FOUND:
            return None
        series = lookup.event_series
    is_staff = bool(getattr(user, "is_staff", False))
    if not is_staff and not series.is_publicly_visible():
        return None
    if series.is_hidden and not is_entitled_for_series(user, series):
        return None
    return series


def series_public_events(series, *, include_non_public=False):
    """Return chronologically ordered occurrences of ``series`` for public display."""
    qs = (
        series.events.annotate(registration_count=Count("registrations"))
        .prefetch_related("event_host_links__host")
        .order_by("start_datetime", "pk")
    )
    if not include_non_public:
        qs = qs.filter(status__in=PUBLIC_EVENT_STATUSES)
    return qs


def _valid_timezone_name(tz_name, fallback="UTC"):
    if not tz_name:
        return fallback
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return fallback
    return tz_name


def series_public_context(series, *, user=None):
    """Build reusable template/view context for a public event series page."""
    is_staff = bool(getattr(user, "is_staff", False))
    events = list(series_public_events(series, include_non_public=is_staff))
    upcoming_events = [item for item in events if item.is_upcoming]
    past_events = [item for item in events if item.is_past]

    is_authenticated = bool(user is not None and getattr(user, "is_authenticated", False))
    is_series_registered = False
    registered_event_ids = set()
    opted_out_event_ids = set()
    if is_authenticated:
        is_series_registered = SeriesRegistration.objects.filter(series=series, user=user).exists()
        registered_event_ids = set(
            EventRegistration.objects.filter(
                user=user,
                event__in=events,
                status__in=(
                    EventRegistration.Status.PENDING_VERIFICATION,
                    EventRegistration.Status.CONFIRMED,
                ),
            ).values_list("event_id", flat=True)
        )
        # A session the member skipped while staying registered for the series.
        opted_out_event_ids = set(
            SeriesOccurrenceOptOut.objects.filter(series=series, user=user).values_list(
                "event_id", flat=True
            )
        )

    has_upcoming_to_register = any(
        item.pk not in registered_event_ids and (not is_authenticated or can_access(user, item))
        for item in upcoming_events
    )
    return {
        "series": series,
        "events": events,
        "upcoming_events": upcoming_events,
        "past_events": past_events,
        "schedule_label": series.schedule_label,
        "is_series_registered": is_series_registered,
        "registered_event_ids": registered_event_ids,
        "opted_out_event_ids": opted_out_event_ids,
        "upcoming_count": len(upcoming_events),
        "has_upcoming_to_register": has_upcoming_to_register,
        # "Register for all sessions" is one standing registration.  It is
        # offered to every member who does not hold it yet, whether or not
        # a session is scheduled now: sessions added later are the point.
        "can_register_for_series": is_authenticated and not is_series_registered,
        "display_timezone": _valid_timezone_name(series.timezone),
    }


__all__ = [
    "EventSeriesLookupResult",
    "EventSeriesLookupStatus",
    "allocate_public_id",
    "attach_event_to_series",
    "can_register_for_event",
    "cancel_event",
    "create_weekly_occurrences",
    "detach_event_from_series",
    "get_public_series",
    "host_profile_url",
    "is_entitled_for_series",
    "publish_event",
    "publish_series_drafts",
    "public_series_queryset",
    "reschedule_event",
    "reserve_public_id",
    "resolve_event_series",
    "series_public_context",
    "series_public_events",
    "series_occurrence_joined",
]
