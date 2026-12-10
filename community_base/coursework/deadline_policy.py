"""Opt-in rollout window for deadline-driven coursework."""

from datetime import UTC, datetime, timedelta

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from community_base.kernel.conf import get

DEADLINE_GRACE = timedelta(hours=12)


def get_deadline_start_at() -> datetime | None:
    configured = get("COURSEWORK_DEADLINE_START_AT")
    if callable(configured):
        configured = configured()
    if not configured:
        return None
    try:
        start = parse_datetime(configured) if isinstance(configured, str) else configured
    except ValueError:
        start = None
    if not isinstance(start, datetime) or timezone.is_naive(start):
        raise ImproperlyConfigured("COURSEWORK_DEADLINE_START_AT requires a timezone-aware date.")
    return start.astimezone(UTC)


def deadline_is_managed(deadline: datetime | None) -> bool:
    if deadline is None:
        return False
    start = get_deadline_start_at()
    return start is not None and deadline >= start


def effective_deadline(deadline: datetime | None) -> datetime | None:
    """Return the hard close time in UTC, including the elapsed 12-hour grace if enabled."""
    if deadline_is_managed(deadline):
        return deadline.astimezone(UTC) + DEADLINE_GRACE
    return deadline


def deadline_is_due(deadline: datetime | None, now: datetime) -> bool:
    return deadline_is_managed(deadline) and deadline.astimezone(UTC) + DEADLINE_GRACE <= now
