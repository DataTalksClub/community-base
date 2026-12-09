"""Regression guard: an announcement audience reaches Relay as one immutable batch.

Each test here fails on the per-recipient delivery loop this feature first
shipped with, which queued one transactional mail job per recipient, resolved
the audience again at delivery time, and marked recipients Sent before Relay
had answered. Every test opens on facts that predate this guard (Relay request
paths, job rows, recipient rows, the stored announcement), so a reintroduced
loop fails an assertion rather than an import.
"""

from __future__ import annotations

import hashlib
import re

import pytest
import requests
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from community_base.mail import announcements
from community_base.mail.announcements import (
    AnnouncementRecipient,
    AudienceOption,
    ResolvedAudience,
    queue_service_announcement,
    save_announcement_draft,
)
from community_base.mail.backends import relay as relay_backend
from community_base.mail.models import (
    EmailDelivery,
    ServiceAnnouncement,
    ServiceAnnouncementRecipient,
)
from community_base.mail.relay import BATCH_SEND_PATH, RelayMailClient
from community_base.testing import FakeRelay, signed_relay_request

User = get_user_model()
BASE_URL = "https://relay.example.com"
SINGLE_SEND_PATH = "/api/transactional/send"
SUBMISSION_HANDLER = "cb_mail.send_service_announcement"
SECRET = "guard-webhook-secret"

AUDIENCE = (
    "alice@example.test",
    "suppressed@example.test",  # suppressed by the recipient's own preference
    "bob@example.test",
    "carol@example.test",  # suppressed by Relay: a hard bounce on file
    "dave@example.test",
)
RELAY_SKIPPED = {"carol@example.test": "hard_bounce"}
SUBMITTED = ("alice@example.test", "bob@example.test", "carol@example.test", "dave@example.test")
HELD_BY_RELAY = ("alice@example.test", "bob@example.test", "dave@example.test")
PENDING = ServiceAnnouncementRecipient.Status.PENDING
SENT = ServiceAnnouncementRecipient.Status.SENT
SUPPRESSED = ServiceAnnouncementRecipient.Status.SUPPRESSED
QUEUED = ServiceAnnouncement.Status.QUEUED

RELAY_FLOW = {
    "MAIL_BACKEND": "relay",
    "JOBS_BACKEND": "sync",
    "RELAY_BASE_URL": BASE_URL,
    "RELAY_API_KEY": "relay-test-key",
    "RELAY_AUDIENCE": "datatalksclub",
    "RELAY_CLIENT": "dtc-website",
    "RELAY_WEBHOOK_SECRET": SECRET,
    "MAIL_PREFERENCE_RESOLVER": lambda *, to, **_: (
        "suppressed_bounce" if to == "suppressed@example.test" else None
    ),
}


class AudienceAdapter:
    """An event audience the test can change after the announcement is queued."""

    def __init__(self):
        self.members = dict.fromkeys(AUDIENCE)
        self.resolutions = 0

    def resolve_audience(self, scope_type, scope_id, audience_mode=None):
        self.resolutions += 1
        recipients = tuple(
            AnnouncementRecipient(email=email, context={"first_name": email.partition("@")[0]})
            for email in self.members
        )
        return ResolvedAudience(
            scope_type=scope_type,
            scope_id=str(scope_id),
            scope_label=f"Event #{scope_id}",
            audience_mode=audience_mode or "confirmed",
            audience_label="Confirmed registrants",
            options=(AudienceOption("confirmed", "Confirmed registrants", len(recipients)),),
            recipients=recipients,
            back_url="/studio/",
            back_label="Back to Studio",
            mail_purpose="service_announcement",
            mail_category="events",
        )


@pytest.fixture
def relay(monkeypatch, settings):
    """Relay settings with a recorded transport; yields the transport."""
    transport = FakeRelay()
    for email, reason in RELAY_SKIPPED.items():
        transport.batch_suppressed[email] = reason
    client = RelayMailClient(BASE_URL, "relay-test-key", transport=transport)
    monkeypatch.setattr(relay_backend, "configured_client", lambda: client)
    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, **RELAY_FLOW}
    return transport


@pytest.fixture
def adapter(monkeypatch, settings):
    audience = AudienceAdapter()
    monkeypatch.setitem(settings.COMMUNITY_BASE, "SERVICE_ANNOUNCEMENT_ADAPTER", audience)
    return audience


@pytest.fixture
def parked_jobs(monkeypatch):
    """Record jobs without running them, as a deployed site's worker would."""
    from community_base.jobs.backends import sync

    monkeypatch.setattr(sync, "submit", lambda intent_id: "parked")


def _draft():
    return save_announcement_draft(
        scope_type="event",
        scope_id=42,
        scope_label="Event 42",
        audience_mode="confirmed",
        subject="Room changed",
        body="New room link inside.",
    )


def _queue():
    announcement, queued = queue_service_announcement(_draft().pk)
    assert queued is True
    return ServiceAnnouncement.objects.select_related("submission_job").get(pk=announcement.pk)


def _submission_job():
    return JobIntent.objects.get(handler=SUBMISSION_HANDLER)


def _member_key(email):
    return hashlib.sha256(email.encode("utf-8")).hexdigest()[:24]


def _paths(transport):
    return [call[1].removeprefix(BASE_URL) for call in transport.calls]


def _summary(announcement):
    return announcements.summarize_announcements([announcement])[announcement.pk]


def _shown(html, testid):
    found = re.search(rf'data-testid="{testid}">([^<]*)<', html)
    assert found, f"{testid} is not on the page"
    return found.group(1).strip()


def _queued_at_relay(transport):
    return sum(1 for message in transport.messages.values() if message["status"] == "queued")


def _status_by_email(announcement):
    rows = announcement.recipients.values_list("recipient_email", "status", "reason_code")
    return {email: (status, reason) for email, status, reason in rows}


def _staff_client(client):
    staff = User.objects.create_user(email="staff@example.test", password="pw", is_staff=True)
    client.force_login(staff)
    return client


def _detail_url(announcement):
    return reverse(
        "community_base_mail_announcement_detail", kwargs={"announcement_id": announcement.pk}
    )


@pytest.mark.django_db(transaction=True)
def test_guard_one_audience_is_one_relay_request(relay, adapter):
    _queue()

    assert SINGLE_SEND_PATH not in _paths(relay)
    assert _paths(relay) == [BATCH_SEND_PATH]
    # Five recipients, one durable delivery each, and no delivery job per recipient.
    assert EmailDelivery.objects.count() == 5
    assert set(JobIntent.objects.values_list("handler", flat=True)) == {SUBMISSION_HANDLER}
    assert JobIntent.objects.count() == 1
    # The recipient the site's preference resolver suppressed never reached Relay.
    assert [member["email"] for member in relay.batches[0]["members"]] == list(SUBMITTED)
    # Relay holds three queued messages and one it skipped; none is a duplicate.
    assert (_queued_at_relay(relay), len(relay.messages)) == (3, 4)


@pytest.mark.django_db(transaction=True)
def test_guard_counts_are_relay_answer_counts(relay, adapter):
    announcement = _queue()

    # Relay's own verdicts, per recipient, as the recipient rows record them.
    assert _status_by_email(announcement) == {
        "alice@example.test": (SENT, ""),
        "suppressed@example.test": (SUPPRESSED, "suppressed_bounce"),
        "bob@example.test": (SENT, ""),
        "carol@example.test": (SUPPRESSED, "hard_bounce"),
        "dave@example.test": (SENT, ""),
    }
    stored = ServiceAnnouncement.objects.get(pk=announcement.pk)
    assert (stored.sent_count, stored.suppressed_count, stored.failed_count) == (3, 2, 0)
    assert stored.status == ServiceAnnouncement.Status.SENT
    assert stored.relay_submitted_at is not None

    summary = _summary(announcement)
    assert (summary.recipient_count, summary.sent_count) == (5, 3)
    assert (summary.suppressed_count, summary.failed_count, summary.pending_count) == (2, 0, 0)
    assert summary.delivered_count == 0
    shown = {
        row.recipient_email: announcements.recipient_delivery_status(row)
        for row in announcement.recipients.select_related("delivery")
    }
    assert shown["suppressed@example.test"] == ("suppressed", "Suppressed", "suppressed_bounce")
    assert shown["carol@example.test"] == ("suppressed", "Suppressed", "hard_bounce")
    for email in HELD_BY_RELAY:
        # Held at Relay is not yet Sent: Relay has not said it was.
        assert shown[email] == ("queued", "Queued at Relay", "")


@pytest.mark.django_db(transaction=True)
def test_guard_nothing_is_reported_as_sent_before_relay_answers(
    relay, adapter, parked_jobs, client
):
    announcement = _queue()

    def nothing_read_as_sent() -> None:
        assert not ServiceAnnouncementRecipient.objects.filter(status=SENT).exists()
        stored = ServiceAnnouncement.objects.get(pk=announcement.pk)
        assert (stored.sent_count, stored.status) == (0, QUEUED)

    # Queued locally: no Relay contact, so nothing may read as sent.
    assert relay.calls == []
    nothing_read_as_sent()

    # The submission runs while Relay cannot be reached. It must not report
    # recipients as sent on the strength of having queued them locally.
    relay.next_response = requests.ConnectionError("relay is down")
    run_intent(_submission_job().pk, worker_id="guard")
    assert relay.batches == []
    nothing_read_as_sent()
    # and the submission is still to be made, not reported as done
    assert _submission_job().status == JobIntent.Status.FAILED
    assert set(EmailDelivery.objects.values_list("state", flat=True).distinct()) == {
        EmailDelivery.State.PENDING,
        EmailDelivery.State.SUPPRESSED,
    }

    staff = _staff_client(client)
    page = staff.get(_detail_url(announcement))
    assert page.status_code == 200
    assert _shown(page.content.decode(), "announcement-count-sent") == "0"
    assert "Waiting for Relay to accept the batch" in page.content.decode()


@pytest.mark.django_db(transaction=True)
def test_guard_the_audience_is_frozen_when_queued(relay, adapter, parked_jobs):
    announcement = _queue()
    resolutions_at_queue = adapter.resolutions

    # Registrations change before the submission runs.
    adapter.members.pop("alice@example.test")
    adapter.members["late@example.test"] = None
    assert run_intent(_submission_job().pk, worker_id="guard") == "succeeded"

    # The audience is the one that was queued, not the one that exists now.
    assert adapter.resolutions == resolutions_at_queue
    assert not EmailDelivery.objects.filter(recipient_email="late@example.test").exists()
    assert EmailDelivery.objects.filter(recipient_email="alice@example.test").exists()
    assert announcement.recipients.count() == 5
    assert [member["email"] for member in relay.batches[0]["members"]] == list(SUBMITTED)


@pytest.mark.django_db(transaction=True)
def test_guard_member_keys_are_stable_so_a_retry_is_a_replay(relay, adapter, parked_jobs):
    announcement = _queue()
    run_intent(_submission_job().pk, worker_id="guard")

    assert _paths(relay) == [BATCH_SEND_PATH]
    first = relay.batches[0]
    assert (_queued_at_relay(relay), len(relay.messages)) == (3, 4)

    # The answer never reached us: nothing Relay settled is settled locally
    # either, so every member it answered for is pending when the job runs
    # again. The consent suppression from queue time stays.
    EmailDelivery.objects.filter(state=EmailDelivery.State.QUEUED).update(
        state=EmailDelivery.State.PENDING
    )
    skipped_by_relay = EmailDelivery.objects.filter(
        state=EmailDelivery.State.SUPPRESSED, reason_code="hard_bounce"
    )
    skipped_by_relay.update(state=EmailDelivery.State.PENDING, reason_code="")
    ServiceAnnouncementRecipient.objects.exclude(status=SUPPRESSED).update(status=PENDING)
    # A finished job is not claimed again, so stage it as a worker retry would.
    JobIntent.objects.filter(handler=SUBMISSION_HANDLER).update(
        status=JobIntent.Status.FAILED, attempts=1
    )
    assert run_intent(_submission_job().pk, worker_id="guard") == "succeeded"

    # The same batch under the same keys: answered as a replay, sent twice to nobody.
    assert relay.batches[1] == first
    assert [call.kwargs["json"]["idempotency_key"] for call in relay.calls] == [
        f"sa:{announcement.pk}"
    ] * 2
    assert [item["source_object_key"] for item in first["members"]] == [
        _member_key(email) for email in SUBMITTED
    ]
    assert (_queued_at_relay(relay), len(relay.messages)) == (3, 4)
    assert set(EmailDelivery.objects.values_list("idempotency_key", flat=True)) == {
        f"sa:{announcement.pk}:{_member_key(email)}" for email in AUDIENCE
    }
    assert all(
        "@" not in key for key in EmailDelivery.objects.values_list("idempotency_key", flat=True)
    )


@pytest.mark.django_db(transaction=True)
def test_guard_studio_shows_what_relay_reports_since(relay, adapter, client):
    announcement = _queue()
    staff = _staff_client(client)
    before = ServiceAnnouncement.objects.get(pk=announcement.pk).updated_at

    # Relay reports one delivery, naming the message it gave alice. Nothing in
    # the package writes the announcement.
    alice = EmailDelivery.objects.get(recipient_email="alice@example.test")
    callback = signed_relay_request(
        {
            "event_id": "guard:delivered:alice",
            "event_type": "delivery.delivered",
            "message_id": alice.external_message_id or "relay-message-alice",
            "client_reference": f"sa:{announcement.pk}:{_member_key('alice@example.test')}",
            "timestamp": timezone.now().isoformat(),
        },
        SECRET,
    )
    assert callback.post(staff, "/internal/mail/callback").status_code == 200
    page = staff.get(_detail_url(announcement))

    html = page.content.decode()
    # The page says Relay delivered one, which the stored row alone cannot know.
    assert re.search(r"Delivered", html), "the page does not show what Relay delivered"
    assert _shown(html, "announcement-count-delivered") == "1"
    assert _shown(html, "announcement-count-sent") == "3"
    assert "Relay accepted the whole audience as one batch" in html
    assert ServiceAnnouncement.objects.get(pk=announcement.pk).updated_at == before
    listing = staff.get(reverse("community_base_mail_announcements"))
    assert b'<span data-testid="announcement-list-sent">3/5</span>' in listing.content


@pytest.mark.django_db(transaction=True)
def test_guard_a_recipient_the_resolver_cannot_classify_queues_nothing(relay, adapter, settings):
    def refusing_resolver(*, purpose, **_):
        raise announcements.MailError("unknown mail purpose")

    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "MAIL_PREFERENCE_RESOLVER": refusing_resolver,
    }
    draft = _draft()

    with pytest.raises(announcements.AnnouncementError, match="could not be prepared"):
        queue_service_announcement(draft.pk)

    assert ServiceAnnouncementRecipient.objects.count() == 0
    assert EmailDelivery.objects.count() == 0
    assert JobIntent.objects.count() == 0
    assert relay.calls == []
    draft.refresh_from_db()
    assert draft.status == ServiceAnnouncement.Status.DRAFT


@pytest.mark.django_db(transaction=True)
def test_guard_queueing_locks_the_announcement_row_alone(relay, adapter, monkeypatch):
    # Queueing reads the submission job in the query that locks the
    # announcement. That relation is nullable, and PostgreSQL rejects a row
    # lock that reaches the nullable side of an outer join, so a deployed site
    # could not queue anything. SQLite, the test engine, ignores row locks and
    # cannot fail here, so the guard reads the lock the query asks for.
    locks = []
    select_for_update = ServiceAnnouncement.objects.select_for_update

    def recording(*args, **kwargs):
        locks.append(kwargs)
        return select_for_update(*args, **kwargs)

    monkeypatch.setattr(ServiceAnnouncement.objects, "select_for_update", recording)
    draft = _draft()

    announcement, was_queued = queue_service_announcement(draft.pk)

    assert was_queued is True
    assert announcement.submission_job_id == _submission_job().pk
    assert locks == [{"of": ("self",)}]
