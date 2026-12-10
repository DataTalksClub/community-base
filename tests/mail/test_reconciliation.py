from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from community_base.mail.models import CallbackEvent, EmailDelivery
from community_base.mail.reconciliation import reconcile_deliveries
from community_base.mail.relay import MESSAGES_PAGE_LIMIT, RelayMailClient, RelayMailError
from community_base.testing import FakeRelay

MESSAGES_PATH = "/api/transactional/messages"


def local_delivery(key="reconcile:one"):
    return EmailDelivery.objects.create(
        idempotency_key=key,
        purpose="welcome",
        template_key="welcome",
        recipient_email="person@example.com",
        context_hash="0" * 64,
    )


def client_and_transport():
    transport = FakeRelay()
    client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
    return client, transport


def audience_at_relay(transport, count):
    """`count` messages at Relay and their local deliveries, pending."""
    EmailDelivery.objects.bulk_create(
        EmailDelivery(
            idempotency_key=f"reconcile:member-{index}",
            purpose="welcome",
            template_key="welcome",
            recipient_email=f"person{index}@example.com",
            context_hash="0" * 64,
        )
        for index in range(count)
    )
    for index in range(count):
        transport._send(
            {
                "email": f"person{index}@example.com",
                "template_key": "welcome",
                "template_version": 1,
                "idempotency_key": f"reconcile:member-{index}",
                "context": {},
            }
        )
    return sorted(
        transport.messages.values(),
        key=lambda message: (datetime.fromisoformat(message["updated_at"]), message["id"]),
    )


def message_reads(transport):
    return [
        call
        for call in transport.calls
        if call.method == "GET" and call.url.endswith(MESSAGES_PATH)
    ]


@pytest.mark.django_db
def test_reconciliation_applies_remote_delivery_and_is_idempotent():
    delivery = local_delivery()
    client, transport = client_and_transport()
    response = transport._send(
        {
            "email": delivery.recipient_email,
            "template_key": delivery.template_key,
            "template_version": 3,
            "idempotency_key": delivery.idempotency_key,
            "context": {},
        }
    )
    message = response.document["message"]
    transport.messages[message["id"]]["status"] = "delivered"

    first = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client)
    second = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client)

    delivery.refresh_from_db()
    assert (first.received, first.matched, first.changed, first.missing) == (1, 1, 1, 0)
    # A short last page means Relay had nothing more for the window.
    assert first.exhausted is True
    assert first.through == parse_datetime(transport.messages[message["id"]]["updated_at"])
    assert second.changed == 0
    assert second.exhausted is True
    assert delivery.state == EmailDelivery.State.DELIVERED
    assert delivery.external_message_id == message["id"]
    assert delivery.template_version == 3


@pytest.mark.django_db
def test_reconciliation_counts_remote_message_missing_locally():
    client, transport = client_and_transport()
    transport._send(
        {
            "email": "person@example.com",
            "template_key": "welcome",
            "template_version": 1,
            "idempotency_key": "missing:local",
            "context": {},
        }
    )
    result = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client)
    assert result.missing == 1
    assert result.matched == 0


@pytest.mark.django_db
def test_reconciliation_rejects_message_identity_conflict():
    delivery = local_delivery()
    delivery.external_message_id = "different-message"
    delivery.save(update_fields=("external_message_id",))
    client, transport = client_and_transport()
    transport._send(
        {
            "email": delivery.recipient_email,
            "template_key": delivery.template_key,
            "template_version": 1,
            "idempotency_key": delivery.idempotency_key,
            "context": {},
        }
    )
    with pytest.raises(RelayMailError, match="message_delivery_conflict"):
        reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client)


@pytest.mark.django_db
def test_a_window_longer_than_one_relay_page_is_read_to_its_end():
    # Relay caps an answer at 1000 rows and has no cursor. An audience bigger
    # than that used to lose everything past the first page.
    client, transport = client_and_transport()
    count = MESSAGES_PAGE_LIMIT * 2 + 50
    messages = audience_at_relay(transport, count)
    assert len(messages) == count

    result = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client)

    assert (result.received, result.matched, result.changed, result.missing) == (
        count + 2,
        count,
        count,
        0,
    )
    # Two rows are received twice: the filter includes `since`, so the row each
    # page ends on opens the next one.
    assert result.exhausted is True
    assert result.through == datetime.fromisoformat(messages[-1]["updated_at"])
    reads = message_reads(transport)
    assert len(reads) == 3
    for read in reads:
        assert read.kwargs["headers"]["Authorization"] == "Bearer relay-test-key"
    # Each next request starts where the page before it ended, in Relay's clock.
    second_page = messages[MESSAGES_PAGE_LIMIT - 1 : 2 * MESSAGES_PAGE_LIMIT - 1]
    assert parse_datetime(reads[1].params["since"]) == datetime.fromisoformat(
        messages[MESSAGES_PAGE_LIMIT - 1]["updated_at"]
    )
    assert parse_datetime(reads[2].params["since"]) == datetime.fromisoformat(
        second_page[-1]["updated_at"]
    )
    assert EmailDelivery.objects.filter(state=EmailDelivery.State.QUEUED).count() == count
    assert CallbackEvent.objects.count() == count


@pytest.mark.django_db
def test_a_read_that_reaches_its_page_budget_reports_where_to_read_on():
    client, transport = client_and_transport()
    count = MESSAGES_PAGE_LIMIT + 50
    messages = audience_at_relay(transport, count)

    first = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client, max_pages=1)
    assert (first.matched, first.exhausted) == (MESSAGES_PAGE_LIMIT, False)
    assert first.through == datetime.fromisoformat(messages[MESSAGES_PAGE_LIMIT - 1]["updated_at"])

    rest = reconcile_deliveries(first.through, client=client)

    # Relay's filter includes the cursor, so the row it names is read once more.
    assert (rest.received, rest.matched, rest.exhausted) == (51, 51, True)
    assert len(message_reads(transport)) == 2
    assert EmailDelivery.objects.filter(state=EmailDelivery.State.QUEUED).count() == count


@pytest.mark.django_db
def test_a_read_that_reaches_its_time_budget_stops_after_one_page():
    client, transport = client_and_transport()
    audience_at_relay(transport, MESSAGES_PAGE_LIMIT + 50)

    # No time left after the first page, which is always read.
    result = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client, max_seconds=0)

    assert (result.matched, result.exhausted) == (MESSAGES_PAGE_LIMIT, False)
    assert len(message_reads(transport)) == 1


@pytest.mark.django_db
def test_a_window_exactly_one_page_long_is_read_to_its_end():
    client, transport = client_and_transport()
    audience_at_relay(transport, MESSAGES_PAGE_LIMIT)

    result = reconcile_deliveries(timezone.now() - timedelta(hours=1), client=client)

    assert (result.matched, result.exhausted) == (MESSAGES_PAGE_LIMIT, True)
    # The full page cannot say whether more follows, so Relay is asked once more.
    assert len(message_reads(transport)) == 2


@pytest.mark.django_db
def test_rereading_what_relay_already_reported_writes_nothing():
    client, transport = client_and_transport()
    messages = audience_at_relay(transport, 3)
    since = timezone.now() - timedelta(hours=1)
    reconcile_deliveries(since, client=client)
    events = CallbackEvent.objects.count()

    again = reconcile_deliveries(since, client=client)

    assert (again.received, again.matched, again.changed) == (3, 3, 0)
    assert CallbackEvent.objects.count() == events
    assert result_states(messages) == [EmailDelivery.State.QUEUED] * 3


@pytest.mark.django_db
def test_messages_relay_did_not_update_inside_the_window_are_not_read():
    client, transport = client_and_transport()
    messages = audience_at_relay(transport, 3)
    newest = datetime.fromisoformat(messages[-1]["updated_at"])

    result = reconcile_deliveries(newest, client=client)

    assert (result.received, result.matched) == (1, 1)
    assert result_states(messages) == [EmailDelivery.State.PENDING] * 2 + [
        EmailDelivery.State.QUEUED
    ]


def result_states(messages):
    states = []
    for message in messages:
        delivery = EmailDelivery.objects.get(idempotency_key=message["client_reference"])
        states.append(delivery.state)
    return states
