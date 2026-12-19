"""Progress-driven scheduling for the shared mail sequence ledger."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from community_base.mail.models import SequenceEnrollment, SequencePace, SequenceStep
from community_base.mail.sequences import Eligibility, Step, enrollment_eligibility, queue_step

STALL = timedelta(days=7)


@dataclass(frozen=True)
class Stage:
    key: str
    milestone: Step


@transaction.atomic
def enroll_paced(
    *,
    user,
    key: str,
    started_at: datetime,
    stages: Sequence[Stage],
    nudge_one: Step,
    nudge_two: Step,
) -> SequenceEnrollment:
    """Snapshot the site's ordered course stages, message definitions, and personal start."""
    stage_keys = [stage.key for stage in stages]
    if not stage_keys or not all(stage_keys) or len(stage_keys) != len(set(stage_keys)):
        raise ValueError("a paced sequence needs distinct nonempty stage keys")
    _validate_time(started_at)
    validate_email(nudge_one.reply_to)
    validate_email(nudge_two.reply_to)
    enrollment, created = SequenceEnrollment.objects.get_or_create(
        user=user, key=key, defaults={"started_at": started_at}
    )
    if created:
        SequencePace.objects.create(
            enrollment=enrollment,
            stages=[asdict(stage) for stage in stages],
            nudge_one=asdict(nudge_one),
            nudge_two=asdict(nudge_two),
            stage_started_at=started_at,
            next_check_at=started_at + STALL,
        )
    return enrollment


def record_progress(enrollment_id, *, stage: str, occurred_at: datetime) -> bool:
    """Reset the next stall from a course-platform progress event in the current stage."""
    return _record_activity(enrollment_id, stage, occurred_at, "last_progress_at")


def record_reply(enrollment_id, *, stage: str, occurred_at: datetime) -> bool:
    """Record a monitored-mailbox reply without fetching or parsing a mailbox."""
    return _record_activity(enrollment_id, stage, occurred_at, "last_reply_at")


@transaction.atomic
def _record_activity(enrollment_id, stage, occurred_at, field) -> bool:
    _validate_time(occurred_at)
    enrollment, pace = _lock_pace(enrollment_id)
    if not _is_current_stage(enrollment, pace, stage, occurred_at):
        return False

    previous = getattr(pace, field)
    if previous is not None and occurred_at <= previous:
        return False
    latest = _latest_activity(pace)
    setattr(pace, field, occurred_at)
    if not pace.suppressed and occurred_at >= latest:
        pace.revision += 1
        pace.nudge_one_at = None
        pace.next_check_at = occurred_at + STALL
    pace.save(update_fields=[field, "revision", "nudge_one_at", "next_check_at"])
    return True


@transaction.atomic
def complete_stage(enrollment_id, *, stage: str, occurred_at: datetime) -> bool:
    """Advance the stage and queue its milestone in the event transaction."""
    _validate_time(occurred_at)
    enrollment, pace = _lock_pace(enrollment_id)
    if not _is_current_stage(enrollment, pace, stage, occurred_at):
        return False

    current = pace.stages[pace.stage_index]
    step = _create_step(
        enrollment, f"milestone-{pace.stage_index}", occurred_at, current["milestone"], stage
    )
    pace.stage_index += 1
    pace.stage_started_at = occurred_at
    pace.last_progress_at = occurred_at
    pace.last_reply_at = None
    pace.nudge_one_at = None
    pace.suppressed = False
    pace.revision += 1
    pace.next_check_at = None
    if pace.stage_index < len(pace.stages):
        pace.next_check_at = occurred_at + STALL
    pace.save()

    if enrollment_eligibility(enrollment) is Eligibility.READY:
        queue_step(step, enrollment.user)
    return True


def evaluate_stalls(key: str) -> int:
    """Process due enrollments and pending milestones in bounded database chunks."""
    now = timezone.now()
    milestones = SequenceStep.objects.filter(
        enrollment__key=key,
        enrollment__stopped_at__isnull=True,
        trigger=SequenceStep.Trigger.ACTIVITY,
        activity_revision__isnull=True,
        delivery__isnull=True,
    ).values_list("pk", "enrollment_id")
    due = SequencePace.objects.filter(
        enrollment__key=key, enrollment__stopped_at__isnull=True, next_check_at__lte=now
    ).values_list("pk")
    # Use keyset pages, since dispatch changes the due set while it is being read.
    queued = 0
    for page in _keyset_pages(milestones):
        queued += sum(_retry_milestone(owner, step) for step, owner in page)
    for page in _keyset_pages(due):
        queued += sum(_evaluate_one(pk, now) for (pk,) in page)
    return queued


def _keyset_pages(queryset):
    last = 0
    while page := list(queryset.filter(pk__gt=last).order_by("pk")[:100]):
        last = page[-1][0]
        yield page


@transaction.atomic
def _retry_milestone(enrollment_id, step_id) -> bool:
    enrollment, _ = _lock_pace(enrollment_id)
    if enrollment is None or enrollment_eligibility(enrollment) is not Eligibility.READY:
        return False
    step = enrollment.steps.filter(pk=step_id, delivery__isnull=True).first()
    return step is not None and queue_step(step, enrollment.user)


@transaction.atomic
def _evaluate_one(enrollment_id, now) -> bool:
    enrollment, pace = _lock_pace(enrollment_id)
    if pace is None or pace.next_check_at is None or pace.next_check_at > now:
        return False
    decision = enrollment_eligibility(enrollment)
    if decision is Eligibility.STOP:
        return False
    if decision is Eligibility.WAIT:
        pace.next_check_at = now + timedelta(days=1)
        pace.save(update_fields=["next_check_at"])
        return False

    stage = pace.stages[pace.stage_index]["key"]
    first = pace.nudge_one_at is None
    number, message = (1, pace.nudge_one) if first else (2, pace.nudge_two)
    step = _create_step(
        enrollment,
        f"nudge-{number}-{pace.stage_index}-{pace.revision}",
        now,
        message,
        stage,
        revision=pace.revision,
    )
    if not queue_step(step, enrollment.user):
        return False
    if first:
        pace.nudge_one_at = now
        pace.next_check_at = now + STALL
    else:
        pace.suppressed = True
        pace.next_check_at = None
    pace.save(update_fields=["nudge_one_at", "next_check_at", "suppressed"])
    return True


def _create_step(enrollment, event_key, occurred_at, message, stage, *, revision=None):
    return SequenceStep.objects.create(
        enrollment=enrollment,
        trigger=SequenceStep.Trigger.ACTIVITY,
        event_key=event_key,
        activity_revision=revision,
        scheduled_at=occurred_at,
        **(message | {"context": message["context"] | {"stage_key": stage}}),
    )


def _lock_pace(enrollment_id):
    enrollment = SequenceEnrollment.objects.select_for_update().filter(pk=enrollment_id).first()
    if enrollment is None or enrollment.stopped_at is not None:
        return enrollment, None
    return enrollment, SequencePace.objects.filter(enrollment=enrollment).first()


def _is_current_stage(enrollment, pace, stage, occurred_at):
    return (
        enrollment is not None
        and pace is not None
        and pace.stage_index < len(pace.stages)
        and stage == pace.stages[pace.stage_index]["key"]
        and occurred_at >= pace.stage_started_at
    )


def _latest_activity(pace):
    dates = [pace.stage_started_at, pace.last_progress_at, pace.last_reply_at]
    return max(value for value in dates if value is not None)


def _validate_time(value):
    if timezone.is_naive(value) or value > timezone.now():
        raise ValueError("sequence events require an aware timestamp at or before now")
