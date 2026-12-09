from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from community_base.events.models import Event, EventRegistration, EventSeries
from community_base.events.reminder_engine import (
    AudienceReason,
    deduplicate_audience,
    format_reminder_content,
    preview_event_reminders,
    run_reminder_cycle,
    window_for_interval,
)
from community_base.events.series_sync import reconcile_package_cohort_events


@pytest.mark.django_db
def test_series_reconciliation_is_idempotent_and_preserves_unrelated_series():
    now = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
    unrelated_series = EventSeries.objects.create(
        name="Unrelated Series", slug="unrelated-series", cadence="none"
    )
    course_event_1 = Event.objects.create(
        slug="mediagen-qa-1",
        title="MediaGen Q&A",
        start_datetime=now + timedelta(days=1),
        status="upcoming",
    )
    course_event_2 = Event.objects.create(
        slug="mediagen-workshop-2",
        title="MediaGen Workshop",
        start_datetime=now + timedelta(days=8),
        status="upcoming",
    )
    other_series_event = Event.objects.create(
        slug="other-event",
        title="Other Event",
        start_datetime=now + timedelta(days=2),
        status="upcoming",
        event_series=unrelated_series,
    )
    registration = EventRegistration.objects.create(
        event=course_event_1,
        normalized_email="learner@example.test",
        status=EventRegistration.Status.CONFIRMED,
    )

    first = reconcile_package_cohort_events(
        events=[course_event_1, course_event_2, other_series_event],
        series_name="MediaGen 2026",
        series_slug="mediagen-2026",
    )
    assert first.series_created is True
    assert first.linked_count == 2
    assert first.skipped_unrelated_count == 1

    # Re-run is completely idempotent and preserves registrations & unrelated series.
    course_event_1.refresh_from_db()
    course_event_2.refresh_from_db()
    other_series_event.refresh_from_db()
    second = reconcile_package_cohort_events(
        events=[course_event_1, course_event_2, other_series_event],
        series_name="MediaGen 2026",
        series_slug="mediagen-2026",
    )
    assert second.series_created is False
    assert second.linked_count == 0
    assert second.unchanged_count == 2
    assert second.skipped_unrelated_count == 1
    assert other_series_event.event_series_id == unrelated_series.pk
    assert EventRegistration.objects.filter(pk=registration.pk, event=course_event_1).exists()


def test_reminder_engine_windows_content_dedupe_and_dry_run():
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    w24 = window_for_interval("24h", now=now)
    w20 = window_for_interval("20m", now=now)
    assert w24 == (now + timedelta(hours=23, minutes=45), now + timedelta(hours=24, minutes=15))
    assert w20 == (now + timedelta(minutes=15), now + timedelta(minutes=30))

    title_24, body_24 = format_reminder_content("Live Q&A", "24h", "Dec 11, 12:00 UTC")
    assert title_24 == "Reminder: Live Q&A starts in 24 hours"
    assert "Dec 11, 12:00 UTC" in body_24

    title_20, body_20 = format_reminder_content("Live Q&A", "20m", "Dec 11, 12:00 UTC")
    assert title_20 == "Starting soon: Live Q&A starts in 20 minutes"

    users = {
        1: (SimpleNamespace(pk=1), "a@example.test"),
        2: (SimpleNamespace(pk=2), "b@example.test"),
    }
    members = deduplicate_audience(
        [
            (1, AudienceReason("registered")),
            (1, AudienceReason("cohort", "ML Zoomcamp")),
            (2, AudienceReason("cohort", "ML Zoomcamp")),
        ],
        resolve_member=lambda uid: users.get(uid),
    )
    assert len(members) == 2
    assert [r.source for r in members[0].reasons] == ["registered", "cohort"]

    event_24 = SimpleNamespace(
        pk=10,
        slug="qa-10",
        title="Live Q&A",
        start_datetime=now + timedelta(hours=24),
        status="upcoming",
    )

    class StubAdapter:
        def __init__(self):
            self.sent = []
            self.after_24h = []
            self.reminded = {("24h", 2)}  # user 2 already reminded

        def reconcile_pending_reminders(self, current):
            del current
            return 1, 2

        def get_candidate_events(self, interval, window_start, window_end):
            if interval == "24h" and window_start <= event_24.start_datetime <= window_end:
                return [event_24]
            return []

        def event_intervals(self, event):
            del event
            return ("24h", "20m")

        def resolve_audience(self, event):
            del event
            return members

        def recipient_key(self, member):
            return member.user.pk

        def already_reminded_keys(self, event, interval):
            del event
            return {uid for iv, uid in self.reminded if iv == interval}

        def email_skip_status(self, member):
            return None

        def format_event_datetime(self, event, member):
            del event, member
            return "Dec 11, 12:00 UTC"

        def reminder_url(self, event, member):
            del event, member
            return "/events/qa-10"

        def deliver_reminder(self, *, event, member, interval, title, body, url, send_email):
            self.sent.append((event.pk, member.user.pk, interval, title, send_email))
            self.reminded.add((interval, member.user.pk))
            return True

        def after_24h_event(self, event):
            self.after_24h.append(event.pk)

    adapter = StubAdapter()
    preview = preview_event_reminders(adapter, event_24, site_base_url="https://example.test")
    assert preview["eligible"] == 2
    assert preview["would_email"] == 2
    assert len(adapter.sent) == 0

    result = run_reminder_cycle(adapter, now=now)
    assert result.sent_24h == 1
    assert result.skipped_already_reminded == 1
    assert result.reconciled_rescheduled == 1
    assert result.skipped_cancelled == 2
    assert len(adapter.sent) == 1
    assert adapter.after_24h == [10]
