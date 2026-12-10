from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from community_base.mail.announcements import (
    AnnouncementRecipient,
    AudienceOption,
    ResolvedAudience,
    deliver_service_announcement,
    get_announcement_adapter,
    preview_announcement,
    queue_service_announcement,
    save_announcement_draft,
)
from community_base.mail.models import (
    EmailDelivery,
    ServiceAnnouncement,
    ServiceAnnouncementRecipient,
)

User = get_user_model()


class FakeAnnouncementAdapter:
    def __init__(self, recipients_by_scope=None):
        self.recipients_by_scope = recipients_by_scope or {}

    def resolve_audience(self, scope_type: str, scope_id: str, audience_mode: str | None = None):
        mode = audience_mode or "confirmed"
        key = (scope_type, str(scope_id), mode)
        recipients = tuple(self.recipients_by_scope.get(key, ()))
        other_mode = "attended" if mode == "confirmed" else "confirmed"
        other_recipients = self.recipients_by_scope.get((scope_type, str(scope_id), other_mode), ())
        confirmed_count = len(recipients) if mode == "confirmed" else len(other_recipients)
        attended_count = len(recipients) if mode == "attended" else len(other_recipients)
        return ResolvedAudience(
            scope_type=scope_type,
            scope_id=str(scope_id),
            scope_label=f"Scope {scope_type} #{scope_id}",
            audience_mode=mode,
            audience_label="Confirmed registrants" if mode == "confirmed" else "Attended",
            options=(
                AudienceOption("confirmed", "Confirmed registrants", confirmed_count),
                AudienceOption("attended", "Attended", attended_count),
            ),
            recipients=recipients,
            back_url="/studio/",
            back_label="Back to Studio",
            mail_purpose="service_announcement",
            mail_category="events",
        )


def _adapter_factory():
    return FakeAnnouncementAdapter(
        {
            ("event", "42", "confirmed"): (
                AnnouncementRecipient(email="alice@example.test"),
                AnnouncementRecipient(email="suppressed@example.test"),
            ),
            ("event", "99", "confirmed"): (AnnouncementRecipient(email="other@example.test"),),
        }
    )


def _suppress_resolver(*, purpose, category, to, user):
    del purpose, category, user
    if to == "suppressed@example.test":
        return "suppressed_bounce"
    return True


def test_a_dotted_path_naming_an_adapter_class_is_instantiated(settings):
    # A site configures the adapter as a dotted path. A class already carries
    # an unbound resolve_audience, so only recognizing the class itself tells
    # it apart from a configured instance; returning the class would call the
    # method without an adapter.
    settings.COMMUNITY_BASE["SERVICE_ANNOUNCEMENT_ADAPTER"] = (
        "tests.mail.test_service_announcements.FakeAnnouncementAdapter"
    )

    adapter = get_announcement_adapter()

    assert isinstance(adapter, FakeAnnouncementAdapter)
    assert adapter.resolve_audience("event", "42").recipients == ()


def test_a_dotted_path_naming_an_adapter_factory_is_called(settings):
    settings.COMMUNITY_BASE["SERVICE_ANNOUNCEMENT_ADAPTER"] = (
        "tests.mail.test_service_announcements._adapter_factory"
    )

    adapter = get_announcement_adapter()

    assert isinstance(adapter, FakeAnnouncementAdapter)
    assert [
        recipient.email for recipient in adapter.resolve_audience("event", "42").recipients
    ] == ["alice@example.test", "suppressed@example.test"]


@pytest.mark.django_db
def test_preview_renders_markdown_without_writing_or_sending():
    adapter = _adapter_factory()
    preview = preview_announcement(
        scope_type="event",
        scope_id="42",
        audience_mode="confirmed",
        subject="Session update",
        body="Join **now** at [link](https://example.test).",
        adapter=adapter,
    )
    assert preview["recipient_count"] == 2
    assert "<strong>now</strong>" in preview["body_html"]
    assert ServiceAnnouncement.objects.count() == 0
    assert EmailDelivery.objects.count() == 0


@pytest.mark.django_db(transaction=True)
@override_settings(
    COMMUNITY_BASE={
        "MAIL_BACKEND": "memory",
        "JOBS_BACKEND": "sync",
        "MAIL_PREFERENCE_RESOLVER": _suppress_resolver,
        "SERVICE_ANNOUNCEMENT_ADAPTER": _adapter_factory,
    }
)
def test_queue_and_deliver_dedupes_and_handles_suppression():
    draft = save_announcement_draft(
        scope_type="event",
        scope_id="42",
        scope_label="Event 42",
        audience_mode="confirmed",
        subject="Room changed",
        body="New room link inside.",
    )
    queued, was_queued = queue_service_announcement(draft.pk)
    assert was_queued is True

    # Re-queueing must be a no-op (no duplicate sends on retry).
    queued_again, was_queued_again = queue_service_announcement(draft.pk)
    assert was_queued_again is False
    assert queued_again.pk == queued.pk

    # Re-running delivery must not duplicate EmailDelivery rows.
    deliver_service_announcement(draft.pk)
    refreshed = ServiceAnnouncement.objects.get(pk=draft.pk)
    # The memory backend, like Relay's answer, only holds the message. Nothing
    # reports a send, so the announcement stays queued and nothing is sent.
    assert refreshed.status == ServiceAnnouncement.Status.QUEUED
    assert refreshed.completed_at is None
    assert refreshed.recipient_count == 2
    assert refreshed.sent_count == 0
    assert refreshed.suppressed_count == 1
    assert refreshed.failed_count == 0
    assert EmailDelivery.objects.count() == 2
    assert (
        ServiceAnnouncementRecipient.objects.filter(
            announcement=refreshed, status=ServiceAnnouncementRecipient.Status.SUPPRESSED
        ).count()
        == 1
    )
    assert not ServiceAnnouncementRecipient.objects.filter(
        announcement=refreshed, status=ServiceAnnouncementRecipient.Status.SENT
    ).exists()
    # Scope 99 recipient was never touched.
    assert not EmailDelivery.objects.filter(recipient_email="other@example.test").exists()


@pytest.mark.django_db(transaction=True)
@override_settings(
    COMMUNITY_BASE={
        "MAIL_BACKEND": "memory",
        "JOBS_BACKEND": "sync",
        "MAIL_PREFERENCE_RESOLVER": _suppress_resolver,
        "SERVICE_ANNOUNCEMENT_ADAPTER": _adapter_factory,
    }
)
def test_studio_views_compose_preview_and_detail(client):
    staff = User.objects.create_user(email="staff@example.test", password="pw", is_staff=True)
    client.force_login(staff)

    compose_url = reverse(
        "community_base_mail_announcement_compose",
        kwargs={"scope_type": "event", "scope_id": "42"},
    )
    get_resp = client.get(compose_url)
    assert get_resp.status_code == 200
    assert b"Scope event #42" in get_resp.content

    preview_resp = client.post(
        compose_url,
        {
            "audience_mode": "confirmed",
            "subject": "Reminder note",
            "body": "Please check **slides**.",
            "action": "preview",
        },
    )
    assert preview_resp.status_code == 200
    assert b"Preview before sending" in preview_resp.content
    assert ServiceAnnouncement.objects.count() == 0

    send_resp = client.post(
        compose_url,
        {
            "audience_mode": "confirmed",
            "subject": "Reminder note",
            "body": "Please check **slides**.",
            "action": "send",
        },
    )
    assert send_resp.status_code == 302
    announcement = ServiceAnnouncement.objects.get()
    detail_resp = client.get(
        reverse(
            "community_base_mail_announcement_detail",
            kwargs={"announcement_id": announcement.pk},
        )
    )
    assert detail_resp.status_code == 200
    assert b"a***@example.test" in detail_resp.content
    assert b"s***@example.test" in detail_resp.content
