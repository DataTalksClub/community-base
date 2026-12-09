from __future__ import annotations

import pytest
import requests
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from community_base.jobs.models import JobIntent
from community_base.jobs.runner import PermanentJobError, RetryableJobError
from community_base.mail.backends import memory
from community_base.mail.backends import relay as relay_backend
from community_base.mail.batch import (
    BatchMember,
    MailBatch,
    build_batch,
    split_context,
    submit_batch,
)
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import BATCH_SEND_PATH, RelayMailClient
from community_base.mail.service import MailError, send
from community_base.testing import FakeRelay, FakeResponse, signed_relay_request

BASE_URL = "https://relay.example.com"
BATCH_KEY = "sa:announcement-1"
RECIPIENTS = ("person0@example.com", "person1@example.com", "person2@example.com")
QUEUED = EmailDelivery.State.QUEUED
PENDING = EmailDelivery.State.PENDING
SUPPRESSED = EmailDelivery.State.SUPPRESSED


def _relay_settings(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_BACKEND": "relay",
        "RELAY_BASE_URL": BASE_URL,
        "RELAY_API_KEY": "relay-test-key",
        "RELAY_AUDIENCE": "datatalksclub",
        "RELAY_CLIENT": "dtc-website",
    }


def _prepare(recipients=RECIPIENTS, first=0, **send_arguments):
    """Record the audience's deliveries as a queue step does, with no job each."""
    with transaction.atomic():
        return [
            send(
                "service_announcement",
                recipient,
                {"subject": "Room changed", "body_html": "<p>New room</p>"},
                f"{BATCH_KEY}:member-{first + index}",
                category="events",
                enqueue=False,
                **send_arguments,
            )
            for index, recipient in enumerate(recipients)
        ]


def _patch_relay(monkeypatch, transport):
    client = RelayMailClient(BASE_URL, "relay-test-key", transport=transport)
    monkeypatch.setattr(relay_backend, "configured_client", lambda: client)
    return client


def _states(deliveries):
    return [EmailDelivery.objects.get(pk=delivery.pk).state for delivery in deliveries]


def _refresh(delivery):
    return EmailDelivery.objects.get(pk=delivery.pk)


def _paths(transport):
    return [call[1].removeprefix(BASE_URL) for call in transport.calls]


@pytest.mark.django_db(transaction=True)
def test_send_without_enqueue_records_the_delivery_and_queues_no_job():
    with transaction.atomic():
        delivery = send(
            "service_announcement",
            "person@example.com",
            {"subject": "Room changed"},
            "sa:announcement-1:member-0",
            enqueue=False,
        )

    assert _refresh(delivery).state == PENDING
    assert delivery.job is None
    assert JobIntent.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_send_without_enqueue_still_applies_the_recipient_preference(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_PREFERENCE_RESOLVER": lambda *, to, **_: (
            "suppressed_bounce" if to == "suppressed@example.com" else None
        ),
    }
    with transaction.atomic():
        allowed, suppressed = _prepare(("person@example.com", "suppressed@example.com"))

    assert allowed.state == PENDING
    assert suppressed.state == SUPPRESSED
    assert suppressed.reason_code == "suppressed_bounce"
    assert JobIntent.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_build_batch_names_each_member_by_its_relay_key():
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com", "person1@example.com"))

    built = build_batch(deliveries, idempotency_key=BATCH_KEY, name="Event 42")

    assert built.idempotency_key == BATCH_KEY
    assert built.name == "Event 42"
    assert [member.member_key for member in built.members] == ["member-0", "member-1"]
    assert [member.delivery.pk for member in built.members] == [row.pk for row in deliveries]


@pytest.mark.django_db(transaction=True)
def test_build_batch_refuses_what_cannot_travel_as_one_immutable_batch():
    with transaction.atomic():
        first, second = _prepare(("person0@example.com", "person1@example.com"))
        other_sender = _prepare(("person2@example.com",), first=2, sender="courses")[0]
    with pytest.raises(MailError, match="at least one delivery"):
        build_batch([], idempotency_key=BATCH_KEY)
    with pytest.raises(MailError, match="not keyed as a member of this batch"):
        build_batch([first], idempotency_key="sa:another-announcement")
    with pytest.raises(MailError, match="not keyed as a member of this batch"):
        build_batch([first, second], idempotency_key="sa:announcement-1:member-0")
    with pytest.raises(MailError, match="must share one template, category and sender"):
        build_batch([first, other_sender], idempotency_key=BATCH_KEY)

    EmailDelivery.objects.filter(pk=second.pk).update(state=QUEUED)
    with pytest.raises(MailError, match="only pending deliveries join a batch"):
        build_batch([first, _refresh(second)], idempotency_key=BATCH_KEY)


@pytest.mark.django_db(transaction=True)
def test_build_batch_refuses_transport_options():
    with transaction.atomic():
        plain, with_options = _prepare(
            ("person0@example.com", "person1@example.com"), extra={"reply_to": "r@example.com"}
        )
    EmailDelivery.objects.filter(pk=plain.pk).update(transport_options={})

    with pytest.raises(MailError, match="cannot carry transport options"):
        build_batch([plain, with_options], idempotency_key=BATCH_KEY)


def _context_resolver(*, delivery, context):
    context["user_name"] = delivery.recipient_email.partition("@")[0]
    context["site_name"] = "DataTalks.Club"
    return context


@pytest.mark.django_db(transaction=True)
def test_each_member_keeps_the_context_the_deliver_job_would_have_passed(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_CONTEXT_RESOLVER": _context_resolver,
    }
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com", "person1@example.com"))

    built = build_batch(deliveries, idempotency_key=BATCH_KEY)
    shared, metadata = split_context(built)

    assert dict(built.members[0].context) == {
        "subject": "Room changed",
        "body_html": "<p>New room</p>",
        "user_name": "person0",
        "site_name": "DataTalks.Club",
    }
    assert shared == {
        "subject": "Room changed",
        "body_html": "<p>New room</p>",
        "site_name": "DataTalks.Club",
    }
    assert metadata == [{"user_name": "person0"}, {"user_name": "person1"}]


def test_split_context_shares_only_what_every_member_holds_identically():
    def member(*contexts):
        return tuple(
            BatchMember(None, f"member-{index}", context) for index, context in enumerate(contexts)
        )

    first = MailBatch("k", "", member({"a": None, "b": 1, "flag": 1}, {"b": 1, "flag": True}))
    second = MailBatch("k", "", member({"a": None, "b": 1}, {"b": 1, "a": None}))

    # A missing value is not the same as an equal one, nor is True the same as 1.
    assert split_context(first) == ({"b": 1}, [{"a": None, "flag": 1}, {"flag": True}])
    assert split_context(second) == ({"a": None, "b": 1}, [{}, {}])


@pytest.mark.django_db(transaction=True)
def test_a_member_whose_context_cannot_be_resolved_is_refused(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_CONTEXT_RESOLVER": lambda *, delivery, context: "not an object",
    }
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com",))

    with pytest.raises(MailError, match="invalid mail context"):
        build_batch(deliveries, idempotency_key=BATCH_KEY)


@pytest.mark.django_db(transaction=True)
def test_memory_backend_records_one_outbox_entry_for_the_whole_batch():
    memory.outbox.clear()
    try:
        with transaction.atomic():
            deliveries = _prepare()

        result = submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))

        assert result.enqueued == ("member-0", "member-1", "member-2")
        assert result.skipped == ()
        assert _states(deliveries) == [QUEUED] * 3
        assert len(memory.outbox) == 1
        entry = memory.outbox[0]
        assert entry.idempotency_key == BATCH_KEY
        assert entry.purpose == "service_announcement"
        assert entry.recipients == RECIPIENTS
        assert entry.context == {"subject": "Room changed", "body_html": "<p>New room</p>"}
        assert JobIntent.objects.count() == 0
    finally:
        memory.outbox.clear()


@pytest.mark.django_db(transaction=True)
def test_a_backend_that_cannot_submit_a_batch_fails_closed(settings):
    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, "MAIL_BACKEND": "ses_local"}
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com",))

    with pytest.raises(ImproperlyConfigured, match="cannot submit a batch"):
        submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))

    assert _states(deliveries) == [PENDING]


@pytest.mark.django_db(transaction=True)
def test_relay_backend_submits_one_request_and_records_only_what_relay_answers(
    settings, monkeypatch
):
    _relay_settings(settings)
    transport = FakeRelay()
    transport.batch_suppressed["person1@example.com"] = "hard_bounce"
    _patch_relay(monkeypatch, transport)
    with transaction.atomic():
        deliveries = _prepare()

    result = submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))

    assert result.enqueued == ("member-0", "member-2")
    assert [(item.member_key, item.reason) for item in result.skipped] == [
        ("member-1", "hard_bounce")
    ]
    assert result.replayed_count == 0
    assert _states(deliveries) == [QUEUED, SUPPRESSED, QUEUED]
    skipped = _refresh(deliveries[1])
    assert skipped.reason_code == "hard_bounce"
    assert skipped.external_message_id == result.skipped[0].message_id
    assert _refresh(deliveries[0]).external_message_id == ""
    # One request for three recipients, and no per-recipient delivery job.
    assert _paths(transport) == [BATCH_SEND_PATH]
    assert JobIntent.objects.count() == 0
    payload = transport.batches[0]
    assert payload["audience"] == "datatalksclub"
    assert payload["client"] == "dtc-website"
    assert payload["template_key"] == "service_announcement"
    assert payload["idempotency_key"] == BATCH_KEY
    assert [member["source_object_key"] for member in payload["members"]] == [
        "member-0",
        "member-1",
        "member-2",
    ]


@pytest.mark.django_db(transaction=True)
def test_a_lost_answer_is_recovered_by_resubmitting_the_same_batch(settings, monkeypatch):
    _relay_settings(settings)
    transport = FakeRelay()
    transport.batch_suppressed["person1@example.com"] = "hard_bounce"
    _patch_relay(monkeypatch, transport)
    with transaction.atomic():
        deliveries = _prepare()

    submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))
    # Relay holds the batch, but a callback moved one member on and the local
    # rows of the other two never learned the outcome.
    EmailDelivery.objects.filter(pk=deliveries[2].pk).update(state=EmailDelivery.State.DELIVERED)
    EmailDelivery.objects.filter(pk__in=[deliveries[0].pk, deliveries[1].pk]).update(
        state=PENDING, reason_code="", external_message_id=""
    )

    again = submit_batch(
        build_batch([_refresh(deliveries[0]), _refresh(deliveries[1])], idempotency_key=BATCH_KEY)
    )

    assert again.replayed_count == 2
    assert again.enqueued == ("member-0",)
    assert [item.member_key for item in again.skipped] == ["member-1"]
    assert _states(deliveries) == [QUEUED, SUPPRESSED, EmailDelivery.State.DELIVERED]
    assert len(transport.messages) == 3
    assert _paths(transport) == [BATCH_SEND_PATH, BATCH_SEND_PATH]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("failure", "error", "code"),
    [
        (requests.ConnectionError("unavailable"), RetryableJobError, "relay_mail_unavailable"),
        (
            requests.Timeout("unknown acknowledgement"),
            RetryableJobError,
            "relay_mail_unavailable",
        ),
        (
            FakeResponse(503, {"error": {"code": "unavailable"}}),
            RetryableJobError,
            "relay_mail_unavailable",
        ),
        (FakeResponse(429, {}), RetryableJobError, "relay_mail_unavailable"),
        (FakeResponse(202, {"unexpected": "shape"}), RetryableJobError, "relay_mail_unavailable"),
        (
            FakeResponse(404, {"error": {"code": "not_found"}}),
            PermanentJobError,
            "relay_mail_rejected",
        ),
        (
            FakeResponse(400, {"error": {"code": "validation_error"}}),
            PermanentJobError,
            "relay_mail_rejected",
        ),
    ],
)
def test_a_failed_submission_leaves_every_member_pending(
    settings, monkeypatch, failure, error, code
):
    _relay_settings(settings)
    transport = FakeRelay()
    transport.next_response = failure
    _patch_relay(monkeypatch, transport)
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com", "person1@example.com"))

    with pytest.raises(error, match=code):
        submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))

    assert _states(deliveries) == [PENDING, PENDING]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("missing", ["RELAY_AUDIENCE", "RELAY_CLIENT"])
def test_the_relay_scope_is_required_before_any_request(settings, monkeypatch, missing):
    _relay_settings(settings)
    settings.COMMUNITY_BASE = {
        key: value for key, value in settings.COMMUNITY_BASE.items() if key != missing
    }
    transport = FakeRelay()
    _patch_relay(monkeypatch, transport)
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com",))

    with pytest.raises(PermanentJobError, match="relay_batch_not_configured"):
        submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))

    assert transport.calls == []
    assert _states(deliveries) == [PENDING]


@pytest.mark.django_db(transaction=True)
def test_a_relay_callback_reaches_a_batch_member_through_its_relay_key(
    client, settings, monkeypatch
):
    _relay_settings(settings)
    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, "RELAY_WEBHOOK_SECRET": "batch-secret"}
    transport = FakeRelay()
    _patch_relay(monkeypatch, transport)
    with transaction.atomic():
        deliveries = _prepare(("person0@example.com",))
    submit_batch(build_batch(deliveries, idempotency_key=BATCH_KEY))
    callback = signed_relay_request(
        {
            "event_id": "callback:batch-1",
            "event_type": "delivery.delivered",
            "message_id": "relay-message-9",
            "client_reference": f"{BATCH_KEY}:member-0",
            "timestamp": timezone.now().isoformat(),
        },
        "batch-secret",
    )

    response = callback.post(client, "/internal/mail/callback")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "created": True, "applied": True}
    assert _states(deliveries) == [EmailDelivery.State.DELIVERED]
    assert _refresh(deliveries[0]).external_message_id == "relay-message-9"
