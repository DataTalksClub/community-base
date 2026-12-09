from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from django.db import transaction
from django.utils.text import slugify


@dataclass(frozen=True, slots=True)
class SeriesReconcileReport:
    series_id: int | None
    series_slug: str
    series_created: bool
    linked_event_ids: tuple[int, ...] = field(default_factory=tuple)
    unchanged_event_ids: tuple[int, ...] = field(default_factory=tuple)
    skipped_unrelated_event_ids: tuple[int, ...] = field(default_factory=tuple)

    @property
    def linked_count(self) -> int:
        return len(self.linked_event_ids)

    @property
    def unchanged_count(self) -> int:
        return len(self.unchanged_event_ids)

    @property
    def skipped_unrelated_count(self) -> int:
        return len(self.skipped_unrelated_event_ids)


def unique_series_slug(series_model: Any, base_name: str) -> str:
    base = (slugify(base_name) or "course-series")[:280]
    candidate = base
    suffix = 2
    while series_model.objects.filter(slug=candidate).exists():
        candidate = f"{base[:270]}-{suffix}"
        suffix += 1
    return candidate


@transaction.atomic
def reconcile_events_into_series(
    *,
    series_model: Any,
    event_model: Any,
    events: Iterable[Any],
    series_name: str,
    series_slug: str = "",
    existing_series: Any | None = None,
    timezone_name: str = "Europe/Berlin",
    dry_run: bool = False,
) -> SeriesReconcileReport:
    """Idempotently link confidently identified course events to an EventSeries.

    Preserves unrelated EventSeries assignments and never modifies EventRegistration rows.
    """
    event_list = sorted(
        list(events),
        key=lambda item: (getattr(item, "start_datetime", None), getattr(item, "pk", 0)),
    )
    series_created = False
    series = existing_series

    if series is None and series_slug:
        series = series_model.objects.filter(slug=series_slug).first()

    if series is None:
        slug_to_use = series_slug or unique_series_slug(series_model, series_name)
        if not dry_run:
            series = series_model.objects.create(
                name=series_name[:300],
                slug=slug_to_use[:300],
                cadence="none",
                timezone=timezone_name or "Europe/Berlin",
                is_active=True,
            )
        series_created = True
    else:
        slug_to_use = series.slug

    series_pk = getattr(series, "pk", None)
    linked: list[int] = []
    unchanged: list[int] = []
    skipped_unrelated: list[int] = []

    used_positions: set[int] = set()
    if series_pk is not None:
        used_positions = {
            pos
            for pos in event_model.objects.filter(event_series_id=series_pk)
            .exclude(series_position__isnull=True)
            .values_list("series_position", flat=True)
        }
    next_position = (max(used_positions) + 1) if used_positions else 1

    for event in event_list:
        current_series_id = getattr(event, "event_series_id", None)
        if series_pk is not None and current_series_id == series_pk:
            unchanged.append(event.pk)
            continue
        if current_series_id is not None:
            skipped_unrelated.append(event.pk)
            continue
        if not dry_run and series_pk is not None:
            position = getattr(event, "series_position", None)
            if position is None or position in used_positions:
                while next_position in used_positions:
                    next_position += 1
                position = next_position
                used_positions.add(position)
                next_position += 1
            event_model.objects.filter(pk=event.pk, event_series__isnull=True).update(
                event_series_id=series_pk,
                series_position=position,
            )
        linked.append(event.pk)

    return SeriesReconcileReport(
        series_id=series_pk,
        series_slug=slug_to_use,
        series_created=series_created,
        linked_event_ids=tuple(linked),
        unchanged_event_ids=tuple(unchanged),
        skipped_unrelated_event_ids=tuple(skipped_unrelated),
    )


def reconcile_package_cohort_events(
    *,
    events: Iterable[Any],
    series_name: str,
    series_slug: str = "",
    existing_series: Any | None = None,
    timezone_name: str = "Europe/Berlin",
    dry_run: bool = False,
) -> SeriesReconcileReport:
    """Convenience wrapper using community_base.events.models (for sites installing it)."""
    from community_base.events.models import Event, EventSeries

    return reconcile_events_into_series(
        series_model=EventSeries,
        event_model=Event,
        events=events,
        series_name=series_name,
        series_slug=series_slug,
        existing_series=existing_series,
        timezone_name=timezone_name,
        dry_run=dry_run,
    )
