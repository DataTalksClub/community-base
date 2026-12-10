from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from community_base.events.models import (
    Event,
    EventRegistration,
    EventSeries,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.events.signals import (
    event_registered,
    event_unregistered,
    series_occurrence_enrolled,
    series_registered,
    series_registration_cancelled,
)
from community_base.kernel.access import can_access
from community_base.kernel.hooks import configured_callable

#: ``acquisition_metadata["source"]`` of a seat a standing series registration
#: created.  Ending that registration cancels these and no others.
SERIES_SEAT_SOURCE = "series-registration"
#: ``acquisition_metadata["series_enrollment"]``: which fan-out created the seat.
#: ``registration`` is the member's own "register for all sessions";
#: ``occurrence`` is a session added later.
SERIES_ENROLLMENT_REGISTRATION = "registration"
SERIES_ENROLLMENT_OCCURRENCE = "occurrence"
_ENROLLMENTS = (SERIES_ENROLLMENT_REGISTRATION, SERIES_ENROLLMENT_OCCURRENCE)
_SERIES_CANCELLED = "cancelled_by_series"


@dataclass(frozen=True)
class SeriesEnrollmentSummary:
    registered: int
    already_registered: int
    no_access: int
    opted_out: int
    total_occurrences: int


@dataclass(frozen=True)
class SeriesCancellationSummary:
    #: A standing registration existed and is now gone.
    registered: bool
    #: The seats it created at sessions still to come, now cancelled.
    cancelled: int


def _require_member(user):
    if user is None or not getattr(user, "is_authenticated", False):
        raise PermissionDenied("Authentication is required to register.")


def _require_available(event, user):
    if not event.is_upcoming:
        raise ValidationError("Event registration is not open.")
    if not can_access(user, event):
        raise PermissionDenied("This registration requires additional access.")


def _emit_after_commit(signal, registration):
    transaction.on_commit(
        lambda: signal.send(
            sender=EventRegistration,
            registration=registration,
            event=registration.event,
            user=registration.user,
        )
    )


def _member_email(user):
    """The member's address as a seat stores it, or ``""`` when there is none."""
    return str(getattr(user, "email", "") or "").strip().lower()


def is_series_seat(registration):
    """Whether a standing series registration created ``registration``."""
    return (registration.acquisition_metadata or {}).get("source") == SERIES_SEAT_SOURCE


def clear_series_seat_source(registration):
    """Convert a reactivated seat to a direct seat before saving it."""
    metadata = registration.acquisition_metadata or {}
    if is_series_seat(registration):
        metadata.pop("source")
        metadata.pop("series_enrollment", None)
        metadata.pop("series_id", None)
    metadata.pop(_SERIES_CANCELLED, None)


@transaction.atomic
def register_for_event(event, user):
    _require_member(user)
    event = Event.objects.select_for_update(of=("self",)).get(pk=event.pk)
    _require_available(event, user)
    email = _member_email(user)
    registration = (
        EventRegistration.objects.select_for_update(of=("self",))
        .filter(event=event, normalized_email=email)
        .first()
    )
    now = timezone.now()
    changed = False
    if registration is None:
        registration = EventRegistration.objects.create(
            event=event,
            user=user,
            original_email=user.email,
            normalized_email=email,
            status=EventRegistration.Status.CONFIRMED,
            verified_at=now,
        )
        changed = True
    else:
        if registration.user_id not in {None, user.pk}:
            raise ValidationError("Registration email belongs to another member.")
        if registration.status != EventRegistration.Status.CONFIRMED:
            registration.version += 1
            registration.status = EventRegistration.Status.CONFIRMED
            registration.user = user
            registration.original_email = user.email
            registration.verified_at = now
            registration.cancelled_at = None
            registration.attended_at = None
            clear_series_seat_source(registration)
            registration.save(
                update_fields=(
                    "version",
                    "status",
                    "user",
                    "original_email",
                    "verified_at",
                    "cancelled_at",
                    "attended_at",
                    "acquisition_metadata",
                    "updated_at",
                )
            )
            changed = True
        elif registration.user_id is None:
            registration.user = user
            registration.save(update_fields=("user", "updated_at"))
    SeriesOccurrenceOptOut.objects.filter(event=event, user=user).delete()
    if changed:
        _emit_after_commit(event_registered, registration)
    return registration, changed


@transaction.atomic
def unregister_from_event(event, user):
    _require_member(user)
    registration = (
        EventRegistration.objects.select_for_update(of=("self",))
        .filter(event=event, user=user)
        .first()
    )
    if registration is None or registration.status == EventRegistration.Status.CANCELLED:
        return registration, False
    if registration.status == EventRegistration.Status.ATTENDED:
        raise ValidationError("An attended registration cannot be cancelled.")
    registration.status = EventRegistration.Status.CANCELLED
    registration.version += 1
    registration.cancelled_at = timezone.now()
    registration.save(update_fields=("status", "version", "cancelled_at", "updated_at"))
    if (
        event.event_series_id
        and SeriesRegistration.objects.filter(series_id=event.event_series_id, user=user).exists()
    ):
        SeriesOccurrenceOptOut.objects.get_or_create(
            event=event,
            user=user,
            defaults={"series_id": event.event_series_id},
        )
    _emit_after_commit(event_unregistered, registration)
    return registration, True


def _eligible_occurrences(series):
    # Soonest first: the order every fan-out locks and seats them in.
    return [
        event
        for event in series.events.exclude(status__in=("draft", "cancelled", "archived")).order_by(
            "start_datetime", "pk"
        )
        if event.is_upcoming
    ]


def may_auto_enroll(user, event):
    """Whether a fan-out may seat ``user`` at ``event``.

    The session must still be ahead and the member must be able to access it.
    A site adds its own rules (a registration rule, room left) through
    ``COMMUNITY_BASE["EVENT_ENROLLMENT_GATE"]``; without one these two are the
    whole answer.
    """
    if not event.is_upcoming or not can_access(user, event):
        return False
    gate = configured_callable("EVENT_ENROLLMENT_GATE")
    return True if gate is None else bool(gate(user, event))


def _enrollment_seater():
    return configured_callable("EVENT_ENROLLMENT_SEATER") or seat_member


def _seat_releaser():
    return configured_callable("EVENT_SEAT_RELEASER") or release_seat


@transaction.atomic
def seat_member(event, user, *, enrollment=SERIES_ENROLLMENT_REGISTRATION):
    """The default fan-out seat: confirmed, and created only.

    A seat the member already holds, in any state, is left exactly as it is.
    A seat they cancelled is their decision about that session: taking it back
    is what ``register_for_event`` is for, and only an explicit registration
    does it.  Returns ``(None, False)`` when the session can no longer be
    joined, so a fan-out skips it instead of failing whole.
    """
    if enrollment not in _ENROLLMENTS:
        raise ValueError("unknown series enrollment")
    _require_member(user)
    email = _member_email(user)
    if not email:
        return None, False
    locked = Event.objects.select_for_update(of=("self",)).get(pk=event.pk)
    if (
        locked.event_series_id != event.event_series_id
        or not locked.is_upcoming
        or not can_access(user, locked)
    ):
        return None, False
    existing = (
        EventRegistration.objects.select_for_update(of=("self",))
        .filter(event=locked)
        .filter(Q(normalized_email=email) | Q(user=user))
        .first()
    )
    if existing is not None:
        return existing, False
    now = timezone.now()
    values = {
        "event": locked,
        "user": user,
        "original_email": user.email,
        "normalized_email": email,
        "display_name": (
            getattr(user, "get_full_name", lambda: "")() or getattr(user, "username", "") or ""
        )[:200],
        "status": EventRegistration.Status.CONFIRMED,
        "verified_at": now,
        "acquisition_metadata": {
            "source": SERIES_SEAT_SOURCE,
            "series_enrollment": enrollment,
            "series_id": locked.event_series_id,
        },
    }
    try:
        with transaction.atomic():
            return EventRegistration.objects.create(**values), True
    except IntegrityError:
        # A concurrent registration won the (event, address) or (event, member)
        # row: that seat is the member's, and this fan-out adds nothing.
        return (
            EventRegistration.objects.filter(event=locked)
            .filter(Q(normalized_email=email) | Q(user=user))
            .first(),
            False,
        )


def release_seat(registration):
    """The default seat release: cancel one active seat; ``False`` if nothing changed."""
    if registration.status not in {
        EventRegistration.Status.PENDING_VERIFICATION,
        EventRegistration.Status.CONFIRMED,
    }:
        return False
    registration.status = EventRegistration.Status.CANCELLED
    registration.version += 1
    registration.cancelled_at = timezone.now()
    registration.save(update_fields=("status", "version", "cancelled_at", "updated_at"))
    return True


def _restore_cancelled_seat(event, user, *, explicit_occurrence=False):
    """Restore an eligible, locked session's seat after an explicit request."""
    cancelled = EventRegistration.objects.select_for_update(of=("self",)).filter(
        event=event,
        user=user,
    )
    if explicit_occurrence:
        cancelled = cancelled.filter(
            status__in=(
                EventRegistration.Status.CANCELLED,
                EventRegistration.Status.EXPIRED,
                EventRegistration.Status.PENDING_VERIFICATION,
            )
        )
    else:
        cancelled = cancelled.filter(
            status=EventRegistration.Status.CANCELLED,
            acquisition_metadata__source=SERIES_SEAT_SOURCE,
            acquisition_metadata__cancelled_by_series=event.event_series_id,
        )
    registration = cancelled.first()
    if registration is None:
        return None
    registration.acquisition_metadata.pop(_SERIES_CANCELLED, None)
    registration.status = EventRegistration.Status.CONFIRMED
    registration.version += 1
    registration.cancelled_at = None
    registration.verified_at = timezone.now()
    registration.verification_expires_at = None
    registration.save(
        update_fields=(
            "acquisition_metadata",
            "status",
            "version",
            "cancelled_at",
            "verified_at",
            "verification_expires_at",
            "updated_at",
        )
    )
    return registration


@transaction.atomic
def enroll_user_in_series(user, series, *, enrollment=SERIES_ENROLLMENT_REGISTRATION):
    """Return the enrollment summary for the member's eligible series sessions."""
    summary, _registrations = _enroll_user_in_series(user, series, enrollment=enrollment)
    return summary


def _enroll_user_in_series(
    user, series, *, enrollment, restore_series=False, explicit_event_id=None
):
    """Seat ``user`` at every session of ``series`` a fan-out may seat them at.

    A session they already hold a seat for, skipped, or may not enter is left
    alone.  Only seats created here are returned, so a site can mail them once.
    """
    if enrollment not in _ENROLLMENTS:
        raise ValueError("unknown series enrollment")
    _require_member(user)
    occurrences = _eligible_occurrences(series)
    opted_out = set(
        SeriesOccurrenceOptOut.objects.filter(user=user, event__in=occurrences).values_list(
            "event_id", flat=True
        )
    )
    seater = _enrollment_seater()
    counts = {"registered": 0, "already_registered": 0, "no_access": 0, "opted_out": 0}
    created = []
    for event in occurrences:
        if event.pk in opted_out:
            counts["opted_out"] += 1
            continue
        event = Event.objects.select_for_update(of=("self",)).filter(pk=event.pk).first()
        if event is None or event.event_series_id != series.pk or not may_auto_enroll(user, event):
            counts["no_access"] += 1
            continue
        explicit_occurrence = event.pk == explicit_event_id
        registration = (
            _restore_cancelled_seat(event, user, explicit_occurrence=explicit_occurrence)
            if restore_series or explicit_occurrence
            else None
        )
        changed = registration is not None
        if registration is None:
            registration, changed = seater(event, user, enrollment=enrollment)
        if registration is None:
            counts["no_access"] += 1
            continue
        counts["registered" if changed else "already_registered"] += 1
        if changed:
            created.append(registration)
    summary = SeriesEnrollmentSummary(**counts, total_occurrences=len(occurrences))

    def announce():
        for registration in created:
            event_registered.send(
                sender=EventRegistration,
                registration=registration,
                event=registration.event,
                user=user,
            )
            if enrollment == SERIES_ENROLLMENT_OCCURRENCE:
                series_occurrence_enrolled.send(
                    sender=Event,
                    series=series,
                    event=registration.event,
                    user=user,
                    registration=registration,
                )

    if created:
        transaction.on_commit(announce)
    return summary, created


@transaction.atomic
def register_for_series(series, user):
    """Register ``user`` for every session of ``series``, now and later.

    A first registration is the member's "every session": earlier per-session
    skips are forgotten and the eligible sessions are seated.  A repeated
    request (a second click, a replayed form) finds the standing registration
    and changes nothing that the member decided since: a session they skipped
    or cancelled stays that way, no second mail follows, and only a session
    they never held a seat for is added.
    """
    _require_member(user)
    series = EventSeries.objects.select_for_update(no_key=True).get(pk=series.pk)
    standing, created = SeriesRegistration.objects.get_or_create(series=series, user=user)
    if created:
        SeriesOccurrenceOptOut.objects.filter(series=series, user=user).delete()
    summary, registrations = _enroll_user_in_series(
        user, series, enrollment=SERIES_ENROLLMENT_REGISTRATION, restore_series=created
    )
    if created:
        transaction.on_commit(
            lambda: series_registered.send(
                sender=SeriesRegistration,
                standing=standing,
                series=series,
                user=user,
                summary=summary,
                registrations=registrations,
            )
        )
    return standing, created, summary


@transaction.atomic
def cancel_series_registration(series, user):
    """End ``user``'s standing registration for ``series``.

    The standing row goes, and with it the per-session skips it explained, so a
    later registration starts clean.  Sessions still to come lose the seats the
    standing registration created; a seat the member took directly, before or
    beside the series, is not this registration's to cancel and stays.
    """
    _require_member(user)
    series = EventSeries.objects.select_for_update(no_key=True).get(pk=series.pk)
    standing = SeriesRegistration.objects.filter(series=series, user=user).first()
    if standing is None:
        return SeriesCancellationSummary(registered=False, cancelled=0)
    email = _member_email(user)
    seats = list(
        EventRegistration.objects.select_for_update(of=("self",))
        .select_related("event")
        .filter(event__event_series=series)
        .filter(Q(user=user) | Q(normalized_email=email))
        .order_by("event__start_datetime", "event__pk")
    )
    releaser = _seat_releaser()
    cancelled = []
    for seat in seats:
        if (
            not is_series_seat(seat)
            or seat.acquisition_metadata.get("series_id", series.pk) != series.pk
            or not seat.event.is_upcoming
        ):
            continue
        if releaser(seat):
            if seat.pk is not None and seat.status == EventRegistration.Status.CANCELLED:
                seat.acquisition_metadata[_SERIES_CANCELLED] = series.pk
                seat.save(update_fields=("acquisition_metadata",))
            cancelled.append(seat)
    SeriesOccurrenceOptOut.objects.filter(series=series, user=user).delete()
    standing.delete()

    def announce():
        for seat in cancelled:
            event_unregistered.send(
                sender=EventRegistration, registration=seat, event=seat.event, user=user
            )
        series_registration_cancelled.send(
            sender=SeriesRegistration, series=series, user=user, cancelled=cancelled
        )

    transaction.on_commit(announce)
    return SeriesCancellationSummary(registered=True, cancelled=len(cancelled))


def clear_series_opt_outs(user, series):
    """Drop every occurrence opt-out ``user`` holds for ``series``."""
    _require_member(user)
    deleted, _ = SeriesOccurrenceOptOut.objects.filter(user=user, series=series).delete()
    return deleted


def record_series_opt_out(user, event):
    """Record that ``user`` is skipping this one occurrence of its series."""
    _require_member(user)
    series_id = event.event_series_id
    if series_id is None:
        return False
    if not SeriesRegistration.objects.filter(series_id=series_id, user=user).exists():
        return False
    SeriesOccurrenceOptOut.objects.get_or_create(
        event=event,
        user=user,
        defaults={"series_id": series_id},
    )
    return True


@transaction.atomic
def register_occurrence_with_series(user, event):
    """Register ``user`` for ``event`` and fan out across its series."""
    _require_member(user)
    series = event.event_series
    if series is None:
        return None
    series = EventSeries.objects.select_for_update(no_key=True).get(pk=series.pk)
    SeriesOccurrenceOptOut.objects.filter(event=event, user=user).delete()
    SeriesRegistration.objects.get_or_create(series=series, user=user)
    summary, _registrations = _enroll_user_in_series(
        user, series, enrollment=SERIES_ENROLLMENT_REGISTRATION, explicit_event_id=event.pk
    )
    return summary


def series_registration_summary(user, series):
    """Return the read-only fan-out summary for ``user`` across ``series``."""
    _require_member(user)
    occurrences = _eligible_occurrences(series)
    already_registered = set(
        EventRegistration.objects.filter(
            user=user,
            event__in=occurrences,
            status__in=(
                EventRegistration.Status.PENDING_VERIFICATION,
                EventRegistration.Status.CONFIRMED,
            ),
        ).values_list("event_id", flat=True)
    )
    opted_out = set(
        SeriesOccurrenceOptOut.objects.filter(user=user, event__in=occurrences).values_list(
            "event_id", flat=True
        )
    )
    counts = {"registered": 0, "already_registered": 0, "no_access": 0, "opted_out": 0}
    for event in occurrences:
        if event.pk in already_registered:
            counts["already_registered"] += 1
        elif event.pk in opted_out:
            counts["opted_out"] += 1
        elif not may_auto_enroll(user, event):
            counts["no_access"] += 1
        else:
            counts["already_registered"] += 1
    return SeriesEnrollmentSummary(**counts, total_occurrences=len(occurrences))


@transaction.atomic
def enroll_series_registrants_in_event(event):
    """Seat every standing registrant of the event's series at ``event``.

    Runs when a session joins a series (``services.publish_event``,
    ``services.attach_event_to_series``).  Each member who skipped this
    session, or may not enter it, is counted and left alone.
    """
    event = (
        Event.objects.select_for_update(of=("self",))
        .select_related("event_series")
        .get(pk=event.pk)
    )
    if event.event_series is None or not event.is_upcoming:
        return SeriesEnrollmentSummary(0, 0, 0, 0, 1)
    series = event.event_series
    counts = {"registered": 0, "already_registered": 0, "no_access": 0, "opted_out": 0}
    opt_outs = set(
        SeriesOccurrenceOptOut.objects.filter(event=event).values_list("user_id", flat=True)
    )
    seater = _enrollment_seater()
    enrolled = []
    for standing in series.series_registrations.select_related("user"):
        user = standing.user
        if standing.user_id in opt_outs:
            counts["opted_out"] += 1
            continue
        registration, changed = (
            (None, False)
            if not may_auto_enroll(user, event)
            else seater(event, user, enrollment=SERIES_ENROLLMENT_OCCURRENCE)
        )
        if registration is None:
            counts["no_access"] += 1
        elif changed:
            counts["registered"] += 1
            enrolled.append(registration)
        else:
            counts["already_registered"] += 1
    if enrolled:

        def announce():
            for registration in enrolled:
                event_registered.send(
                    sender=EventRegistration,
                    registration=registration,
                    event=event,
                    user=registration.user,
                )
                series_occurrence_enrolled.send(
                    sender=Event,
                    series=series,
                    event=event,
                    user=registration.user,
                    registration=registration,
                )

        transaction.on_commit(announce)
    return SeriesEnrollmentSummary(**counts, total_occurrences=1)


@transaction.atomic
def expire_pending_registrations(*, at=None):
    at = at or timezone.now()
    registrations = list(
        EventRegistration.objects.select_for_update(of=("self",)).filter(
            status=EventRegistration.Status.PENDING_VERIFICATION,
            verification_expires_at__lte=at,
        )
    )
    for registration in registrations:
        registration.status = EventRegistration.Status.EXPIRED
        registration.version += 1
        registration.save(update_fields=("status", "version", "updated_at"))
    return len(registrations)


@transaction.atomic
def record_attendance(registration, *, attended, at=None):
    registration = (
        EventRegistration.objects.select_for_update(of=("self",))
        .select_related("event", "user")
        .get(pk=registration.pk)
    )
    transition_at = at or timezone.now()
    if transition_at < registration.event.effective_end_datetime:
        raise ValidationError("Attendance can be recorded only after the event ends.")
    target = EventRegistration.Status.ATTENDED if attended else EventRegistration.Status.NO_SHOW
    if registration.status == target:
        return registration, False
    if registration.status != EventRegistration.Status.CONFIRMED:
        raise ValidationError("Only confirmed registrations can receive attendance state.")
    registration.status = target
    registration.attended_at = transition_at if attended else None
    registration.save(update_fields=("status", "attended_at", "updated_at"))
    return registration, True
