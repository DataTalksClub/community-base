from __future__ import annotations

from unittest.mock import patch

import pytest
import requests
from django.db import transaction

from community_base.jobs.models import JobIntent
from community_base.jobs.runner import RetryableJobError
from community_base.mail.backends import relay as relay_backend
from community_base.mail.models import EmailDelivery, SequenceStep
from community_base.mail.relay import RelayMailClient, RelayMailError
from community_base.mail.service import send
from community_base.testing import FakeRelay, FakeResponse


@pytest.fixture
def relay_settings(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_BACKEND": "relay",
        "RELAY_BASE_URL": "https://relay.example.com",
        "RELAY_API_KEY": "relay-test-key",
    }


@pytest.mark.django_db(transaction=True)
def test_fake_relay_send_reaches_provider_accepted(relay_settings):
    transport = FakeRelay()
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        with transaction.atomic():
            delivery = send(
                "event_registration",
                "person@example.com",
                {"event_name": "Test event"},
                "event-registration:1",
                category="transactional",
                sender="courses",
            )

    delivery.refresh_from_db()
    delivery.job.refresh_from_db()
    assert delivery.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert delivery.external_message_id in transport.messages
    assert delivery.job.status == JobIntent.Status.SUCCEEDED
    payload = transport.calls[0][2]["json"]
    assert payload["email"] == "person@example.com"
    assert payload["context"] == {"event_name": "Test event"}
    assert payload["template_version"] == 1
    assert payload["from_email"] == "courses"


@pytest.mark.django_db(transaction=True)
def test_relay_suppression_is_terminal_without_retry(relay_settings):
    transport = FakeRelay()
    transport.suppress_next("hard_bounce")
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        with transaction.atomic():
            delivery = send("welcome", "person@example.com", {}, "welcome:suppressed")

    delivery.refresh_from_db()
    delivery.job.refresh_from_db()
    assert delivery.state == EmailDelivery.State.SUPPRESSED
    assert delivery.reason_code == "hard_bounce"
    assert delivery.job.status == JobIntent.Status.SUCCEEDED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("failure", "state", "job_status"),
    [
        (requests.ConnectionError("unavailable"), "retryable", "failed"),
        (requests.Timeout("unknown acknowledgement"), "ambiguous", "dead"),
    ],
)
def test_transport_failure_classification(relay_settings, failure, state, job_status):
    transport = FakeRelay()
    transport.next_response = failure
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        with transaction.atomic():
            delivery = send("welcome", "person@example.com", {}, f"welcome:{state}")

    delivery.refresh_from_db()
    delivery.job.refresh_from_db()
    assert delivery.state == state
    assert delivery.job.status == job_status


def test_client_rejects_malformed_success_without_exposing_payload():
    transport = FakeRelay()
    transport.next_response = FakeResponse(202, {"message": {"id": "bad"}})
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    delivery = EmailDelivery(
        idempotency_key="welcome:bad",
        purpose="welcome",
        template_key="welcome",
        recipient_email="person@example.com",
        context_hash="0" * 64,
    )
    with pytest.raises(RelayMailError, match="malformed_send_response") as raised:
        client.send(delivery)
    assert "person@example.com" not in str(raised.value)


def test_client_rejects_a_different_version_than_the_pinned_delivery():
    transport = FakeRelay()
    transport.next_response = FakeResponse(
        202,
        {
            "message": {
                "id": "relay-message-1",
                "status": "queued",
                "template_key": "welcome",
                "template_version": 2,
                "idempotency_key": "welcome:pinned",
            },
            "idempotent_replay": False,
        },
    )
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    delivery = EmailDelivery(
        idempotency_key="welcome:pinned",
        purpose="welcome",
        template_key="welcome",
        template_version=1,
        recipient_email="person@example.com",
        context_hash="0" * 64,
    )

    with pytest.raises(RelayMailError, match="malformed_send_response"):
        client.send(delivery)


def _client_with_published_template():
    transport = FakeRelay()
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    client.put_template(
        "welcome",
        {
            "name": "Welcome",
            "subject": "Hello {{ name }}",
            "body": "Hello {{ name }}",
            "required_context": ["name"],
        },
    )
    client.publish_template("welcome")
    transport.calls.clear()
    return client, transport


@pytest.mark.django_db
def test_relay_recorder_and_accepted_state_commit_atomically(relay_settings, settings):
    client, transport = _client_with_published_template()
    delivery = EmailDelivery.objects.create(
        idempotency_key="welcome:recorder",
        purpose="welcome",
        template_key="welcome",
        template_version=1,
        recipient_email="person@example.com",
        context_hash="0" * 64,
    )

    def failing_recorder(recorded_delivery, rendered, result):
        EmailDelivery.objects.filter(pk=recorded_delivery.pk).update(sender_id="audit-written")
        assert recorded_delivery.state == EmailDelivery.State.PROVIDER_ACCEPTED
        assert rendered.subject == "Hello Ada"
        assert result.message_id in transport.messages
        raise RuntimeError("audit unavailable")

    settings.COMMUNITY_BASE["MAIL_SEND_RECORDER"] = failing_recorder
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        with pytest.raises(RuntimeError, match="audit unavailable"):
            relay_backend.deliver(delivery, {"name": "Ada"})

    delivery.refresh_from_db()
    assert delivery.state == EmailDelivery.State.PENDING
    assert delivery.sender_id == ""
    assert delivery.external_message_id == ""
    assert len(transport.messages) == 1

    recorded = []

    def successful_recorder(recorded_delivery, rendered, result):
        EmailDelivery.objects.filter(pk=recorded_delivery.pk).update(sender_id="audit-written")
        recorded.append(
            (
                recorded_delivery.state,
                EmailDelivery.objects.get(pk=recorded_delivery.pk).state,
                rendered.subject,
                result.idempotent_replay,
            )
        )

    settings.COMMUNITY_BASE["MAIL_SEND_RECORDER"] = successful_recorder
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        relay_backend.deliver(delivery, {"name": "Ada"})

    delivery.refresh_from_db()
    assert delivery.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert delivery.sender_id == "audit-written"
    assert len(transport.messages) == 1
    assert recorded == [
        (
            EmailDelivery.State.PROVIDER_ACCEPTED,
            EmailDelivery.State.PROVIDER_ACCEPTED,
            "Hello Ada",
            True,
        )
    ]
    paths = [request.url.removeprefix(client.base_url) for request in transport.calls]
    assert paths == [
        "/api/transactional/templates/welcome/preview",
        "/api/transactional/send",
        "/api/transactional/templates/welcome/preview",
        "/api/transactional/send",
    ]


@pytest.mark.django_db
def test_recorder_preview_failure_happens_before_send(relay_settings, settings):
    client, transport = _client_with_published_template()
    delivery = EmailDelivery.objects.create(
        idempotency_key="welcome:preview-failure",
        purpose="welcome",
        template_key="welcome",
        template_version=1,
        recipient_email="person@example.com",
        context_hash="0" * 64,
    )
    settings.COMMUNITY_BASE["MAIL_SEND_RECORDER"] = lambda *_args: None
    transport.next_response = requests.Timeout("preview unavailable")

    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        with pytest.raises(RetryableJobError, match="relay_mail_unavailable"):
            relay_backend.deliver(delivery, {"name": "Ada"})

    delivery.refresh_from_db()
    assert delivery.state == EmailDelivery.State.RETRYABLE
    assert transport.messages == {}


EDGE_BLOCK_PAGE = ValueError("<html><body>403 ERROR. Request blocked.</body></html>")


def _send_through(transport, key):
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        with transaction.atomic():
            delivery = send("welcome", "person@example.com", {}, key)
    delivery.refresh_from_db()
    delivery.job.refresh_from_db()
    return delivery, client


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("label", "response"),
    [
        # What stands in front of Relay answered, not Relay.
        ("edge-403-page", FakeResponse(403, EDGE_BLOCK_PAGE)),
        ("edge-403-text", FakeResponse(403, "Forbidden")),
        ("edge-400-page", FakeResponse(400, EDGE_BLOCK_PAGE)),
        ("edge-202-challenge", FakeResponse(202, EDGE_BLOCK_PAGE)),
        ("rate-limit-json", FakeResponse(429, {"error": {"code": "rate_limited"}})),
        ("rate-limit-page", FakeResponse(429, EDGE_BLOCK_PAGE)),
        ("relay-500", FakeResponse(500, {"error": {"code": "server_error"}})),
        ("gateway-502-page", FakeResponse(502, EDGE_BLOCK_PAGE)),
        ("gateway-503-page", FakeResponse(503, EDGE_BLOCK_PAGE)),
        ("connection", requests.ConnectionError("refused")),
    ],
)
def test_an_answer_that_is_not_relays_refusal_is_retried(relay_settings, label, response):
    transport = FakeRelay()
    transport.next_response = response

    delivery, _client = _send_through(transport, f"welcome:{label}")

    assert delivery.state == EmailDelivery.State.RETRYABLE
    assert delivery.job.status == JobIntent.Status.FAILED
    assert delivery.job.last_error == "relay_mail_unavailable"
    assert delivery.job.available_at > delivery.job.created_at


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("label", "status", "document"),
    [
        ("validation", 400, {"error": {"code": "validation_error", "fields": {"email": "x"}}}),
        ("forbidden", 403, {"error": {"code": "forbidden"}}),
        ("not-found", 404, {"error": {"code": "not_found"}}),
        ("conflict", 409, {"error": {"code": "idempotency_conflict"}}),
        ("unprocessable", 422, {"error": {"code": "validation_error"}}),
    ],
)
def test_relays_own_json_refusal_stays_permanent(relay_settings, label, status, document):
    transport = FakeRelay()
    transport.next_response = FakeResponse(status, document)

    delivery, _client = _send_through(transport, f"welcome:{label}")

    assert delivery.state == EmailDelivery.State.DEAD
    assert delivery.reason_code == "relay_http_error"
    assert delivery.job.status == JobIntent.Status.DEAD
    assert delivery.job.last_error == "relay_mail_rejected"
    assert len(transport.calls) == 1


@pytest.mark.django_db(transaction=True)
def test_an_edge_block_that_never_lifts_ends_dead_after_the_last_attempt(relay_settings):
    from django.utils import timezone

    from community_base.jobs.runner import run_intent

    transport = FakeRelay(403)
    transport.next_response = FakeResponse(403, EDGE_BLOCK_PAGE)
    delivery, client = _send_through(transport, "welcome:edge-forever")
    job = delivery.job
    assert job.status == JobIntent.Status.FAILED

    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        for _attempt in range(job.max_attempts + 2):
            transport.next_response = FakeResponse(403, EDGE_BLOCK_PAGE)
            JobIntent.objects.filter(pk=job.pk).update(available_at=timezone.now())
            run_intent(job.pk)

    job.refresh_from_db()
    assert job.status == JobIntent.Status.DEAD
    assert job.attempts == job.max_attempts
    sends = [call for call in transport.calls if call.url.endswith("/api/transactional/send")]
    assert len(sends) == job.max_attempts


@pytest.mark.django_db(transaction=True)
def test_an_edge_block_that_lifts_delivers_on_the_next_attempt(relay_settings):
    from django.utils import timezone

    from community_base.jobs.runner import run_intent

    transport = FakeRelay()
    transport.next_response = FakeResponse(403, EDGE_BLOCK_PAGE)
    delivery, client = _send_through(transport, "welcome:edge-lifts")
    assert delivery.state == EmailDelivery.State.RETRYABLE

    JobIntent.objects.filter(pk=delivery.job.pk).update(available_at=timezone.now())
    with patch("community_base.mail.backends.relay.configured_client", return_value=client):
        assert run_intent(delivery.job.pk) == "succeeded"

    delivery.refresh_from_db()
    assert delivery.state == EmailDelivery.State.PROVIDER_ACCEPTED
    assert delivery.reason_code == ""
    assert len(transport.messages) == 1


def _held_message(status, key):
    """Relay's answer for a key it already holds, as its send endpoint writes it."""
    return FakeResponse(
        200,
        {
            "message": {
                "id": 4711,
                "email": "person@example.com",
                "status": status,
                "template_key": "welcome",
                "idempotency_key": key,
            },
            "idempotent_replay": True,
            "enqueued": False,
        },
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("status", "state", "reason_code", "job_status"),
    [
        ("queued", "provider_accepted", "", "succeeded"),
        ("sending", "provider_accepted", "", "succeeded"),
        ("sent", "provider_accepted", "", "succeeded"),
        ("duplicate_blocked", "provider_accepted", "duplicate_blocked", "succeeded"),
        ("skipped", "suppressed", "relay_suppressed", "succeeded"),
        ("bounced", "hard_bounced", "hard_bounce", "succeeded"),
        ("complained", "complained", "complaint", "succeeded"),
        ("failed", "dead", "send_failed", "dead"),
    ],
)
def test_every_relay_message_status_settles_the_delivery(
    relay_settings, status, state, reason_code, job_status
):
    key = f"welcome:held-{status}"
    transport = FakeRelay()
    transport.next_response = _held_message(status, key)

    delivery, _client = _send_through(transport, key)

    assert delivery.state == state
    assert delivery.reason_code == reason_code
    assert delivery.external_message_id == "4711"
    assert delivery.job.status == job_status


def test_the_send_vocabulary_is_relays_transactional_message_status():
    from community_base.mail.relay import MESSAGE_STATUSES, RELAY_MESSAGE_STATUSES

    # DataTalksClub/relay mailing.models.TransactionalMessageStatus.
    assert RELAY_MESSAGE_STATUSES == {
        "queued",
        "sending",
        "sent",
        "failed",
        "skipped",
        "bounced",
        "complained",
        "duplicate_blocked",
    }
    assert RELAY_MESSAGE_STATUSES <= MESSAGE_STATUSES


@pytest.mark.django_db(transaction=True)
def test_a_status_relay_does_not_have_is_still_malformed(relay_settings):
    key = "welcome:held-unknown"
    transport = FakeRelay()
    transport.next_response = _held_message("teleported", key)

    delivery, _client = _send_through(transport, key)

    assert delivery.state == EmailDelivery.State.DEAD
    assert delivery.reason_code == "malformed_send_response"


@pytest.mark.django_db
def test_the_recorder_runs_for_a_sent_replay_and_not_for_a_suppressed_one(relay_settings, settings):
    recorded = []
    settings.COMMUNITY_BASE["MAIL_SEND_RECORDER"] = lambda delivery, rendered, result: (
        recorded.append(result.status)
    )
    for status in ("sent", "skipped"):
        client, transport = _client_with_published_template()
        key = f"welcome:recorded-{status}"
        delivery = EmailDelivery.objects.create(
            idempotency_key=key,
            purpose="welcome",
            template_key="welcome",
            template_version=1,
            recipient_email="person@example.com",
            context_hash="0" * 64,
        )
        answers = iter([None, _held_message(status, key)])
        original = transport.request

        def request(method, url, *, _answers=answers, _original=original, _fake=transport, **kw):
            _fake.next_response = next(_answers)
            return _original(method, url, **kw)

        transport.request = request
        with patch("community_base.mail.backends.relay.configured_client", return_value=client):
            relay_backend.deliver(delivery, {"name": "Ada"})

    assert recorded == ["sent"]


def test_sequence_send_supplies_relay_consent_scope_and_unsubscribe_headers(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "RELAY_AUDIENCE": "site",
        "RELAY_CLIENT": "site-mail",
    }
    transport = FakeRelay()
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    delivery = EmailDelivery(
        idempotency_key="sequence:1:1",
        template_key="campaign-broadcast",
        recipient_email="person@example.com",
        category="newsletter",
        related_object_type=SequenceStep._meta.label_lower,
    )
    url = "https://site.example.com/unsubscribe/test"
    client.send(delivery, context={"unsubscribe_url": url})

    payload = transport.calls[0][2]["json"]
    assert payload["category_tag"] == "newsletter"
    assert payload["audience"] == "site"
    assert payload["client"] == "site-mail"
    assert payload["headers"] == {
        "List-Unsubscribe": f"<{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
