from __future__ import annotations

import uuid

from django.core.exceptions import ImproperlyConfigured

from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import PermanentJobError, RetryableJobError
from community_base.kernel.conf import get
from community_base.kernel.hooks import resolve
from community_base.mail.backends import get_backend
from community_base.mail.models import EmailDelivery, SequenceStep
from community_base.mail.relay import RelayMailError
from community_base.mail.unsubscribe import (
    UNSUBSCRIBE_REPLAY_HANDLER,
    replay_pending_unsubscribe,
)


@register_handler("cb_mail.deliver")
def deliver(context: JobContext, payload: JobPayload) -> None:
    del context
    raw_id = payload.get("delivery_id")
    if not isinstance(raw_id, str):
        raise PermanentJobError("invalid_mail_delivery_payload")
    try:
        delivery_id = uuid.UUID(raw_id)
    except ValueError as error:
        raise PermanentJobError("invalid_mail_delivery_payload") from error
    try:
        delivery = EmailDelivery.objects.get(pk=delivery_id)
    except EmailDelivery.DoesNotExist as error:
        raise PermanentJobError("mail_delivery_not_found") from error
    if delivery.related_object_type == SequenceStep._meta.label_lower:
        from community_base.mail.sequences import delivery_allowed

        if delivery.state not in {EmailDelivery.State.PENDING, EmailDelivery.State.RETRYABLE}:
            return
        if not delivery_allowed(delivery):
            EmailDelivery.objects.filter(pk=delivery.pk).update(
                state=EmailDelivery.State.SUPPRESSED, reason_code="sequence_ineligible"
            )
            return
    context_data = dict(delivery.context_data)
    context_resolver = get("MAIL_CONTEXT_RESOLVER")
    if context_resolver is not None:
        resolver = (
            resolve(context_resolver) if isinstance(context_resolver, str) else context_resolver
        )
        context_data = resolver(delivery=delivery, context=context_data)
        if not isinstance(context_data, dict):
            raise PermanentJobError("invalid_mail_context")
    backend = get_backend()
    backend.deliver(delivery, context_data)
    EmailDelivery.objects.filter(pk=delivery.id, state=EmailDelivery.State.PENDING).update(
        state=EmailDelivery.State.PROVIDER_ACCEPTED
    )


@register_handler(UNSUBSCRIBE_REPLAY_HANDLER)
def replay_unsubscribe(context: JobContext, payload: JobPayload) -> None:
    del context
    raw_id = payload.get("pending_unsubscribe_id")
    if not isinstance(raw_id, str):
        raise PermanentJobError("invalid_unsubscribe_replay_payload")
    try:
        pending_id = uuid.UUID(raw_id)
    except ValueError as error:
        raise PermanentJobError("invalid_unsubscribe_replay_payload") from error
    outcome = replay_pending_unsubscribe(pending_id)
    if outcome in {"applied", "absent", "settled", "rejected"}:
        return
    if outcome == "not_configured":
        raise PermanentJobError("relay_bridge_not_configured")
    from community_base.jobs.runner import RetryableJobError

    raise RetryableJobError("relay_unavailable")


@register_handler("cb_mail.send_service_announcement")
def send_service_announcement(context: JobContext, payload: JobPayload) -> None:
    del context
    raw_id = payload.get("announcement_id")
    if not isinstance(raw_id, str):
        raise PermanentJobError("invalid_service_announcement_payload")
    try:
        announcement_id = uuid.UUID(raw_id)
    except ValueError as error:
        raise PermanentJobError("invalid_service_announcement_payload") from error
    from community_base.mail.announcements import (
        AnnouncementError,
        deliver_service_announcement,
    )

    try:
        deliver_service_announcement(announcement_id)
    except AnnouncementError as error:
        raise PermanentJobError("service_announcement_not_found") from error


@register_handler("cb_mail.check_service_announcement")
def check_service_announcement(context: JobContext, payload: JobPayload) -> None:
    """Read one announcement back from Relay, as `announcements` scheduled it."""
    del context
    announcement_id, check, part, since = _check_payload(payload)
    from community_base.mail.announcements import (
        AnnouncementError,
    )
    from community_base.mail.announcements import (
        check_service_announcement as read_relay_reports,
    )

    try:
        read_relay_reports(announcement_id, check=check, part=part, since=since)
    except AnnouncementError as error:
        raise PermanentJobError("service_announcement_not_found") from error
    except ImproperlyConfigured as error:
        raise PermanentJobError("relay_not_configured") from error
    except RelayMailError as error:
        # Asking again is safe: the read changes nothing that is not already
        # Relay's own report. A report the package cannot read, or cannot
        # match to a local delivery, is tried again like an unavailable Relay.
        if error.retryable or error.code.startswith("malformed"):
            raise RetryableJobError("relay_mail_unavailable") from error
        raise PermanentJobError("relay_mail_rejected") from error


def _check_payload(payload: JobPayload):
    raw_id = payload.get("announcement_id")
    check, part, since = payload.get("check"), payload.get("part"), payload.get("since")
    try:
        announcement_id = uuid.UUID(raw_id)
    except (TypeError, ValueError, AttributeError) as error:
        raise PermanentJobError("invalid_service_announcement_payload") from error
    if (
        not isinstance(check, int)
        or isinstance(check, bool)
        or check < 1
        or not isinstance(part, int)
        or isinstance(part, bool)
        or part < 0
        or not isinstance(since, str)
    ):
        raise PermanentJobError("invalid_service_announcement_payload")
    return announcement_id, check, part, since


@register_handler("cb_mail.evaluate_sequence_stalls")
def evaluate_sequence_stalls(context: JobContext, payload: JobPayload) -> None:
    del context
    key = payload.get("sequence_key")
    if not isinstance(key, str) or not key or len(key) > 100:
        raise PermanentJobError("invalid_sequence_stall_payload")

    from community_base.mail.sequence_activity import evaluate_stalls

    evaluate_stalls(key)
