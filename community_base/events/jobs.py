import uuid
from datetime import timedelta

import requests
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.utils import timezone

from community_base.events.audiences import invite_linked_audiences
from community_base.events.integrations.hooks import process_recording
from community_base.events.integrations.zoom import (
    ZoomAmbiguousError,
    ZoomClient,
    ZoomConfigurationError,
    ZoomDisabled,
    ZoomRejected,
    ZoomTemporaryError,
    meeting_request_for_event,
)
from community_base.events.models import (
    Event,
    EventIntegrationAttempt,
    EventRegistration,
    EventReminder,
    EventSeries,
)
from community_base.events.registration import (
    enroll_series_registrants_in_event,
    expire_pending_registrations,
)
from community_base.events.reminders import (
    REASON_PATTERN,
    claim_due_reminders,
    complete_reminder,
    fail_reminder,
    plan_event_reminders,
)
from community_base.events.signals import series_occurrence_reconciled
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.registry import JobContext, JobPayload, register_handler, schedule
from community_base.jobs.runner import PermanentJobError, RetryableJobError
from community_base.mail import send
from community_base.mail.service import MailConflict, MailError


def _uuid(value, code):
    if not isinstance(value, str):
        raise PermanentJobError(code)
    try:
        return uuid.UUID(value)
    except ValueError as error:
        raise PermanentJobError(code) from error


def _positive_id(value, code):
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise PermanentJobError(code)
    return value


def _begin_zoom_attempt(context, event, action):
    operation = f"zoom.{action}"
    terminal_error = None
    with transaction.atomic():
        attempt, _created = EventIntegrationAttempt.objects.select_for_update(
            of=("self",)
        ).get_or_create(
            pk=context.job_id,
            defaults={"event": event, "operation": operation},
        )
        if attempt.event_id != event.pk or attempt.operation != operation:
            raise PermanentJobError("event_zoom_attempt_conflict")
        if attempt.status == EventIntegrationAttempt.Status.SUCCEEDED:
            return attempt, True
        if attempt.status in {
            EventIntegrationAttempt.Status.PROVIDER_REQUESTED,
            EventIntegrationAttempt.Status.AMBIGUOUS,
        }:
            attempt.status = EventIntegrationAttempt.Status.AMBIGUOUS
            attempt.save(update_fields=("status", "updated_at"))
            terminal_error = "zoom_outcome_ambiguous"
        elif attempt.status == EventIntegrationAttempt.Status.REJECTED:
            terminal_error = "zoom_request_rejected"
    if terminal_error:
        raise PermanentJobError(terminal_error)
    return attempt, False


def _mark_zoom_provider_requested(attempt):
    updated = EventIntegrationAttempt.objects.filter(
        pk=attempt.pk, status=EventIntegrationAttempt.Status.STARTING
    ).update(status=EventIntegrationAttempt.Status.PROVIDER_REQUESTED, updated_at=timezone.now())
    if updated != 1:
        raise PermanentJobError("zoom_outcome_ambiguous")


def _finish_zoom_attempt(attempt, *, status, result_reference=""):
    EventIntegrationAttempt.objects.filter(pk=attempt.pk).update(
        status=status,
        result_reference=str(result_reference)[:255],
        updated_at=timezone.now(),
    )


@register_handler("events.plan_reminders")
def plan_reminders_handler(context: JobContext, payload: JobPayload):
    del context
    if payload:
        raise PermanentJobError("invalid_event_reminder_plan_payload")
    horizon = timezone.now() + timedelta(hours=25)
    for event in Event.objects.filter(status="upcoming", start_datetime__lte=horizon):
        plan_event_reminders(event)
    with transaction.atomic():
        for reminder in claim_due_reminders(limit=500):
            dispatch_after_commit(
                "events.send_reminder",
                f"events.reminder:{reminder.reminder_id}",
                {"reminder_id": reminder.reminder_id},
            )


def _reminder_failure_reason(error: Exception) -> str:
    if (
        isinstance(error, PermanentJobError)
        and REASON_PATTERN.fullmatch(error.code)
        and error.code[0].isalpha()
    ):
        return error.code
    if isinstance(error, MailConflict):
        return "mail_conflict"
    if isinstance(error, MailError):
        return "mail_error"
    if isinstance(error, ImproperlyConfigured):
        return "mail_not_configured"
    if isinstance(error, ValidationError):
        return "invalid_reminder_delivery"
    return "event_reminder_send_failed"


@register_handler("events.send_reminder")
def send_reminder_handler(context: JobContext, payload: JobPayload):
    del context
    reminder_id = _uuid(payload.get("reminder_id"), "invalid_event_reminder_payload")
    claimed = False
    try:
        with transaction.atomic():
            reminder = (
                EventReminder.objects.select_for_update(of=("self",))
                .select_related("registration__event", "registration__user")
                .filter(pk=reminder_id)
                .first()
            )
            if reminder is None:
                raise PermanentJobError("event_reminder_not_found")
            if reminder.status in {EventReminder.Status.SENT, EventReminder.Status.SKIPPED}:
                return
            if reminder.status == EventReminder.Status.FAILED:
                reason = (
                    reminder.reason
                    if reminder.reason
                    and REASON_PATTERN.fullmatch(reminder.reason)
                    and reminder.reason[0].isalpha()
                    else "event_reminder_failed"
                )
                raise PermanentJobError(reason)
            if reminder.status != EventReminder.Status.CLAIMED:
                raise PermanentJobError("event_reminder_stale")
            claimed = True
            registration = reminder.registration
            if (
                registration.version != reminder.registration_version
                or registration.status != EventRegistration.Status.CONFIRMED
            ):
                raise PermanentJobError("event_reminder_stale")
            if registration.event.status != "upcoming":
                reminder.status = EventReminder.Status.SKIPPED
                reminder.reason = "event_inactive"
                reminder.completed_at = timezone.now()
                reminder.save(update_fields=("status", "reason", "completed_at", "updated_at"))
                return
            delivery = send(
                "events.reminder",
                registration.normalized_email,
                {
                    "registration_id": str(registration.pk),
                    "registration_version": registration.version,
                    "event_id": registration.event_id,
                    "event_title": registration.event.title,
                    "interval": reminder.interval,
                },
                f"events.reminder:{reminder.pk}",
                category="events",
                user=registration.user,
                related=reminder,
            )
            complete_reminder(reminder.pk, delivery)
    except (
        PermanentJobError,
        MailError,
        ImproperlyConfigured,
        ValidationError,
    ) as error:
        if not claimed:
            raise
        reason = _reminder_failure_reason(error)
        fail_reminder(reminder_id, reason=reason)
        if isinstance(error, PermanentJobError) and error.code == reason:
            raise
        raise PermanentJobError(reason) from error


def _reconcile_series_occurrence(event_id, series_id):
    # Signup takes the series lock before it looks for eligible events. A job
    # that arrives while signup is open waits for its standing row to commit.
    series = EventSeries.objects.select_for_update(no_key=True).filter(pk=series_id).first()
    if series is None:
        return False
    event = (
        Event.objects.select_for_update(of=("self",))
        .filter(pk=event_id, event_series=series)
        .first()
    )
    if event is None or not event.is_upcoming:
        return False
    enroll_series_registrants_in_event(event)
    series_occurrence_reconciled.send(sender=Event, event=event, series=series)
    return True


@register_handler("events.reconcile_series_occurrence")
@transaction.atomic
def reconcile_series_occurrence_handler(context: JobContext, payload: JobPayload):
    del context
    event_id = _positive_id(payload.get("event_id"), "invalid_series_occurrence_payload")
    series_id = _positive_id(payload.get("series_id"), "invalid_series_occurrence_payload")
    _reconcile_series_occurrence(event_id, series_id)


@register_handler("events.invite_audiences")
@transaction.atomic
def invite_audiences_handler(context: JobContext, payload: JobPayload):
    """Invite a session's derived audiences once (`events.audiences`).

    A site that misconfigured its audience or its mailer is a programming
    error and is not retried.  Anything else (a database that went away) is
    retried by the runner, and the run is safe to repeat: nobody is invited
    twice.
    """
    del context
    event_id = _positive_id(payload.get("event_id"), "invalid_event_audience_payload")
    series_id = _positive_id(payload.get("series_id"), "invalid_event_audience_payload")
    try:
        if _reconcile_series_occurrence(event_id, series_id):
            invite_linked_audiences(event_id, series_id=series_id)
    except ImproperlyConfigured as error:
        raise PermanentJobError("event_audience_invitation_misconfigured") from error


@register_handler("events.notify_cancellation")
def notify_cancellation_handler(context: JobContext, payload: JobPayload):
    del context
    event_id = _positive_id(payload.get("event_id"), "invalid_event_cancellation_payload")
    with transaction.atomic():
        event = Event.objects.filter(pk=event_id, status="cancelled").first()
        if event is None:
            raise PermanentJobError("event_not_cancelled")
        registrations = event.registrations.filter(
            status__in=(
                EventRegistration.Status.PENDING_VERIFICATION,
                EventRegistration.Status.CONFIRMED,
            )
        ).select_related("user")
        for registration in registrations:
            send(
                "events.event_cancelled",
                registration.normalized_email,
                {
                    "registration_id": str(registration.pk),
                    "registration_version": registration.version,
                    "event_id": event.pk,
                    "event_title": event.title,
                    "event_start": event.start_datetime.isoformat(),
                    "event_timezone": event.timezone,
                },
                f"events.cancellation:{registration.pk}:{event.ics_sequence}",
                category="events",
                user=registration.user,
                related=registration,
            )


@register_handler("events.expire_registration_verifications")
def expire_registration_verifications_handler(context: JobContext, payload: JobPayload):
    del context
    if payload:
        raise PermanentJobError("invalid_event_verification_expiry_payload")
    expire_pending_registrations()


@register_handler("events.sync_zoom")
def sync_zoom_handler(context: JobContext, payload: JobPayload):
    event_id = _positive_id(payload.get("event_id"), "invalid_event_zoom_payload")
    action = payload.get("action")
    if action not in {"create", "update", "delete"}:
        raise PermanentJobError("invalid_event_zoom_payload")
    event = Event.objects.filter(pk=event_id).first()
    if event is None:
        raise PermanentJobError("event_not_found")
    if action == "create" and event.zoom_meeting_id:
        return
    if action != "create" and not event.zoom_meeting_id:
        raise PermanentJobError("event_zoom_meeting_missing")
    attempt, finished = _begin_zoom_attempt(context, event, action)
    if finished:
        return
    try:
        client = ZoomClient()
        if action == "create":
            result = client.create_meeting(
                meeting_request_for_event(event),
                before_mutation=lambda: _mark_zoom_provider_requested(attempt),
            )
            with transaction.atomic():
                locked = Event.objects.select_for_update(of=("self",)).get(pk=event.pk)
                if not locked.zoom_meeting_id:
                    locked.zoom_meeting_id = result.meeting_id
                    locked.zoom_join_url = result.join_url
                    locked.save(update_fields=("zoom_meeting_id", "zoom_join_url", "updated_at"))
                _finish_zoom_attempt(
                    attempt,
                    status=EventIntegrationAttempt.Status.SUCCEEDED,
                    result_reference=result.meeting_id,
                )
        elif action == "update":
            client.update_meeting(
                event.zoom_meeting_id,
                meeting_request_for_event(event),
                before_mutation=lambda: _mark_zoom_provider_requested(attempt),
            )
            _finish_zoom_attempt(
                attempt,
                status=EventIntegrationAttempt.Status.SUCCEEDED,
                result_reference=event.zoom_meeting_id,
            )
        else:
            client.delete_meeting(
                event.zoom_meeting_id,
                before_mutation=lambda: _mark_zoom_provider_requested(attempt),
            )
            with transaction.atomic():
                Event.objects.filter(pk=event.pk, zoom_meeting_id=event.zoom_meeting_id).update(
                    zoom_meeting_id="", zoom_join_url="", updated_at=timezone.now()
                )
                _finish_zoom_attempt(
                    attempt,
                    status=EventIntegrationAttempt.Status.SUCCEEDED,
                    result_reference=event.zoom_meeting_id,
                )
    except ZoomTemporaryError as error:
        raise RetryableJobError(error.code) from error
    except ZoomAmbiguousError as error:
        _finish_zoom_attempt(attempt, status=EventIntegrationAttempt.Status.AMBIGUOUS)
        raise PermanentJobError(error.code) from error
    except (ZoomDisabled, ZoomConfigurationError, ZoomRejected) as error:
        _finish_zoom_attempt(attempt, status=EventIntegrationAttempt.Status.REJECTED)
        raise PermanentJobError(error.code) from error


@register_handler("events.process_recording")
def process_recording_handler(context: JobContext, payload: JobPayload):
    del context
    event_id = _positive_id(payload.get("event_id"), "invalid_event_recording_payload")
    reference = payload.get("recording_reference")
    if (
        not isinstance(reference, str)
        or not reference
        or len(reference) > 512
        or "://" in reference
    ):
        raise PermanentJobError("invalid_event_recording_payload")
    event = Event.objects.filter(pk=event_id).first()
    if event is None:
        raise PermanentJobError("event_not_found")
    if event.recording_url or event.recording_embed_url or event.recording_s3_url:
        return
    try:
        process_recording(event, reference)
    except (requests.Timeout, requests.ConnectionError) as error:
        raise RetryableJobError("event_recording_temporarily_unavailable") from error
    except ImproperlyConfigured as error:
        raise PermanentJobError("event_recording_not_configured") from error


schedule(
    "events.plan_reminders",
    "*/15 * * * *",
    {},
    name="events.plan_reminders.every_15_minutes",
)
schedule(
    "events.expire_registration_verifications",
    "*/15 * * * *",
    {},
    name="events.expire_registration_verifications.every_15_minutes",
)
