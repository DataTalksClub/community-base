from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from community_base.events.models import Event, EventRegistration, EventReminder
from community_base.events.reminder_engine import parse_interval
from community_base.events.reminder_planning import (
    plan_due_reminders,
    reconcile_pending_reminders,
)


class Adapter:
    def event_is_active(self, event, now):
        return event.status == "upcoming" and event.start_datetime > now

    def planning_events(self, now, horizon):
        return Event.objects.filter(status="upcoming", start_datetime__gt=now)

    def event_intervals(self, event):
        return {"24h": parse_interval("24h"), "20m": parse_interval("20m")}

    def reminder_registrations(self, event):
        return EventRegistration.objects.filter(event=event, status="confirmed")

    def registration_eligible(self, registration):
        return True


@pytest.mark.django_db
def test_plan_reschedule_cancel_runs_outside_caller_transaction():
    now = timezone.now()
    event = Event.objects.create(
        slug="rp-event", title="RP", start_datetime=now + timedelta(hours=20), status="upcoming"
    )
    reg = EventRegistration.objects.create(
        event=event,
        normalized_email="a@example.test",
        status="confirmed",
        verified_at=now - timedelta(days=2),
    )
    adapter = Adapter()
    assert plan_due_reminders(adapter, now=now) == 1
    assert plan_due_reminders(adapter, now=now) == 0
    event.start_datetime += timedelta(hours=3)
    event.save(update_fields=("start_datetime",))
    assert reconcile_pending_reminders(adapter, now=now) == (1, 0)
    row = EventReminder.objects.get(registration=reg)
    assert row.scheduled_for == event.start_datetime - timedelta(hours=24)
    event.status = "cancelled"
    event.save(update_fields=("status",))
    assert reconcile_pending_reminders(adapter, now=now) == (0, 1)
    row.refresh_from_db()
    assert (row.status, row.reason) == ("skipped", "event_inactive")
