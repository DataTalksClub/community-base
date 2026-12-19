"""Enrollment-relative email sequences backed by durable mail deliveries."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from django.db import transaction
from django.utils import timezone

from community_base.kernel.hooks import configured_callable
from community_base.mail.models import EmailDelivery, SequenceEnrollment, SequenceStep
from community_base.mail.service import send


class Eligibility(Enum):
    READY = "ready"
    WAIT = "wait"
    STOP = "stop"


@dataclass(frozen=True)
class Step:
    purpose: str
    template_key: str
    category: str
    context: dict = field(default_factory=dict)
    sender: str = ""
    reply_to: str = ""


@transaction.atomic
def enroll(*, user, key: str, started_at: datetime, steps: Sequence[Step]) -> SequenceEnrollment:
    """Snapshot one step per day. Repeated enrollment preserves the original schedule."""
    if not steps or timezone.is_naive(started_at):
        raise ValueError("email sequence needs steps and an aware start time")
    enrollment, created = SequenceEnrollment.objects.get_or_create(
        user=user, key=key, defaults={"started_at": started_at, "next_at": started_at}
    )
    if created:
        SequenceStep.objects.bulk_create(
            SequenceStep(
                enrollment=enrollment,
                day=day,
                scheduled_at=started_at + timedelta(days=day - 1),
                purpose=step.purpose,
                template_key=step.template_key,
                category=step.category,
                context=step.context,
                sender=step.sender,
                reply_to=step.reply_to,
            )
            for day, step in enumerate(steps, 1)
        )
    return enrollment


def stop(*, user_id, key: str) -> None:
    """Permanently stop this run, including any queued delivery yet to start."""
    SequenceEnrollment.objects.filter(user_id=user_id, key=key, stopped_at__isnull=True).update(
        stopped_at=timezone.now(), next_at=None
    )


def dispatch_due(key: str, *, limit: int = 100) -> int:
    """Queue at most one step per due enrollment per day, in order."""
    now = timezone.now()
    ids = list(
        SequenceEnrollment.objects.filter(key=key, next_at__lte=now)
        .order_by("next_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    return sum(_dispatch_one(pk, now) for pk in ids)


@transaction.atomic
def _dispatch_one(pk, now: datetime) -> bool:
    enrollment = (
        SequenceEnrollment.objects.select_for_update().filter(pk=pk, next_at__lte=now).first()
    )
    if enrollment is None:
        return False

    decision = enrollment_eligibility(enrollment)
    if decision is Eligibility.STOP:
        return False
    if decision is Eligibility.WAIT:
        enrollment.next_at = now + timedelta(minutes=5)
        enrollment.save(update_fields=["next_at"])
        return False

    remaining = enrollment.steps.filter(trigger=SequenceStep.Trigger.DAY, delivery__isnull=True)
    accepted = queue_step(remaining.first(), enrollment.user)
    if accepted:
        enrollment.next_at = now + timedelta(days=1) if remaining.exists() else None
        enrollment.save(update_fields=["next_at"])
    return accepted


def queue_step(step: SequenceStep, user) -> bool:
    """Link one delivery while the caller holds the enrollment lock."""
    suffix = step.day if step.trigger == SequenceStep.Trigger.DAY else step.event_key
    step.delivery = send(
        purpose=step.purpose,
        template_key=step.template_key,
        to=user.email,
        context=step.context,
        category=step.category,
        sender=step.sender,
        user=user,
        related=step,
        extra={"reply_to": step.reply_to} if step.reply_to else None,
        idempotency_key=f"sequence:{step.enrollment_id}:{suffix}",
    )
    step.save(update_fields=["delivery"])
    if step.delivery.state == EmailDelivery.State.SUPPRESSED:
        stop(user_id=user.pk, key=step.enrollment.key)
        return False
    return True


def enrollment_eligibility(enrollment: SequenceEnrollment) -> Eligibility:
    if enrollment.stopped_at is not None:
        return Eligibility.STOP
    user = enrollment.user
    decision = _eligibility(enrollment.key, user)
    suppressed = (
        enrollment.steps.filter(
            delivery__state__in=(
                EmailDelivery.State.SUPPRESSED,
                EmailDelivery.State.HARD_BOUNCED,
                EmailDelivery.State.COMPLAINED,
            ),
        )
        .exclude(delivery__reason_code="sequence_ineligible")
        .exists()
    )
    if decision is Eligibility.STOP or suppressed:
        stop(user_id=user.pk, key=enrollment.key)
        return Eligibility.STOP
    return decision


def delivery_allowed(delivery: EmailDelivery) -> bool:
    """Recheck sequence eligibility and invalidate obsolete nudges before transport."""
    step = SequenceStep.objects.filter(delivery=delivery).select_related("enrollment__user").first()
    if step is None:
        return False
    enrollment = step.enrollment
    if enrollment.stopped_at is not None:
        return False
    user = enrollment.user
    if (
        user.email != delivery.recipient_email
        or user.pk != delivery.recipient_user_id
        or _eligibility(enrollment.key, user) is not Eligibility.READY
    ):
        stop(user_id=user.pk, key=enrollment.key)
        return False
    if step.activity_revision is not None:
        return enrollment.pace.revision == step.activity_revision
    return True


def _eligibility(key: str, user) -> Eligibility:
    resolver = configured_callable("MAIL_SEQUENCE_ELIGIBILITY")
    if resolver is None:
        return Eligibility.STOP
    result = resolver(key=key, user=user)
    if not isinstance(result, Eligibility):
        raise ValueError("invalid mail sequence eligibility")
    return result
