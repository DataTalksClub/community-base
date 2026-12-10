import uuid
from datetime import timedelta
from threading import Barrier, get_ident
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.jobs.operations import run_due
from community_base.jobs.registry import JobContext, JobPayload, register_handler, schedule
from community_base.jobs.scheduling import (
    desired_local_schedules,
    dispatch_registered_schedule,
    parse_stored_kwargs,
    schedule_changes,
)

COMPLETED = []


@register_handler("tests.operations.complete")
def complete_handler(context: JobContext, payload: JobPayload):
    COMPLETED.append(context.job_id)


schedule(
    "tests.operations.complete",
    "17 * * * *",
    {"record_id": 1},
    name="tests.operations.hourly",
)


def make_intent(*, available_at=None):
    return JobIntent.objects.create(
        handler="tests.operations.complete",
        key_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        payload={"record_id": 1},
        payload_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        available_at=available_at or timezone.now(),
    )


@pytest.fixture(autouse=True)
def clear_completed():
    COMPLETED.clear()


@pytest.mark.django_db
def test_jobs_run_due_runs_only_due_intents(capsys):
    due = make_intent()
    future = make_intent(available_at=timezone.now() + timedelta(hours=1))
    call_command("jobs_run_due")
    due.refresh_from_db()
    future.refresh_from_db()
    assert due.status == JobIntent.Status.SUCCEEDED
    assert future.status == JobIntent.Status.PENDING
    assert COMPLETED == [due.id]
    assert "found=1 submitted=1" in capsys.readouterr().out


@pytest.mark.django_db
def test_jobs_sweep_reports_expired_leases(capsys):
    intent = make_intent()
    JobIntent.objects.filter(id=intent.id).update(
        status=JobIntent.Status.RUNNING,
        attempts=1,
        lease_token=uuid.uuid4(),
        lease_expires_at=timezone.now() - timedelta(seconds=1),
    )
    call_command("jobs_sweep")
    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.FAILED
    assert "recovered=1 dead=0" in capsys.readouterr().out


def test_schedule_diff_identifies_create_update_and_unchanged():
    specs = {item.name: item for item in desired_local_schedules()}
    due = specs["community-base:jobs-run-due"]
    hourly = specs["community-base:tests.operations.hourly"]
    existing = {
        due.name: {
            "func": due.func,
            "cron": due.cron,
            "kwargs": due.kwargs,
            "repeats": -1,
        },
        hourly.name: {
            "func": hourly.func,
            "cron": "0 0 * * *",
            "kwargs": hourly.kwargs,
            "repeats": -1,
        },
        "community-base:removed": {
            "func": "removed.handler",
            "cron": "0 0 * * *",
            "kwargs": {},
            "repeats": -1,
        },
    }
    changes = schedule_changes(existing)
    assert ("unchanged", "community-base:jobs-run-due") in changes
    assert ("update", "community-base:tests.operations.hourly") in changes
    assert ("delete", "community-base:removed") in changes
    new_changes = schedule_changes({})
    assert ("create", "community-base:jobs-run-due") in new_changes
    assert ("create", "community-base:tests.operations.hourly") in new_changes
    assert all(action == "create" for action, _name in new_changes)


def test_schedule_diff_parses_django_q_text_kwargs():
    value = "{'schedule_name': 'hourly', 'q_options': {'task_name': 'hourly'}}"
    assert parse_stored_kwargs(value) == {
        "schedule_name": "hourly",
        "q_options": {"task_name": "hourly"},
    }
    assert parse_stored_kwargs("not valid Python") == {}


@pytest.mark.django_db(transaction=True)
def test_registered_schedule_dispatches_once_per_utc_minute():
    first = dispatch_registered_schedule(schedule_name="tests.operations.hourly")
    second = dispatch_registered_schedule(schedule_name="tests.operations.hourly")
    assert first == second
    assert JobIntent.objects.get(id=first).status == JobIntent.Status.SUCCEEDED


def test_sync_schedules_is_a_noop_for_sync_backend(capsys, settings):
    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "sync"}
    call_command("sync_schedules")
    assert "no persistent scheduler" in capsys.readouterr().out


@pytest.mark.django_db
def test_due_runner_submits_each_identifier_to_selected_backend():
    first = make_intent()
    second = make_intent()
    backend = Mock()
    with patch("community_base.jobs.operations.get_backend", return_value=backend):
        assert run_due() == (2, 2)
    assert {call.args[0] for call in backend.submit.call_args_list} == {first.id, second.id}


@pytest.mark.django_db
def test_parallel_handlers_defer_inline_and_run_on_independent_workers(
    settings, django_capture_on_commit_callbacks
):
    handler = "tests.operations.complete"
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "JOBS_BACKEND": "sync",
        "JOBS_PARALLEL_HANDLERS": (handler,),
    }
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        intents = [
            dispatch_after_commit(handler, f"parallel:{target}", {"record_id": target})[0]
            for target in (1, 2)
        ]
    assert JobIntent.objects.filter(status=JobIntent.Status.PENDING).count() == 2
    gate = Barrier(2, timeout=5)
    worker_threads = {}

    def submit(intent_id):
        worker_threads[intent_id] = get_ident()
        gate.wait()

    backend = Mock()
    backend.submit.side_effect = submit
    with patch("community_base.jobs.operations.get_backend", return_value=backend):
        assert run_due() == (2, 2)
    assert worker_threads.keys() == {intent.id for intent in intents}
    assert len(set(worker_threads.values())) == 2
