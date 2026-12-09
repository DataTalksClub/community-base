"""Shared scheduling and reconciliation policy for per-registration reminders.

A site supplies a small adapter (``RegistrationReminderAdapter``); the policy
below is the single active path for planning ``EventReminder`` rows and keeping
pending rows in step with rescheduled or cancelled events.  Both functions open
their own transaction, so ``select_for_update`` is valid on PostgreSQL even when
the caller is not inside ``transaction.atomic``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any, Protocol

from django.db import transaction
from django.utils import timezone

from community_base.events.models import EventRegistration, EventReminder
from community_base.events.reminder_engine import parse_interval

REASON_EVENT_INACTIVE = "event_inactive"
PLANNING_HORIZON = timedelta(days=8)


class RegistrationReminderAdapter(Protocol):
    def event_is_active(self, event: Any, now: datetime) -> bool: ...
    def planning_events(self, now: datetime, horizon: datetime) -> Iterable[Any]: ...
    def event_intervals(self, event: Any) -> dict[str, timedelta]: ...
    def reminder_registrations(self, event: Any) -> Iterable[EventRegistration]: ...
    def registration_eligible(self, registration: EventRegistration) -> bool: ...


def reconcile_pending_reminders(
    adapter: RegistrationReminderAdapter, *, now: datetime | None = None
) -> tuple[int, int]:
    """Return ``(rescheduled, skipped_inactive)`` for pending reminder rows."""

    current = now or timezone.now()
    rescheduled = 0
    skipped = 0
    with transaction.atomic():
        pending = (
            EventReminder.objects.select_for_update(of=("self",))
            .select_related("registration__event")
            .filter(status=EventReminder.Status.PENDING)
        )
        for reminder in pending:
            event = reminder.registration.event
            if not adapter.event_is_active(event, current):
                reminder.status = EventReminder.Status.SKIPPED
                reminder.reason = REASON_EVENT_INACTIVE
                reminder.completed_at = current
                reminder.save(update_fields=("status", "reason", "completed_at", "updated_at"))
                skipped += 1
                continue
            delta = parse_interval(reminder.interval)
            if delta is None:
                continue
            expected = event.start_datetime - delta
            if reminder.scheduled_for != expected:
                reminder.scheduled_for = expected
                reminder.save(update_fields=("scheduled_for", "updated_at"))
                rescheduled += 1
    return rescheduled, skipped


def plan_due_reminders(adapter: RegistrationReminderAdapter, *, now: datetime | None = None) -> int:
    """Write the reminder rows that have come due; return how many were created.

    Per event the due interval nearest the start wins, one row per
    registration, version and interval.  A moment that passed before the
    registration was confirmed is skipped.
    """

    current = now or timezone.now()
    created = 0
    with transaction.atomic():
        reconcile_pending_reminders(adapter, now=current)
        for event in adapter.planning_events(current, current + PLANNING_HORIZON):
            due = [
                (label, delta)
                for label, delta in adapter.event_intervals(event).items()
                if event.start_datetime - delta <= current
            ]
            if not due:
                continue
            label, delta = min(due, key=lambda item: item[1])
            moment = event.start_datetime - delta
            for registration in adapter.reminder_registrations(event):
                if not adapter.registration_eligible(registration):
                    continue
                if moment < (registration.verified_at or registration.created_at):
                    continue
                _row, was_created = EventReminder.objects.get_or_create(
                    registration=registration,
                    registration_version=registration.version,
                    interval=label[:32],
                    defaults={"scheduled_for": moment},
                )
                created += int(was_created)
    return created
