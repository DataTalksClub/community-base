"""Queue dated coursework reminders against the published deadline."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from django.db import transaction
from django.utils import timezone

from community_base.coursework.automation import get_automation_policy
from community_base.coursework.deadlines import (
    DeadlineStage,
    get_deadline_start_at,
    load_coursework_backend,
)
from community_base.jobs import dispatch_after_commit, register_handler, schedule
from community_base.jobs.dispatch import DispatchConflict

REMINDER_HANDLER = "coursework.deadline_reminder"
SWEEP_HANDLER = "coursework.queue_deadline_reminders"
DAY = timedelta(days=1)
SWEEP_INTERVAL = timedelta(minutes=5)


class ReminderCheckpoint(StrEnum):
    DAY_BEFORE = "day_before"
    MIDPOINT = "midpoint"


@dataclass(frozen=True)
class ReminderTarget:
    target_id: int
    deadline: datetime
    opened_at: datetime | None = None


def _backend():
    return load_coursework_backend("COURSEWORK_REMINDER_BACKEND", ("candidates", "send_reminder"))


def _next_sweep(at):
    tick = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
    return tick if at == tick else tick + SWEEP_INTERVAL


def _checkpoints(stage, deadline, opened_at):
    day_before = (ReminderCheckpoint.DAY_BEFORE, deadline - DAY)
    if stage != DeadlineStage.PROJECT_REVIEW or opened_at is None:
        return (day_before,)
    opened_at = opened_at.astimezone(UTC)
    if deadline <= opened_at:
        return ()
    midpoint = (ReminderCheckpoint.MIDPOINT, opened_at + (deadline - opened_at) / 2)
    if day_before[1] < opened_at:
        return (midpoint,)
    if _next_sweep(day_before[1]) == _next_sweep(midpoint[1]):
        return (day_before,)
    return tuple(sorted((midpoint, day_before), key=lambda item: item[1]))


def _available_checkpoint(stage, deadline, opened_at, start, now):
    window_end = deadline
    for checkpoint, planned in reversed(_checkpoints(stage, deadline, opened_at)):
        if start <= planned <= now < window_end:
            return checkpoint, planned, window_end
        window_end = planned
    return None


def _reference(stage, target_id, deadline, checkpoint):
    due_key = deadline.strftime("%Y%m%d%H%M%S%f")
    return f"coursework-reminder-{stage}-{target_id}-{due_key}-{checkpoint}".replace("_", "-")


def _queue_reminder(stage, target_id, deadline, checkpoint, scheduled_for, window_end):
    payload = {
        "stage": str(stage),
        "target_id": target_id,
        "checkpoint": str(checkpoint),
        "scheduled_for": scheduled_for.isoformat(),
        "window_end": window_end.isoformat(),
        "deadline": deadline.isoformat(),
    }
    reference = _reference(stage, target_id, deadline, checkpoint)
    try:
        with transaction.atomic():
            _intent, created = dispatch_after_commit(REMINDER_HANDLER, reference, payload)
    except DispatchConflict:
        # Editing the opening time can move the midpoint without changing its identity.
        # Keep the existing intent and its original send window.
        return False
    return created


def queue_due_reminders(*, now=None) -> dict[str, int]:
    """Record due reminder intents. The worker resolves current recipients independently."""
    queued = dict.fromkeys(DeadlineStage, 0)
    start = get_deadline_start_at()
    if start is None or not get_automation_policy().enabled:
        return queued
    backend = _backend()
    if backend is None:
        return queued

    now = (now or timezone.now()).astimezone(UTC)
    for stage in DeadlineStage:
        for target in backend.candidates(stage, now):
            deadline = target.deadline.astimezone(UTC)
            due_checkpoint = _available_checkpoint(stage, deadline, target.opened_at, start, now)
            if due_checkpoint is not None:
                checkpoint, scheduled_for, window_end = due_checkpoint
                queued[stage] += _queue_reminder(
                    stage, target.target_id, deadline, checkpoint, scheduled_for, window_end
                )
    return queued


@register_handler(SWEEP_HANDLER)
def run_reminder_sweep(context, payload):
    return queue_due_reminders()


@register_handler(REMINDER_HANDLER)
def run_deadline_reminder(context, payload):
    start = get_deadline_start_at()
    if start is None or not get_automation_policy().enabled:
        return
    deadline = datetime.fromisoformat(payload["deadline"]).astimezone(UTC)
    scheduled_for = datetime.fromisoformat(payload["scheduled_for"]).astimezone(UTC)
    window_end = datetime.fromisoformat(payload["window_end"]).astimezone(UTC)
    if not start <= scheduled_for <= timezone.now() < min(window_end, deadline):
        return
    backend = _backend()
    if backend is None:
        return

    stage = DeadlineStage(payload["stage"])
    target_id = payload["target_id"]
    checkpoint = ReminderCheckpoint(payload["checkpoint"])
    backend.send_reminder(
        stage, target_id, deadline, checkpoint, _reference(stage, target_id, deadline, checkpoint)
    )


schedule(SWEEP_HANDLER, "*/5 * * * *", {})
