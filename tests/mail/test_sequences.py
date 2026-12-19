from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from community_base.mail.backends.memory import outbox
from community_base.mail.jobs import deliver
from community_base.mail.models import EmailDelivery
from community_base.mail.sequences import Eligibility, Step, dispatch_due, enroll, stop
from community_base.testing import mail_outbox

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def sequence(settings):
    policy = {"eligibility": Eligibility.READY}
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_SEQUENCE_ELIGIBILITY": lambda **kwargs: policy["eligibility"],
        "MAIL_TEMPLATE_VERSION_RESOLVER": lambda key: {"layout": 2}[key],
    }
    user = get_user_model().objects.create_user(email="test@example.com")
    start = timezone.now()
    steps = [Step("course_email", "layout", "newsletter", {"day": day}) for day in range(1, 9)]
    with mail_outbox():
        yield policy, user, start, steps


def test_enrollment_preserves_schedule_and_publishes_only_due_step(sequence, monkeypatch):
    _, user, start, steps = sequence
    run = enroll(user=user, key="course", started_at=start, steps=steps)
    again = enroll(user=user, key="course", started_at=start + timedelta(hours=1), steps=steps)
    assert again.pk == run.pk
    assert list(run.steps.values_list("scheduled_at", flat=True)) == [
        start + timedelta(days=offset) for offset in range(8)
    ]

    assert dispatch_due("course") == 1
    assert dispatch_due("course") == 0
    day_one = run.steps.get(day=1).delivery
    assert day_one.template_key == "layout"
    assert day_one.template_version == 2
    assert day_one.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert [item.delivery_id for item in outbox] == [day_one.pk]

    run.refresh_from_db()
    monkeypatch.setattr("community_base.mail.sequences.timezone.now", lambda: run.next_at)
    assert dispatch_due("course") == 1
    assert run.steps.get(day=2).delivery.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert EmailDelivery.objects.count() == 2


def test_late_confirmation_waits_and_keeps_steps_one_day_apart(sequence, monkeypatch):
    policy, user, start, steps = sequence
    run = enroll(user=user, key="course", started_at=start, steps=steps)
    policy["eligibility"] = Eligibility.WAIT
    assert dispatch_due("course") == 0
    assert not EmailDelivery.objects.exists()

    confirmed_at = start + timedelta(days=3)
    policy["eligibility"] = Eligibility.READY
    monkeypatch.setattr("community_base.mail.sequences.timezone.now", lambda: confirmed_at)
    assert dispatch_due("course") == 1
    assert dispatch_due("course") == 0
    assert run.steps.get(day=1).delivery_id
    assert run.steps.get(day=2).delivery_id is None
    run.refresh_from_db()
    assert run.next_at == confirmed_at + timedelta(days=1)


def test_opt_out_after_queue_cancels_worker_and_future_steps(sequence):
    _, user, start, steps = sequence
    run = enroll(user=user, key="course", started_at=start, steps=steps)
    with transaction.atomic():
        assert dispatch_due("course") == 1
        stop(user_id=user.pk, key="course")

    delivery = run.steps.get(day=1).delivery
    assert delivery.state == EmailDelivery.State.SUPPRESSED
    assert outbox == []
    run.refresh_from_db()
    assert run.next_at is None
    assert dispatch_due("course") == 0


def test_worker_retry_does_not_send_an_already_accepted_step(sequence):
    _, user, start, steps = sequence
    run = enroll(user=user, key="course", started_at=start, steps=steps)
    assert dispatch_due("course") == 1
    delivery = run.steps.get(day=1).delivery

    deliver(None, {"delivery_id": str(delivery.pk)})
    assert len(outbox) == 1
