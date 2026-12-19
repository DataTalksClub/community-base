from datetime import datetime, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from community_base.mail.backends.memory import outbox
from community_base.mail.models import EmailDelivery
from community_base.mail.sequence_activity import (
    Stage,
    complete_stage,
    enroll_paced,
    evaluate_stalls,
    record_progress,
    record_reply,
)
from community_base.mail.sequences import Eligibility, Step, stop
from community_base.testing import mail_outbox

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def paced(settings, monkeypatch):
    start = datetime.fromisoformat("2026-01-05T13:00:00+00:00")
    clock = {"now": start}
    monkeypatch.setattr(timezone, "now", lambda: clock["now"])
    policy = {"decision": Eligibility.READY}
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_SEQUENCE_ELIGIBILITY": lambda **kwargs: policy["decision"],
    }

    def build_step(purpose, reply_to=""):
        return Step(purpose, purpose, "course-updates", reply_to=reply_to)

    def enroll(email):
        user = get_user_model().objects.create_user(email=email)
        return enroll_paced(
            user=user,
            key="paced-course",
            started_at=clock["now"],
            stages=[
                Stage("setup", build_step("stage_done")),
                Stage("build", build_step("course_done")),
            ],
            nudge_one=build_step("nudge_one", "staff@example.com"),
            nudge_two=build_step("nudge_two", "staff@example.com"),
        )

    def at(days):
        clock["now"] = start + timedelta(days=days)
        return clock["now"]

    with mail_outbox():
        yield enroll, at, policy


def test_stalls_are_personal_escalate_once_and_only_completion_reopens(paced):
    enroll, at, _ = paced
    early = enroll("early@example.com")
    at(5)
    later = enroll("later@example.com")
    at(6)
    assert evaluate_stalls("paced-course") == 0
    at(7)
    assert evaluate_stalls("paced-course") == 1
    assert evaluate_stalls("paced-course") == 0
    first = early.steps.get().delivery
    assert first.purpose == "nudge_one"
    assert first.transport_options == {"reply_to": ["staff@example.com"]}
    assert later.steps.count() == 0

    at(12)
    assert evaluate_stalls("paced-course") == 1
    at(14)
    assert evaluate_stalls("paced-course") == 1
    early.pace.refresh_from_db()
    assert early.pace.suppressed
    assert early.steps.filter(purpose="nudge_two").count() == 1

    assert record_reply(early.pk, stage="setup", occurred_at=at(15))
    assert record_progress(early.pk, stage="setup", occurred_at=at(16))
    assert evaluate_stalls("paced-course") == 0
    assert early.steps.count() == 2

    at(18)
    assert complete_stage(early.pk, stage="setup", occurred_at=timezone.now())
    assert not complete_stage(early.pk, stage="setup", occurred_at=timezone.now())
    early.pace.refresh_from_db()
    assert early.pace.stage_index == 1
    assert not early.pace.suppressed
    milestone = early.steps.get(purpose="stage_done").delivery
    assert milestone.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert outbox[-1].delivery_id == milestone.pk
    assert dict(outbox[-1].context)["stage_key"] == "setup"

    at(25)
    assert evaluate_stalls("paced-course") == 2
    assert early.steps.filter(purpose="nudge_one").count() == 2


def test_reply_and_progress_change_the_next_stall_without_a_fixed_weekday(paced):
    enroll, at, _ = paced
    run = enroll("reply@example.com")
    at(7)
    assert evaluate_stalls("paced-course") == 1
    reply_at = at(10)
    assert record_reply(run.pk, stage="setup", occurred_at=reply_at)
    assert not record_reply(run.pk, stage="setup", occurred_at=reply_at)
    at(14)
    assert evaluate_stalls("paced-course") == 0
    assert record_progress(run.pk, stage="setup", occurred_at=at(15))
    at(21)
    assert evaluate_stalls("paced-course") == 0
    at(22)
    assert evaluate_stalls("paced-course") == 1
    assert not run.steps.filter(purpose="nudge_two").exists()


def test_completion_invalidates_a_queued_stall_nudge_before_relay(paced):
    enroll, at, _ = paced
    run = enroll("finish@example.com")
    at(7)
    with transaction.atomic():
        assert evaluate_stalls("paced-course") == 1
        assert complete_stage(run.pk, stage="setup", occurred_at=timezone.now())

    assert run.steps.get(purpose="nudge_one").delivery.state == EmailDelivery.State.SUPPRESSED
    assert len(outbox) == 1
    assert outbox[0].delivery_id == run.steps.get(purpose="stage_done").delivery_id
    at(14)
    assert evaluate_stalls("paced-course") == 1
    assert len(outbox) == 2


def test_milestone_waits_for_confirmation_and_unsubscribe_stops_future_steps(paced):
    enroll, at, policy = paced
    run = enroll("wait@example.com")
    policy["decision"] = Eligibility.WAIT
    assert complete_stage(run.pk, stage="setup", occurred_at=at(1))
    milestone = run.steps.get()
    assert milestone.delivery_id is None
    assert outbox == []

    policy["decision"] = Eligibility.READY
    assert evaluate_stalls("paced-course") == 1
    milestone.refresh_from_db()
    assert milestone.delivery.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert evaluate_stalls("paced-course") == 0

    stop(user_id=run.user_id, key=run.key)
    at(10)
    assert not complete_stage(run.pk, stage="build", occurred_at=timezone.now())
    assert evaluate_stalls("paced-course") == 0
    assert len(outbox) == 1
