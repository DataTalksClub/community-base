from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import transaction

from community_base.config import service
from community_base.coursework.deadline_reminders import (
    REMINDER_HANDLER,
    ReminderCheckpoint,
    ReminderTarget,
    queue_due_reminders,
    run_deadline_reminder,
)
from community_base.coursework.deadlines import (
    ACTION_HANDLER,
    DeadlineStage,
    queue_deadline_followups,
)
from community_base.jobs.models import JobIntent

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def backend(settings):
    backend = SimpleNamespace(candidates=Mock(return_value=()), send_reminder=Mock())
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_START_AT": NOW - timedelta(days=2),
        "COURSEWORK_REMINDER_BACKEND": backend,
    }
    service.runtime.reset()
    yield backend
    service.runtime.reset()


def configure_targets(backend, targets):
    backend.candidates.side_effect = lambda stage, now: targets.get(stage, [])


def reminder_payloads():
    return [
        item.payload for item in JobIntent.objects.filter(handler=REMINDER_HANDLER).order_by("id")
    ]


def test_reminders_queue_once_at_nominal_deadline_checkpoints(backend):
    configure_targets(
        backend,
        {
            DeadlineStage.HOMEWORK: [ReminderTarget(11, NOW + DAY)],
            DeadlineStage.PROJECT_SUBMISSION: [ReminderTarget(21, NOW + DAY)],
            DeadlineStage.PROJECT_REVIEW: [
                ReminderTarget(31, NOW + 3 * DAY, NOW - 3 * DAY),
                ReminderTarget(32, NOW + DAY, NOW - 5 * DAY),
            ],
        },
    )

    assert queue_due_reminders(now=NOW) == {
        DeadlineStage.HOMEWORK: 1,
        DeadlineStage.PROJECT_SUBMISSION: 1,
        DeadlineStage.PROJECT_REVIEW: 2,
    }
    assert not any(queue_due_reminders(now=NOW + timedelta(minutes=5)).values())
    assert {(item["target_id"], item["checkpoint"]) for item in reminder_payloads()} == {
        (11, ReminderCheckpoint.DAY_BEFORE),
        (21, ReminderCheckpoint.DAY_BEFORE),
        (31, ReminderCheckpoint.MIDPOINT),
        (32, ReminderCheckpoint.DAY_BEFORE),
    }
    backend.send_reminder.assert_not_called()


def test_short_and_overlapping_review_windows_send_one_checkpoint(backend):
    six_hours = timedelta(hours=6)
    configure_targets(
        backend,
        {
            DeadlineStage.PROJECT_REVIEW: [
                ReminderTarget(31, NOW + six_hours, NOW - six_hours),
                ReminderTarget(32, NOW + DAY, NOW - DAY),
            ],
        },
    )
    assert queue_due_reminders(now=NOW)[DeadlineStage.PROJECT_REVIEW] == 2
    assert queue_due_reminders(now=NOW + six_hours)[DeadlineStage.PROJECT_REVIEW] == 0
    assert {(item["target_id"], item["checkpoint"]) for item in reminder_payloads()} == {
        (31, ReminderCheckpoint.MIDPOINT),
        (32, ReminderCheckpoint.DAY_BEFORE),
    }


def test_worker_uses_stable_reference_only_during_send_window(backend):
    configure_targets(backend, {DeadlineStage.HOMEWORK: [ReminderTarget(11, NOW + DAY)]})
    assert queue_due_reminders(now=NOW)[DeadlineStage.HOMEWORK] == 1
    [payload] = reminder_payloads()
    with patch("community_base.coursework.deadline_reminders.timezone.now", return_value=NOW):
        run_deadline_reminder(None, payload)
        run_deadline_reminder(None, payload)
    first, second = backend.send_reminder.call_args_list
    assert first == second
    assert first.args == (
        DeadlineStage.HOMEWORK,
        11,
        NOW + DAY,
        ReminderCheckpoint.DAY_BEFORE,
        "coursework-reminder-homework-11-20261213120000000000-day-before",
    )
    for expired in (NOW + DAY, NOW + DAY + timedelta(hours=1)):
        with patch(
            "community_base.coursework.deadline_reminders.timezone.now", return_value=expired
        ):
            run_deadline_reminder(None, payload)
    assert backend.send_reminder.call_count == 2


def test_distinct_short_review_checkpoints_do_not_get_coalesced(backend):
    opened_at = NOW
    deadline = opened_at + timedelta(hours=28)
    configure_targets(
        backend,
        {
            DeadlineStage.PROJECT_REVIEW: [ReminderTarget(32, deadline, opened_at)],
        },
    )
    day_before = opened_at + timedelta(hours=4)
    midpoint = opened_at + timedelta(hours=14)
    assert (
        queue_due_reminders(now=day_before + timedelta(hours=2))[DeadlineStage.PROJECT_REVIEW] == 1
    )
    assert queue_due_reminders(now=midpoint)[DeadlineStage.PROJECT_REVIEW] == 1
    payloads = {item["checkpoint"]: item for item in reminder_payloads()}
    assert payloads.keys() == {ReminderCheckpoint.DAY_BEFORE, ReminderCheckpoint.MIDPOINT}

    with patch("community_base.coursework.deadline_reminders.timezone.now", return_value=midpoint):
        run_deadline_reminder(None, payloads[ReminderCheckpoint.DAY_BEFORE])
        run_deadline_reminder(None, payloads[ReminderCheckpoint.MIDPOINT])
    backend.send_reminder.assert_called_once()
    assert backend.send_reminder.call_args.args[3] == ReminderCheckpoint.MIDPOINT


def test_outage_catches_up_only_the_latest_checkpoint(backend):
    opened_at = NOW - timedelta(days=4)
    deadline = NOW + timedelta(hours=4)
    configure_targets(
        backend,
        {
            DeadlineStage.PROJECT_REVIEW: [ReminderTarget(32, deadline, opened_at)],
        },
    )
    assert queue_due_reminders(now=NOW)[DeadlineStage.PROJECT_REVIEW] == 1
    [payload] = reminder_payloads()
    assert payload["checkpoint"] == ReminderCheckpoint.DAY_BEFORE


def test_sweep_skips_historical_checkpoints_and_closed_work(backend, settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_START_AT": NOW - timedelta(minutes=15),
    }
    configure_targets(
        backend,
        {
            DeadlineStage.HOMEWORK: [
                ReminderTarget(11, NOW + DAY - timedelta(minutes=20)),
                ReminderTarget(12, NOW - timedelta(minutes=20)),
                ReminderTarget(13, NOW + DAY - timedelta(minutes=10)),
            ],
        },
    )
    assert queue_due_reminders(now=NOW)[DeadlineStage.HOMEWORK] == 1
    assert [item["target_id"] for item in reminder_payloads()] == [13]


def test_manual_followups_share_automatic_intents(backend):
    with transaction.atomic():
        for _ in range(2):
            queue_deadline_followups(DeadlineStage.PROJECT_REVIEW, 31)
    assert {
        item.payload["action"] for item in JobIntent.objects.filter(handler=ACTION_HANDLER)
    } == {"project_results", "issue_certificates"}
    assert JobIntent.objects.filter(handler=ACTION_HANDLER).count() == 2


def test_web_manual_followups_defer_to_local_worker(
    backend,
    settings,
    django_capture_on_commit_callbacks,
):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "JOBS_BACKEND": "relay",
        "JOBS_DEFERRED_HANDLERS": (ACTION_HANDLER,),
    }

    with (
        patch("community_base.jobs.dispatch._best_effort_submit") as provider,
        django_capture_on_commit_callbacks(execute=True),
        transaction.atomic(),
    ):
        queue_deadline_followups(DeadlineStage.HOMEWORK, 11)
    provider.assert_not_called()
    intent = JobIntent.objects.get(handler=ACTION_HANDLER)
    assert intent.status == JobIntent.Status.PENDING
    assert intent.payload == {"action": "homework_results", "target_id": 11}
