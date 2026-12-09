from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from django.utils import timezone

# Preserved AISL reminder timing windows (15-min cron cadence).
WINDOW_24H_START = timedelta(hours=23, minutes=45)
WINDOW_24H_END = timedelta(hours=24, minutes=15)
WINDOW_20M_START = timedelta(minutes=15)
WINDOW_20M_END = timedelta(minutes=30)
DEFAULT_INTERVALS: tuple[str, ...] = ("24h", "20m")

REASON_ATTENDED = "attended"
REASON_REGISTERED = "registered"
REASON_COHORT = "cohort"
REASON_BOOK_CLUB = "book_club"
SIGNED_UP_REASONS = frozenset({REASON_ATTENDED, REASON_REGISTERED, REASON_COHORT})

_INTERVAL_RE = re.compile(r"^(\d{1,4})([dhm])$")
_INTERVAL_UNITS = {"d": "days", "h": "hours", "m": "minutes"}


@dataclass(frozen=True, slots=True)
class AudienceReason:
    source: str
    label: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"source": self.source, "label": self.label}


@dataclass
class AudienceMember:
    user: Any
    email: str = ""
    reasons: list[AudienceReason] = field(default_factory=list)

    @property
    def signed_up(self) -> bool:
        return any(reason.source in SIGNED_UP_REASONS for reason in self.reasons)


@dataclass(frozen=True, slots=True)
class ReminderCycleResult:
    sent_24h: int = 0
    sent_20m: int = 0
    sent_custom: int = 0
    suppressed: int = 0
    skipped_already_reminded: int = 0
    reconciled_rescheduled: int = 0
    skipped_cancelled: int = 0


def parse_interval(value: str) -> timedelta | None:
    match = _INTERVAL_RE.fullmatch(str(value or "").strip().lower())
    if match is None or int(match.group(1)) == 0:
        return None
    return timedelta(**{_INTERVAL_UNITS[match.group(2)]: int(match.group(1))})


def window_for_interval(
    interval: str, *, now: datetime, tick_minutes: int = 15
) -> tuple[datetime, datetime] | None:
    if interval == "24h":
        return now + WINDOW_24H_START, now + WINDOW_24H_END
    if interval == "20m":
        return now + WINDOW_20M_START, now + WINDOW_20M_END
    delta = parse_interval(interval)
    if delta is None:
        return None
    half_tick = timedelta(minutes=max(tick_minutes, 1) / 2)
    return now + delta - half_tick, now + delta + half_tick


def format_reminder_content(
    event_title: str, interval: str, formatted_datetime: str
) -> tuple[str, str]:
    if interval == "24h":
        return (
            f"Reminder: {event_title} starts in 24 hours",
            f"{event_title} is starting on {formatted_datetime}. Don't forget to join!",
        )
    if interval == "20m":
        return (
            f"Starting soon: {event_title} starts in 20 minutes",
            f"{event_title} is starting soon! Get ready to join at {formatted_datetime}.",
        )
    return (
        f"Reminder: {event_title} starts in {interval}",
        f"{event_title} is starting on {formatted_datetime}. Don't forget to join!",
    )


def deduplicate_audience(
    reason_pairs: Iterable[tuple[Any, AudienceReason]],
    *,
    resolve_member: Callable[[Any], tuple[Any, str] | None],
) -> list[AudienceMember]:
    members_by_key: dict[Any, AudienceMember] = {}
    ordered_keys: list[Any] = []
    for raw_key, reason in reason_pairs:
        member = members_by_key.get(raw_key)
        if member is None:
            resolved = resolve_member(raw_key)
            if resolved is None:
                continue
            user, email = resolved
            member = AudienceMember(user=user, email=email, reasons=[reason])
            members_by_key[raw_key] = member
            ordered_keys.append(raw_key)
        elif reason not in member.reasons:
            member.reasons.append(reason)
    return [members_by_key[key] for key in ordered_keys]


class EventReminderAdapter(Protocol):
    def reconcile_pending_reminders(self, now: datetime) -> tuple[int, int]: ...
    def get_candidate_events(
        self, interval: str, window_start: datetime, window_end: datetime
    ) -> Iterable[Any]: ...
    def event_intervals(self, event: Any) -> tuple[str, ...]: ...
    def resolve_audience(self, event: Any) -> list[AudienceMember]: ...
    def recipient_key(self, member: AudienceMember) -> Any: ...
    def already_reminded_keys(self, event: Any, interval: str) -> set[Any]: ...
    def email_skip_status(self, member: AudienceMember) -> str | None: ...
    def format_event_datetime(self, event: Any, member: AudienceMember) -> str: ...
    def reminder_url(self, event: Any, member: AudienceMember) -> str | None: ...
    def deliver_reminder(
        self,
        *,
        event: Any,
        member: AudienceMember,
        interval: str,
        title: str,
        body: str,
        url: str | None,
        send_email: bool,
    ) -> bool: ...
    def after_24h_event(self, event: Any) -> None: ...


def run_reminder_cycle(
    adapter: EventReminderAdapter,
    *,
    now: datetime | None = None,
    intervals: tuple[str, ...] = DEFAULT_INTERVALS,
    dry_run: bool = False,
) -> ReminderCycleResult:
    current = now or timezone.now()
    reconciled = 0
    skipped_cancelled = 0
    if not dry_run:
        reconciled, skipped_cancelled = adapter.reconcile_pending_reminders(current)

    sent_24h = 0
    sent_20m = 0
    sent_custom = 0
    suppressed = 0
    skipped_already = 0

    for interval in intervals:
        bounds = window_for_interval(interval, now=current)
        if bounds is None:
            continue
        window_start, window_end = bounds
        for event in adapter.get_candidate_events(interval, window_start, window_end):
            configured = tuple(adapter.event_intervals(event))
            if interval not in configured:
                continue
            already = adapter.already_reminded_keys(event, interval)
            for member in adapter.resolve_audience(event):
                key = adapter.recipient_key(member)
                if key in already:
                    skipped_already += 1
                    continue
                skip = adapter.email_skip_status(member)
                if skip:
                    suppressed += 1
                formatted_dt = adapter.format_event_datetime(event, member)
                title, body = format_reminder_content(event.title, interval, formatted_dt)
                url = adapter.reminder_url(event, member)
                if dry_run:
                    delivered = not bool(skip)
                else:
                    delivered = adapter.deliver_reminder(
                        event=event,
                        member=member,
                        interval=interval,
                        title=title,
                        body=body,
                        url=url,
                        send_email=not bool(skip),
                    )
                if delivered:
                    already.add(key)
                    if interval == "24h":
                        sent_24h += 1
                    elif interval == "20m":
                        sent_20m += 1
                    else:
                        sent_custom += 1
            if interval == "24h" and not dry_run:
                adapter.after_24h_event(event)

    return ReminderCycleResult(
        sent_24h=sent_24h,
        sent_20m=sent_20m,
        sent_custom=sent_custom,
        suppressed=suppressed,
        skipped_already_reminded=skipped_already,
        reconciled_rescheduled=reconciled,
        skipped_cancelled=skipped_cancelled,
    )


def preview_event_reminders(
    adapter: EventReminderAdapter,
    event: Any,
    *,
    site_base_url: str = "",
    join_url: str = "",
    include_cohort: bool = True,
) -> dict[str, Any]:
    sent_by_key: dict[Any, list[str]] = {}
    for interval in adapter.event_intervals(event):
        for key in adapter.already_reminded_keys(event, interval):
            sent_by_key.setdefault(key, []).append(interval)

    results = []
    for member in adapter.resolve_audience(event):
        key = adapter.recipient_key(member)
        skip = adapter.email_skip_status(member)
        link = adapter.reminder_url(event, member) or ""
        if link.startswith("/") and site_base_url:
            link = f"{site_base_url.rstrip('/')}{link}"
        elif not link:
            link = join_url
        results.append(
            {
                "recipient_key": str(key),
                "email": member.email,
                "reasons": [reason.as_dict() for reason in member.reasons],
                "link": link,
                "email_status": skip or "would_send",
                "already_reminded": sorted(sent_by_key.get(key, [])),
            }
        )

    return {
        "event": {"id": event.pk, "slug": event.slug, "title": event.title},
        "start_datetime": event.start_datetime.isoformat(),
        "status": event.status,
        "include_cohort": include_cohort,
        "eligible": len(results),
        "would_email": sum(1 for item in results if item["email_status"] == "would_send"),
        "results": results,
    }
