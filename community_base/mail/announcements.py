from __future__ import annotations

import hashlib
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Count, OuterRef, Subquery
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.safestring import mark_safe

from community_base.content_sync.rendering import render_markdown
from community_base.jobs.dispatch import DispatchConflict, dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.kernel.conf import get
from community_base.kernel.hooks import resolve
from community_base.mail.backends import get_backend
from community_base.mail.batch import BatchResult, build_batch, submit_batch
from community_base.mail.models import (
    EmailDelivery,
    ServiceAnnouncement,
    ServiceAnnouncementRecipient,
)
from community_base.mail.reconciliation import reconcile_deliveries
from community_base.mail.service import MailError, send

logger = logging.getLogger(__name__)


class AnnouncementError(ValueError):
    """Domain validation error for service announcements."""


@dataclass(frozen=True, slots=True)
class AudienceOption:
    key: str
    label: str
    count: int


@dataclass(frozen=True, slots=True)
class AnnouncementRecipient:
    email: str
    user: Any = None
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ResolvedAudience:
    scope_type: str
    scope_id: str
    scope_label: str
    audience_mode: str
    audience_label: str
    options: tuple[AudienceOption, ...]
    recipients: tuple[AnnouncementRecipient, ...]
    back_url: str = ""
    back_label: str = ""
    mail_purpose: str = "service_announcement"
    mail_category: str = "events"
    sender_id: str = ""


class AnnouncementAdapter(Protocol):
    def resolve_audience(
        self, scope_type: str, scope_id: str, audience_mode: str | None = None
    ) -> ResolvedAudience: ...


def get_announcement_adapter() -> AnnouncementAdapter:
    configured = get("SERVICE_ANNOUNCEMENT_ADAPTER")
    if configured is None:
        raise ImproperlyConfigured("SERVICE_ANNOUNCEMENT_ADAPTER is not configured.")
    target = resolve(configured) if isinstance(configured, str) else configured
    # A class carries its unbound resolve_audience, so only the class check
    # tells it from a configured instance.
    if isinstance(target, type) or (callable(target) and not hasattr(target, "resolve_audience")):
        target = target()
    return target


def resolve_announcement_audience(
    scope_type: str,
    scope_id: str,
    audience_mode: str | None = None,
    *,
    adapter: AnnouncementAdapter | None = None,
) -> ResolvedAudience:
    active_adapter = adapter or get_announcement_adapter()
    return active_adapter.resolve_audience(scope_type, str(scope_id), audience_mode)


def render_announcement_body(body: str) -> str:
    return render_markdown(body or "")


def validate_announcement_fields(*, subject: str, body: str) -> tuple[str, str]:
    clean_subject = (subject or "").strip()
    clean_body = (body or "").strip()
    if not clean_subject:
        raise AnnouncementError("Subject is required.")
    if len(clean_subject) > 200:
        raise AnnouncementError("Subject must be 200 characters or fewer.")
    if not clean_body:
        raise AnnouncementError("Message body is required.")
    return clean_subject, clean_body


def _dedupe_recipients(
    recipients: tuple[AnnouncementRecipient, ...],
) -> list[AnnouncementRecipient]:
    seen: set[str] = set()
    unique: list[AnnouncementRecipient] = []
    for recipient in recipients:
        normalized = (recipient.email or "").strip().lower()
        if not normalized or "@" not in normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(
            AnnouncementRecipient(
                email=normalized,
                user=recipient.user,
                context=dict(recipient.context or {}),
            )
        )
    return unique


def preview_announcement(
    *,
    scope_type: str,
    scope_id: str,
    audience_mode: str | None,
    subject: str,
    body: str,
    adapter: AnnouncementAdapter | None = None,
) -> dict[str, Any]:
    clean_subject, clean_body = validate_announcement_fields(subject=subject, body=body)
    resolved = resolve_announcement_audience(scope_type, scope_id, audience_mode, adapter=adapter)
    unique_recipients = _dedupe_recipients(resolved.recipients)
    body_html = render_announcement_body(clean_body)
    return {
        "scope_type": resolved.scope_type,
        "scope_id": resolved.scope_id,
        "scope_label": resolved.scope_label,
        "audience_mode": resolved.audience_mode,
        "audience_label": resolved.audience_label,
        "options": resolved.options,
        "recipient_count": len(unique_recipients),
        "subject": clean_subject,
        "body": clean_body,
        "body_html": mark_safe(body_html),
        "can_send": len(unique_recipients) > 0,
        "back_url": resolved.back_url,
        "back_label": resolved.back_label,
    }


def save_announcement_draft(
    *,
    scope_type: str,
    scope_id: str,
    scope_label: str,
    audience_mode: str,
    subject: str,
    body: str,
    author=None,
    announcement: ServiceAnnouncement | None = None,
) -> ServiceAnnouncement:
    clean_subject, clean_body = validate_announcement_fields(subject=subject, body=body)
    body_html = render_announcement_body(clean_body)
    if announcement is None:
        return ServiceAnnouncement.objects.create(
            scope_type=scope_type,
            scope_id=str(scope_id),
            scope_label=scope_label[:300],
            audience_mode=audience_mode[:32],
            subject=clean_subject,
            body=clean_body,
            body_html=body_html,
            status=ServiceAnnouncement.Status.DRAFT,
            author=author if getattr(author, "is_authenticated", False) else None,
            idempotency_key=f"sa-{uuid.uuid4()}",
        )
    if announcement.status != ServiceAnnouncement.Status.DRAFT:
        raise AnnouncementError("Only draft announcements can be edited.")
    announcement.scope_label = scope_label[:300]
    announcement.audience_mode = audience_mode[:32]
    announcement.subject = clean_subject
    announcement.body = clean_body
    announcement.body_html = body_html
    announcement.save(
        update_fields=(
            "scope_label",
            "audience_mode",
            "subject",
            "body",
            "body_html",
            "updated_at",
        )
    )
    return announcement


# Delivery states in which Relay reports that the provider accepted a
# recipient's message. A recipient is counted as sent on these and on nothing
# earlier.
SENT_STATES = frozenset(
    {
        EmailDelivery.State.PROVIDER_ACCEPTED,
        EmailDelivery.State.DELIVERED,
    }
)
# Relay holds the message and has not reported a send: queued for its worker,
# leased for one, retrying, or unknown after an uncertain answer. None of them
# is a send, so each counts against the announcement as still pending.
QUEUED_STATES = frozenset(
    {
        EmailDelivery.State.QUEUED,
        EmailDelivery.State.LEASED,
        EmailDelivery.State.RETRYABLE,
        EmailDelivery.State.AMBIGUOUS,
    }
)
FAILED_STATES = frozenset(
    {
        EmailDelivery.State.DEAD,
        EmailDelivery.State.HARD_BOUNCED,
        EmailDelivery.State.COMPLAINED,
    }
)
# What Studio shows for one recipient, taken from the state Relay last reported.
RECIPIENT_STATUS = {
    EmailDelivery.State.QUEUED: ("queued", "Queued at Relay"),
    EmailDelivery.State.LEASED: ("queued", "Queued at Relay"),
    EmailDelivery.State.RETRYABLE: ("queued", "Retrying at Relay"),
    EmailDelivery.State.AMBIGUOUS: ("queued", "Unconfirmed at Relay"),
    EmailDelivery.State.PROVIDER_ACCEPTED: ("sent", "Sent"),
    EmailDelivery.State.DELIVERED: ("delivered", "Delivered"),
    EmailDelivery.State.SUPPRESSED: ("suppressed", "Suppressed"),
    EmailDelivery.State.DEAD: ("failed", "Failed"),
    EmailDelivery.State.HARD_BOUNCED: ("failed", "Bounced"),
    EmailDelivery.State.COMPLAINED: ("failed", "Complained"),
}

# Relay's answer to a batch, and its `delivery.accepted` callback, both mean
# only that it holds the message. The package reads the announcement back from
# Relay's message list to learn what it did, at these delays after the
# submission, until every recipient is settled.
RELAY_CHECK_DELAYS = (
    timedelta(minutes=1),
    timedelta(minutes=4),
    timedelta(minutes=15),
    timedelta(minutes=60),
    timedelta(hours=6),
)
RELAY_CHECK_HANDLER = "cb_mail.check_service_announcement"
# A Relay outage should outlast a few quick retries, or the reads stop.
RELAY_CHECK_ATTEMPTS = 8
# Relay stamps messages with its own clock. Reading from a little before the
# announcement was queued covers a Relay clock that runs behind the site's.
RELAY_CLOCK_SKEW = timedelta(minutes=5)
# One read is bounded, because a job handler runs inside Relay's webhook call.
# A read that reaches either bound continues from its cursor in the next run.
RELAY_CHECK_PAGES = 5
RELAY_CHECK_SECONDS = 20.0


@dataclass(frozen=True, slots=True)
class AnnouncementDelivery:
    """What Relay has reported about one announcement's recipients.

    Every number is counted from the delivery projection that Relay's answer,
    its callbacks and reconciliation write. A recipient is `sent` once Relay
    reports the provider accepted their message and `delivered` only once
    Relay says so. `queued_count` recipients are held by Relay and not yet
    reported sent; `pending_count` recipients were never accepted by Relay.
    """

    recipient_count: int = 0
    sent_count: int = 0
    delivered_count: int = 0
    suppressed_count: int = 0
    failed_count: int = 0
    queued_count: int = 0
    pending_count: int = 0
    status: str = ServiceAnnouncement.Status.DRAFT
    status_label: str = ServiceAnnouncement.Status.DRAFT.label

    @property
    def settled(self) -> bool:
        """Whether Relay has reported an outcome for every recipient."""
        return self.queued_count == 0 and self.pending_count == 0


def summarize_announcements(
    announcements: list[ServiceAnnouncement] | tuple[ServiceAnnouncement, ...],
) -> dict[uuid.UUID, AnnouncementDelivery]:
    """The current Relay-reported rollup of each announcement, in one query."""
    by_id = {announcement.pk: announcement for announcement in announcements}
    states: Counter[tuple[uuid.UUID, str], int] = Counter()
    for announcement_id, state, total in (
        ServiceAnnouncementRecipient.objects.filter(announcement_id__in=by_id)
        .order_by()
        .values_list("announcement_id", "delivery__state")
        .annotate(total=Count("id"))
    ):
        states[(announcement_id, state or EmailDelivery.State.PENDING)] += total
    return {
        announcement_id: _rollup(
            announcement,
            states,
            abandoned=announcement.submission_job is not None
            and announcement.submission_job.status == JobIntent.Status.DEAD,
        )
        for announcement_id, announcement in by_id.items()
    }


def _rollup(
    announcement: ServiceAnnouncement,
    states: Counter,
    *,
    abandoned: bool,
) -> AnnouncementDelivery:
    def counted(values) -> int:
        return sum(states.get((announcement.pk, state), 0) for state in values)

    sent = counted(SENT_STATES)
    queued = counted(QUEUED_STATES)
    pending = counted((EmailDelivery.State.PENDING,))
    failed = counted(FAILED_STATES)
    suppressed = counted((EmailDelivery.State.SUPPRESSED,))
    if announcement.queued_at is None:
        status = ServiceAnnouncement.Status.DRAFT
    elif pending or queued:
        # Relay has not reported an outcome for every recipient yet. A batch
        # that never reached Relay, and whose submission job will not run
        # again, failed.
        reached_relay = bool(sent or queued)
        status = (
            ServiceAnnouncement.Status.FAILED
            if abandoned and pending and not reached_relay
            else ServiceAnnouncement.Status.QUEUED
        )
    elif sent:
        status = ServiceAnnouncement.Status.PARTIAL if failed else ServiceAnnouncement.Status.SENT
    else:
        status = (
            ServiceAnnouncement.Status.FAILED if failed else ServiceAnnouncement.Status.SUPPRESSED
        )
    return AnnouncementDelivery(
        recipient_count=sent + queued + pending + failed + suppressed,
        sent_count=sent,
        delivered_count=counted((EmailDelivery.State.DELIVERED,)),
        suppressed_count=suppressed,
        failed_count=failed,
        queued_count=queued,
        pending_count=pending,
        status=status,
        status_label=announcement_status_label(status),
    )


def announcement_status_label(status: str) -> str:
    try:
        return ServiceAnnouncement.Status(status).label
    except ValueError:
        return "Unknown"


def recipient_delivery_status(
    recipient: ServiceAnnouncementRecipient,
) -> tuple[str, str, str]:
    """The status, its label and the reason Relay last reported for a recipient."""
    delivery = recipient.delivery
    if delivery is None or delivery.state == EmailDelivery.State.PENDING:
        return ServiceAnnouncementRecipient.Status.PENDING, "Pending", recipient.reason_code
    status, label = RECIPIENT_STATUS.get(delivery.state, ("unknown", "Unknown"))
    return status, label, delivery.reason_code


def announcement_batch_key(announcement: ServiceAnnouncement) -> str:
    """Relay's key for one announcement's batch.

    It is derived from the primary key and never changes, so every submission
    of the announcement, by retry or by hand, names the same batch at Relay.
    """
    return f"sa:{announcement.pk}"


def _member_key(email: str) -> str:
    # The key reaches Relay and comes back in its callbacks. A digest keeps the
    # address out of it.
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:24]


def _recipient_idempotency_key(announcement: ServiceAnnouncement, email: str) -> str:
    return f"{announcement_batch_key(announcement)}:{_member_key(email)}"


@transaction.atomic
def queue_service_announcement(
    announcement_id: uuid.UUID | str,
    *,
    adapter: AnnouncementAdapter | None = None,
    dry_run: bool = False,
) -> tuple[ServiceAnnouncement, bool]:
    """Freeze the audience and record one durable delivery per recipient.

    Nothing is sent here and no recipient gets a delivery job. The frozen
    audience is what the submission job later hands to Relay as one batch.
    """
    # The lock names the announcement row alone. The submission job is read in
    # the same query and is a nullable relation, and PostgreSQL rejects a row
    # lock that reaches the nullable side of an outer join.
    announcement = (
        ServiceAnnouncement.objects.select_for_update(of=("self",))
        .select_related("submission_job")
        .filter(pk=announcement_id)
        .first()
    )
    if announcement is None:
        raise AnnouncementError("Announcement not found.")
    if (
        announcement.queued_at is not None
        or announcement.status != ServiceAnnouncement.Status.DRAFT
    ):
        return announcement, False

    resolved = resolve_announcement_audience(
        announcement.scope_type,
        announcement.scope_id,
        announcement.audience_mode,
        adapter=adapter,
    )
    unique_recipients = _dedupe_recipients(resolved.recipients)
    if not unique_recipients:
        raise AnnouncementError("No eligible recipients in the selected audience.")
    if not hasattr(get_backend(), "deliver_batch"):
        raise AnnouncementError("Service announcements need a mail backend that submits batches.")

    if dry_run:
        return announcement, False

    body_html = announcement.body_html or render_announcement_body(announcement.body)
    announcement.scope_label = resolved.scope_label[:300]
    shared_context = {
        "announcement_id": str(announcement.pk),
        "scope_type": announcement.scope_type,
        "scope_id": announcement.scope_id,
        "scope_label": announcement.scope_label,
        "subject": announcement.subject,
        "body": announcement.body,
        "body_html": body_html,
    }
    recipient_rows = []
    for item in unique_recipients:
        try:
            delivery = send(
                resolved.mail_purpose,
                item.email,
                {**item.context, **shared_context},
                _recipient_idempotency_key(announcement, item.email),
                category=resolved.mail_category,
                user=item.user,
                related=announcement,
                sender=resolved.sender_id or None,
                enqueue=False,
            )
        except MailError as error:
            # A recipient the site's preference resolver refuses to classify, a
            # context that is not JSON, an invalid address: nothing is queued.
            logger.warning(
                "Service announcement audience could not be prepared announcement=%s error=%s",
                announcement.pk,
                type(error).__name__,
            )
            raise AnnouncementError("Recipients could not be prepared for sending.") from error
        suppressed = delivery.state == EmailDelivery.State.SUPPRESSED
        recipient_rows.append(
            ServiceAnnouncementRecipient(
                announcement=announcement,
                recipient_email=item.email,
                user=item.user,
                status=ServiceAnnouncementRecipient.Status.SUPPRESSED
                if suppressed
                else ServiceAnnouncementRecipient.Status.PENDING,
                reason_code=delivery.reason_code if suppressed else "",
                delivery=delivery,
            )
        )
    ServiceAnnouncementRecipient.objects.bulk_create(recipient_rows)

    intent, _ = dispatch_after_commit(
        "cb_mail.send_service_announcement",
        f"cb_mail.announcement:{announcement.pk}",
        {"announcement_id": str(announcement.pk)},
    )
    announcement.recipient_count = len(recipient_rows)
    announcement.queued_at = timezone.now()
    announcement.status = ServiceAnnouncement.Status.QUEUED
    announcement.submission_job = intent
    _store_rollup(
        announcement,
        extra=("scope_label", "recipient_count", "queued_at", "submission_job"),
    )
    return announcement, True


def deliver_service_announcement(
    announcement_id: uuid.UUID | str,
    *,
    adapter: AnnouncementAdapter | None = None,
) -> ServiceAnnouncement:
    """Submit the frozen audience to Relay as one batch and record Relay's answer.

    The audience was resolved and frozen when the announcement was queued, so
    the adapter is not consulted again: what was queued is exactly what is
    submitted. Relay's answer says which members it holds and which it skipped.
    A held member is queued, not sent: only what Relay reports afterwards, read
    back by `check_service_announcement`, moves a recipient on from here.
    """
    del adapter
    announcement = (
        ServiceAnnouncement.objects.select_related("submission_job")
        .filter(pk=announcement_id)
        .first()
    )
    if announcement is None:
        raise AnnouncementError("Announcement not found.")

    members = list(
        announcement.recipients.select_related("delivery")
        .filter(delivery__isnull=False, delivery__state=EmailDelivery.State.PENDING)
        .order_by("created_at", "id")
    )
    if members:
        batch_key = announcement_batch_key(announcement)
        result = submit_batch(
            build_batch(
                [member.delivery for member in members],
                idempotency_key=batch_key,
                name=f"Service announcement: {announcement.subject}",
            )
        )
        _record_relay_answer(batch_key, members, result)
        announcement.relay_submitted_at = timezone.now()
    _store_rollup(announcement, extra=("relay_submitted_at",) if members else ())
    if members and _relay_backend_in_use():
        # Relay holds the batch now, and nothing it sends by itself says when
        # the provider takes it. The package reads the announcement back.
        _schedule_relay_check(
            announcement,
            check=1,
            part=0,
            since=announcement.queued_at - RELAY_CLOCK_SKEW,
            delay=RELAY_CHECK_DELAYS[0],
        )
    return announcement


def check_service_announcement(
    announcement_id: uuid.UUID | str,
    *,
    check: int,
    since: datetime | str,
    part: int = 0,
    client=None,
) -> AnnouncementDelivery:
    """Read what Relay reports for one announcement and store the rollup.

    One read covers the whole announcement: pages of Relay's message list
    since `since`, never a request per recipient. A read that uses its budget
    before Relay's list ends continues from the cursor it reached, in the next
    run of the same check. Once a read has reached the end, an announcement
    Relay has not settled gets its next read at the next delay.
    """
    announcement = (
        ServiceAnnouncement.objects.select_related("submission_job")
        .filter(pk=announcement_id)
        .first()
    )
    if announcement is None:
        raise AnnouncementError("Announcement not found.")
    if isinstance(since, str):
        since = parse_datetime(since)
    if not isinstance(since, datetime):
        raise AnnouncementError("The Relay cursor is missing.")
    result = reconcile_deliveries(
        since,
        client=client or _relay_client(),
        max_pages=RELAY_CHECK_PAGES,
        max_seconds=RELAY_CHECK_SECONDS,
    )
    if not result.exhausted:
        _schedule_relay_check(
            announcement, check=check, part=part + 1, since=result.through, delay=timedelta(0)
        )
        return summarize_announcements([announcement])[announcement.pk]
    summary = _store_rollup(announcement)
    if not summary.settled and check < len(RELAY_CHECK_DELAYS):
        _schedule_relay_check(
            announcement,
            check=check + 1,
            part=0,
            since=announcement.queued_at - RELAY_CLOCK_SKEW,
            delay=RELAY_CHECK_DELAYS[check],
        )
    return summary


def _relay_backend_in_use() -> bool:
    """Whether the selected mail backend is Relay, the one that can be read back."""
    from community_base.mail.backends import relay as relay_backend

    return get_backend() is relay_backend


def _relay_client():
    # The factory the batch submission uses, so a site's diagnostic wrapper and
    # a test's stand-in apply to the readback as well.
    from community_base.mail.backends import relay

    return relay.configured_client()


def _schedule_relay_check(
    announcement: ServiceAnnouncement,
    *,
    check: int,
    part: int,
    since: datetime,
    delay: timedelta,
) -> None:
    """Queue one bounded read of what Relay holds for an announcement."""
    try:
        with transaction.atomic():
            dispatch_after_commit(
                RELAY_CHECK_HANDLER,
                key=f"cb_mail.announcement-check:{announcement.pk}:{check}:{part}",
                payload={
                    "announcement_id": str(announcement.pk),
                    "check": check,
                    "part": part,
                    "since": since.isoformat(),
                },
                max_attempts=RELAY_CHECK_ATTEMPTS,
                available_at=timezone.now() + delay,
            )
    except DispatchConflict:
        # A retry of the run that queued this step queued it again, from a
        # cursor a little older. That read covers this one.
        logger.info(
            "Service announcement Relay check already queued announcement=%s check=%s part=%s",
            announcement.pk,
            check,
            part,
        )


def _record_relay_answer(
    batch_key: str,
    members: list[ServiceAnnouncementRecipient],
    result: BatchResult,
) -> None:
    """Write the members Relay skipped onto the frozen recipient rows.

    A member Relay holds is not sent: it stays pending here until Relay reports
    the send.
    """
    skipped = {item.member_key: item for item in result.skipped}
    now = timezone.now()
    with transaction.atomic():
        for member in members:
            member_key = member.delivery.idempotency_key.removeprefix(f"{batch_key}:")
            item = skipped.get(member_key)
            if item is None:
                continue
            ServiceAnnouncementRecipient.objects.filter(
                pk=member.pk, status=ServiceAnnouncementRecipient.Status.PENDING
            ).update(
                status=ServiceAnnouncementRecipient.Status.SUPPRESSED,
                reason_code=item.reason,
                updated_at=now,
            )


def _store_rollup(
    announcement: ServiceAnnouncement, *, extra: tuple[str, ...] = ()
) -> AnnouncementDelivery:
    """Write the rollup as it stands now onto the announcement.

    The stored `status` and counts are those of the last write through here.
    A view reads the current state from `summarize_announcements`, because
    Relay's callbacks and reconciliation move deliveries without passing here.
    """
    summary = summarize_announcements([announcement])[announcement.pk]
    announcement.sent_count = summary.sent_count
    announcement.suppressed_count = summary.suppressed_count
    announcement.failed_count = summary.failed_count
    announcement.status = summary.status
    if announcement.queued_at is not None and summary.settled and announcement.completed_at is None:
        announcement.completed_at = timezone.now()
    announcement.save(
        update_fields=(
            "sent_count",
            "suppressed_count",
            "failed_count",
            "status",
            "completed_at",
            "updated_at",
            *extra,
        )
    )
    _sync_recipient_statuses(announcement)
    return summary


def _sync_recipient_statuses(announcement: ServiceAnnouncement) -> None:
    """Bring each recipient's coarse status in line with its delivery."""
    rows = ServiceAnnouncementRecipient.objects.filter(
        announcement=announcement, delivery__isnull=False
    )
    reported = Subquery(
        EmailDelivery.objects.filter(pk=OuterRef("delivery_id")).values("reason_code")[:1]
    )
    now = timezone.now()
    for status, states in (
        (ServiceAnnouncementRecipient.Status.SENT, SENT_STATES),
        (ServiceAnnouncementRecipient.Status.FAILED, FAILED_STATES),
        (ServiceAnnouncementRecipient.Status.SUPPRESSED, (EmailDelivery.State.SUPPRESSED,)),
        (
            ServiceAnnouncementRecipient.Status.PENDING,
            (EmailDelivery.State.PENDING, *QUEUED_STATES),
        ),
    ):
        moved = rows.filter(delivery__state__in=states).exclude(status=status)
        if status == ServiceAnnouncementRecipient.Status.PENDING:
            moved.update(status=status, reason_code="", updated_at=now)
        else:
            moved.update(status=status, reason_code=reported, updated_at=now)
