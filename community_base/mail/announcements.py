from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.safestring import mark_safe

from community_base.content_sync.rendering import render_markdown
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.kernel.conf import get
from community_base.kernel.hooks import resolve
from community_base.mail.models import (
    EmailDelivery,
    ServiceAnnouncement,
    ServiceAnnouncementRecipient,
)
from community_base.mail.service import MailConflict, MailError, send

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


@transaction.atomic
def queue_service_announcement(
    announcement_id: uuid.UUID | str,
    *,
    adapter: AnnouncementAdapter | None = None,
    dry_run: bool = False,
) -> tuple[ServiceAnnouncement, bool]:
    announcement = (
        ServiceAnnouncement.objects.select_for_update().filter(pk=announcement_id).first()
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

    if dry_run:
        return announcement, False

    recipient_rows = [
        ServiceAnnouncementRecipient(
            announcement=announcement,
            recipient_email=item.email,
            user=item.user,
            status=ServiceAnnouncementRecipient.Status.PENDING,
        )
        for item in unique_recipients
    ]
    ServiceAnnouncementRecipient.objects.bulk_create(recipient_rows, ignore_conflicts=True)

    now = timezone.now()
    announcement.scope_label = resolved.scope_label[:300]
    announcement.recipient_count = announcement.recipients.count()
    announcement.queued_at = now
    announcement.status = ServiceAnnouncement.Status.QUEUED
    announcement.save(
        update_fields=(
            "scope_label",
            "recipient_count",
            "queued_at",
            "status",
            "updated_at",
        )
    )
    dispatch_after_commit(
        "cb_mail.send_service_announcement",
        f"cb_mail.announcement:{announcement.pk}",
        {"announcement_id": str(announcement.pk)},
    )
    return announcement, True


def _recipient_idempotency_key(announcement: ServiceAnnouncement, email: str) -> str:
    digest = hashlib.sha256(email.encode("utf-8")).hexdigest()[:24]
    return f"sa:{announcement.pk}:{digest}"


def deliver_service_announcement(
    announcement_id: uuid.UUID | str,
    *,
    adapter: AnnouncementAdapter | None = None,
) -> ServiceAnnouncement:
    announcement = ServiceAnnouncement.objects.filter(pk=announcement_id).first()
    if announcement is None:
        raise AnnouncementError("Announcement not found.")

    resolved = resolve_announcement_audience(
        announcement.scope_type,
        announcement.scope_id,
        announcement.audience_mode,
        adapter=adapter,
    )
    context_by_email = {
        item.email: dict(item.context or {}) for item in _dedupe_recipients(resolved.recipients)
    }
    body_html = announcement.body_html or render_announcement_body(announcement.body)

    pending = list(
        announcement.recipients.filter(
            status=ServiceAnnouncementRecipient.Status.PENDING
        ).select_related("user")
    )
    for recipient in pending:
        per_recipient_context = dict(context_by_email.get(recipient.recipient_email, {}))
        per_recipient_context.update(
            {
                "announcement_id": str(announcement.pk),
                "scope_type": announcement.scope_type,
                "scope_id": announcement.scope_id,
                "scope_label": announcement.scope_label,
                "subject": announcement.subject,
                "body": announcement.body,
                "body_html": body_html,
            }
        )
        try:
            with transaction.atomic():
                delivery = send(
                    resolved.mail_purpose,
                    recipient.recipient_email,
                    per_recipient_context,
                    _recipient_idempotency_key(announcement, recipient.recipient_email),
                    category=resolved.mail_category,
                    user=recipient.user,
                    related=announcement,
                    sender=resolved.sender_id or None,
                )
                if delivery.state == EmailDelivery.State.SUPPRESSED:
                    recipient.status = ServiceAnnouncementRecipient.Status.SUPPRESSED
                    recipient.reason_code = delivery.reason_code or "suppressed"
                else:
                    recipient.status = ServiceAnnouncementRecipient.Status.SENT
                    recipient.reason_code = ""
                recipient.delivery = delivery
                recipient.save(update_fields=("status", "reason_code", "delivery", "updated_at"))
        except (MailConflict, MailError, ImproperlyConfigured, ValidationError) as error:
            logger.warning(
                "Service announcement delivery failed announcement=%s recipient=%s error=%s",
                announcement.pk,
                recipient.pk,
                type(error).__name__,
                exc_info=True,
            )
            recipient.status = ServiceAnnouncementRecipient.Status.FAILED
            recipient.reason_code = "delivery_error"
            recipient.save(update_fields=("status", "reason_code", "updated_at"))

    sent_count = announcement.recipients.filter(
        status=ServiceAnnouncementRecipient.Status.SENT
    ).count()
    suppressed_count = announcement.recipients.filter(
        status=ServiceAnnouncementRecipient.Status.SUPPRESSED
    ).count()
    failed_count = announcement.recipients.filter(
        status=ServiceAnnouncementRecipient.Status.FAILED
    ).count()
    pending_count = announcement.recipients.filter(
        status=ServiceAnnouncementRecipient.Status.PENDING
    ).count()

    if pending_count > 0:
        final_status = ServiceAnnouncement.Status.QUEUED
    elif failed_count > 0 and sent_count == 0 and suppressed_count == 0:
        final_status = ServiceAnnouncement.Status.FAILED
    elif failed_count > 0:
        final_status = ServiceAnnouncement.Status.PARTIAL
    else:
        final_status = ServiceAnnouncement.Status.SENT

    announcement.sent_count = sent_count
    announcement.suppressed_count = suppressed_count
    announcement.failed_count = failed_count
    announcement.status = final_status
    if pending_count == 0 and announcement.completed_at is None:
        announcement.completed_at = timezone.now()
    announcement.save(
        update_fields=(
            "sent_count",
            "suppressed_count",
            "failed_count",
            "status",
            "completed_at",
            "updated_at",
        )
    )
    return announcement
