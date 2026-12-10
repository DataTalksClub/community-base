import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from community_base.events.models import (
    VISIBILITY_HIDDEN,
    VISIBILITY_PUBLIC,
    Event,
    EventRegistration,
    EventSeries,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.events.registration import (
    clear_series_opt_outs,
    record_series_opt_out,
    register_for_series,
    register_occurrence_with_series,
    series_registration_summary,
)
from community_base.events.series_lookup import (
    EventSeriesLookupStatus,
    resolve_event_series,
)
from community_base.events.services import (
    attach_event_to_series,
    detach_event_from_series,
    get_public_series,
    is_entitled_for_series,
    public_series_queryset,
    publish_series_drafts,
    series_public_context,
    series_public_events,
)

pytestmark = pytest.mark.django_db(transaction=True)

BERLIN = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")


def make_user(email="member@example.com", **kwargs):
    return get_user_model().objects.create_user(email=email, **kwargs)


def make_event(**values):
    values.setdefault("title", "Live session")
    values.setdefault("start_datetime", timezone.now() + timedelta(days=3))
    values.setdefault("status", "upcoming")
    values.setdefault("timezone", "UTC")
    return Event.objects.create(**values)


def configured(settings, **values):
    result = dict(settings.COMMUNITY_BASE)
    result.update(values)
    return result


# ---------------------------------------------------------------------------
# Model behavior
# ---------------------------------------------------------------------------


def test_series_save_renders_and_clears_markdown_description():
    series = EventSeries.objects.create(
        name="Modern Data Engineering",
        cadence="none",
        description="Free **live** sessions.",
    )
    assert "<strong>live</strong>" in series.description_html
    assert series.get_absolute_url() == f"/events/series/{series.pk}/{series.slug}/"

    series.description = ""
    series.save()
    assert series.description_html == ""


def test_series_published_count_and_public_visibility():
    series = EventSeries.objects.create(name="Live Sessions", cadence="none")
    assert series.published_event_count == 0
    assert series.is_publicly_visible() is False

    draft = make_event(title="Draft", status="draft")
    attach_event_to_series(draft, series)
    assert series.event_count == 1
    assert series.published_event_count == 0
    assert series.is_publicly_visible() is False

    cancelled = make_event(title="Cancelled", status="cancelled")
    attach_event_to_series(cancelled, series)
    assert series.published_event_count == 0

    upcoming = make_event(title="Upcoming", status="upcoming")
    attach_event_to_series(upcoming, series)
    assert series.published_event_count == 1
    assert series.is_publicly_visible() is True

    series.is_active = False
    series.save(update_fields=("is_active",))
    assert series.is_publicly_visible() is False


def test_series_cadence_prefix_badge_and_regular_schedule_label():
    weekly = EventSeries.objects.create(
        name="Weekly Q&A",
        cadence="weekly",
        day_of_week=2,
        start_time=time(18, 0),
        timezone="Europe/Berlin",
    )
    assert weekly.cadence_prefix == "Every Wednesday"
    assert weekly.list_badge_label == "Series"
    assert weekly.schedule_label == ""
    assert weekly.is_regular_cadence is False

    # Two occurrences spanning the March DST change (6 or 7 days apart, same local time).
    first = make_event(
        title="Session 1",
        start_datetime=datetime(2026, 3, 25, 18, 0, tzinfo=BERLIN),
        timezone="Europe/Berlin",
        status="upcoming",
    )
    second = make_event(
        title="Session 2",
        start_datetime=datetime(2026, 4, 1, 18, 0, tzinfo=BERLIN),
        timezone="Europe/Berlin",
        status="upcoming",
    )
    attach_event_to_series(first, weekly)
    assert weekly.is_regular_cadence is False
    assert weekly.schedule_label == "1 session · Wed, Mar 25, 2026"

    attach_event_to_series(second, weekly)
    assert weekly.is_regular_cadence is True
    assert weekly.schedule_label == "Weekly on Wednesday at 18:00 Europe/Berlin"


def test_series_irregular_and_collection_schedule_label():
    collection = EventSeries.objects.create(
        name="Curated Track",
        cadence="none",
        timezone="UTC",
    )
    assert collection.cadence_prefix == ""
    assert collection.is_regular_cadence is False

    first = make_event(
        title="Session A",
        start_datetime=datetime(2027, 1, 25, 17, 0, tzinfo=UTC),
        timezone="UTC",
    )
    second = make_event(
        title="Session B",
        start_datetime=datetime(2027, 1, 26, 17, 0, tzinfo=UTC),
        timezone="UTC",
    )
    attach_event_to_series(first, collection)
    attach_event_to_series(second, collection)

    assert collection.is_regular_cadence is False
    assert collection.schedule_label == "2 sessions · Mon, Jan 25, 2027 – Tue, Jan 26, 2027"


# ---------------------------------------------------------------------------
# Lookup service
# ---------------------------------------------------------------------------


def test_resolve_event_series_handles_blank_invalid_pk_and_slug():
    series = EventSeries.objects.create(name="Data Track", slug="data-track", cadence="none")
    numeric_slug = EventSeries.objects.create(name="Numeric", slug="999999", cadence="none")

    assert resolve_event_series(None).status == EventSeriesLookupStatus.BLANK
    assert resolve_event_series("").status == EventSeriesLookupStatus.BLANK
    assert resolve_event_series(True).status == EventSeriesLookupStatus.INVALID
    assert resolve_event_series(["data-track"]).status == EventSeriesLookupStatus.INVALID

    by_int = resolve_event_series(series.pk)
    assert by_int.status == EventSeriesLookupStatus.FOUND
    assert by_int.event_series == series

    by_str_pk = resolve_event_series(str(series.pk))
    assert by_str_pk.status == EventSeriesLookupStatus.FOUND
    assert by_str_pk.event_series == series

    by_slug = resolve_event_series("data-track")
    assert by_slug.status == EventSeriesLookupStatus.FOUND
    assert by_slug.event_series == series

    by_numeric_slug = resolve_event_series("999999")
    assert by_numeric_slug.status == EventSeriesLookupStatus.FOUND
    assert by_numeric_slug.event_series == numeric_slug

    assert resolve_event_series("-1").status == EventSeriesLookupStatus.NOT_FOUND
    assert resolve_event_series("missing-series").status == EventSeriesLookupStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# Attach / detach / publish drafts / series registration helpers
# ---------------------------------------------------------------------------


def test_attach_and_detach_event_manages_positions_and_auto_enrolls():
    series = EventSeries.objects.create(name="Office hours", cadence="none")
    member = make_user("member@example.com")
    SeriesRegistration.objects.create(series=series, user=member)

    first = make_event(title="First session")
    second = make_event(title="Second session")

    attached_first = attach_event_to_series(first, series)
    # Legacy data can have a linked session with no position. PostgreSQL
    # sorts nulls first in descending order, so it must not set the next slot.
    Event.objects.filter(pk=make_event(title="Legacy unpositioned session").pk).update(
        event_series=series
    )
    attached_second = attach_event_to_series(second, series)
    # Re-attaching is idempotent.
    assert attach_event_to_series(first, series).series_position == 1
    assert attached_first.series_position == 1
    assert attached_second.series_position == 2
    assert EventRegistration.objects.filter(event=first, user=member).exists()
    assert EventRegistration.objects.filter(event=second, user=member).exists()

    with pytest.raises(ValidationError, match="already taken"):
        attach_event_to_series(make_event(title="Collision"), series, position=1)
    with pytest.raises(ValidationError, match="positive integer"):
        attach_event_to_series(make_event(title="Bad pos"), series, position=0)

    detached = detach_event_from_series(first)
    assert detached.event_series_id is None
    assert detached.series_position is None
    # Detaching an unattached event is idempotent.
    assert detach_event_from_series(detached).event_series_id is None


def test_publish_series_drafts_publishes_only_drafts():
    series = EventSeries.objects.create(name="Launch series", cadence="none")
    draft = make_event(title="Draft 1", status="draft")
    cancelled = make_event(title="Cancelled 1", status="cancelled")
    attach_event_to_series(draft, series)
    attach_event_to_series(cancelled, series)

    published = publish_series_drafts(series)

    draft.refresh_from_db()
    cancelled.refresh_from_db()
    assert [item.pk for item in published] == [draft.pk]
    assert draft.status == "upcoming"
    assert draft.public_id is not None
    assert cancelled.status == "cancelled"


def test_series_registration_helpers_opt_out_and_summary():
    series = EventSeries.objects.create(name="Workshop series", cadence="none")
    user = make_user("attendee@example.com")
    first = make_event(title="Part 1")
    second = make_event(title="Part 2")
    attach_event_to_series(first, series)
    attach_event_to_series(second, series)

    summary = register_occurrence_with_series(user, first)
    assert summary.registered == 2
    assert SeriesRegistration.objects.filter(series=series, user=user).exists()

    assert record_series_opt_out(user, second) is True
    assert SeriesOccurrenceOptOut.objects.filter(event=second, user=user).exists()

    # Cancel registration on second so summary counts it as opted_out.
    EventRegistration.objects.filter(event=second, user=user).update(
        status=EventRegistration.Status.CANCELLED
    )
    read_only = series_registration_summary(user, series)
    assert read_only.already_registered == 1
    assert read_only.opted_out == 1
    assert read_only.total_occurrences == 2

    assert clear_series_opt_outs(user, series) == 1
    assert not SeriesOccurrenceOptOut.objects.filter(series=series, user=user).exists()


# ---------------------------------------------------------------------------
# Public read helpers & visibility
# ---------------------------------------------------------------------------


def test_public_series_queryset_and_get_public_series_enforce_visibility(settings):
    public_series = EventSeries.objects.create(
        name="Public Track", slug="public-track", cadence="none", visibility=VISIBILITY_PUBLIC
    )
    hidden_series = EventSeries.objects.create(
        name="Cohort Calls", slug="cohort-calls", cadence="none", visibility=VISIBILITY_HIDDEN
    )
    inactive_series = EventSeries.objects.create(
        name="Archived Track", slug="archived-track", cadence="none", is_active=False
    )
    empty_series = EventSeries.objects.create(
        name="Empty Track", slug="empty-track", cadence="none"
    )

    attach_event_to_series(make_event(title="Public 1"), public_series)
    attach_event_to_series(make_event(title="Hidden 1"), hidden_series)
    attach_event_to_series(make_event(title="Inactive 1"), inactive_series)
    attach_event_to_series(make_event(title="Draft only", status="draft"), empty_series)

    assert list(public_series_queryset()) == [public_series]
    assert set(public_series_queryset(include_hidden=True)) == {public_series, hidden_series}

    member = make_user("member@example.com")
    staff = make_user("staff@example.com", is_staff=True)

    assert get_public_series("public-track", user=None) == public_series
    assert get_public_series(public_series.pk, user=member) == public_series
    assert get_public_series("archived-track", user=member) is None
    assert get_public_series("empty-track", user=member) is None
    assert get_public_series("cohort-calls", user=member) is None
    assert get_public_series("archived-track", user=staff) == inactive_series
    assert get_public_series("empty-track", user=staff) == empty_series
    assert get_public_series("cohort-calls", user=staff) == hidden_series

    # Custom entitlement hook grants access to hidden series for entitled member.
    with override_settings(
        COMMUNITY_BASE=configured(
            settings,
            EVENT_SERIES_ENTITLEMENT_CHECK=(
                lambda u, s: u.pk == member.pk and s.pk == hidden_series.pk
            ),
        )
    ):
        assert is_entitled_for_series(member, hidden_series) is True
        assert get_public_series("cohort-calls", user=member) == hidden_series


def test_series_public_events_and_context():
    series = EventSeries.objects.create(name="Live Track", cadence="none", timezone="UTC")
    past = make_event(
        title="Past session",
        status="completed",
        start_datetime=timezone.now() - timedelta(days=2),
        end_datetime=timezone.now() - timedelta(days=2) + timedelta(hours=1),
    )
    upcoming = make_event(
        title="Upcoming session",
        status="upcoming",
        start_datetime=timezone.now() + timedelta(days=2),
    )
    draft = make_event(
        title="Draft session",
        status="draft",
        start_datetime=timezone.now() + timedelta(days=4),
    )
    attach_event_to_series(upcoming, series)
    attach_event_to_series(past, series)
    attach_event_to_series(draft, series)

    assert list(series_public_events(series)) == [past, upcoming]
    assert list(series_public_events(series, include_non_public=True)) == [past, upcoming, draft]

    member = make_user("member@example.com")
    ctx = series_public_context(series, user=member)
    assert ctx["events"] == [past, upcoming]
    assert ctx["upcoming_events"] == [upcoming]
    assert ctx["past_events"] == [past]
    assert ctx["upcoming_count"] == 1
    assert ctx["has_upcoming_to_register"] is True
    assert ctx["is_series_registered"] is False
    assert ctx["display_timezone"] == "UTC"

    register_for_series(series, member)
    ctx_after = series_public_context(series, user=member)
    assert ctx_after["is_series_registered"] is True
    assert ctx_after["registered_event_ids"] == {upcoming.pk}
    assert ctx_after["has_upcoming_to_register"] is False


# ---------------------------------------------------------------------------
# Public series HTTP views
# ---------------------------------------------------------------------------


def test_public_series_views_canonical_redirect_visibility_and_register(client, settings):
    series = EventSeries.objects.create(
        name="Modern Data Engineering",
        slug="modern-data-engineering",
        cadence="none",
        description="Free live sessions.",
    )
    session = make_event(title="Forward Deployed Engineering", slug="fde-session")
    draft = make_event(title="Unpublished session", slug="unpublished", status="draft")
    attach_event_to_series(session, series)
    attach_event_to_series(draft, series)

    no_slug = client.get(reverse("event_series_redirect", kwargs={"series_id": series.pk}))
    assert no_slug.status_code == 301
    assert no_slug.url == series.get_absolute_url()

    stale_slug = client.get(
        reverse("event_series_detail", kwargs={"series_id": series.pk, "slug": "old-slug"})
    )
    assert stale_slug.status_code == 301
    assert stale_slug.url == series.get_absolute_url()

    public_resp = client.get(series.get_absolute_url())
    assert public_resp.status_code == 200
    body = public_resp.content.decode()
    assert "Forward Deployed Engineering" in body
    assert "Unpublished session" not in body

    # Anonymous POST to series register is forbidden.
    anon_reg = client.post(
        reverse("event_series_register", kwargs={"series_id": series.pk, "slug": series.slug})
    )
    assert anon_reg.status_code == 403

    # Authenticated POST enrolls user.
    member = make_user("member@example.com")
    client.force_login(member)
    member_reg = client.post(
        reverse("event_series_register", kwargs={"series_id": series.pk, "slug": series.slug})
    )
    assert member_reg.status_code == 302
    assert SeriesRegistration.objects.filter(series=series, user=member).exists()
    assert EventRegistration.objects.filter(event=session, user=member).exists()

    # Hidden series 404s for non-entitled member, 200 for staff or entitled member.
    series.visibility = VISIBILITY_HIDDEN
    series.save(update_fields=("visibility",))
    assert client.get(series.get_absolute_url()).status_code == 404

    with override_settings(
        COMMUNITY_BASE=configured(
            settings, EVENT_SERIES_ENTITLEMENT_CHECK=lambda u, s: u.pk == member.pk
        )
    ):
        entitled_resp = client.get(series.get_absolute_url())
        assert entitled_resp.status_code == 200
        assert "no-store" in entitled_resp["Cache-Control"]

    staff = make_user("staff@example.com", is_staff=True)
    client.force_login(staff)
    staff_resp = client.get(series.get_absolute_url())
    assert staff_resp.status_code == 200
    assert "Unpublished session" in staff_resp.content.decode()


# ---------------------------------------------------------------------------
# Studio series views
# ---------------------------------------------------------------------------


def test_studio_series_detail_attach_detach_publish_and_delete(client):
    staff = make_user("staff@example.com", is_staff=True)
    client.force_login(staff)

    series = EventSeries.objects.create(
        name="Portfolio Live", slug="portfolio-live", cadence="none", description="Hands-on track."
    )
    draft_event = make_event(title="Portfolio Session 1", slug="portfolio-1", status="draft")

    detail = client.get(reverse("events_studio_series_detail", kwargs={"series_id": series.pk}))
    assert detail.status_code == 200
    assert "Portfolio Live" in detail.content.decode()
    assert "Portfolio Session 1" in detail.content.decode()

    attach = client.post(
        reverse("events_studio_series_attach", kwargs={"series_id": series.pk}),
        {"event_id": str(draft_event.pk)},
    )
    assert attach.status_code == 302
    draft_event.refresh_from_db()
    assert draft_event.event_series_id == series.pk
    assert draft_event.series_position == 1

    publish_all = client.post(
        reverse("events_studio_series_publish_all", kwargs={"series_id": series.pk})
    )
    assert publish_all.status_code == 302
    draft_event.refresh_from_db()
    assert draft_event.status == "upcoming"

    detach = client.post(
        reverse(
            "events_studio_series_detach",
            kwargs={"series_id": series.pk, "event_id": draft_event.pk},
        )
    )
    assert detach.status_code == 302
    draft_event.refresh_from_db()
    assert draft_event.event_series_id is None
    assert draft_event.series_position is None

    # Re-attach and delete series: member event must survive (SET_NULL).
    attach_event_to_series(draft_event, series)
    deleted = client.post(reverse("events_studio_series_delete", kwargs={"series_id": series.pk}))
    assert deleted.status_code == 302
    assert not EventSeries.objects.filter(pk=series.pk).exists()
    draft_event.refresh_from_db()
    assert draft_event.event_series_id is None


def test_studio_series_create_and_edit_validation(client):
    staff = make_user("staff@example.com", is_staff=True)
    client.force_login(staff)

    invalid = client.post(
        reverse("events_studio_series_create"),
        {
            "name": "Weekly missing time",
            "slug": "weekly-missing-time",
            "cadence": "weekly",
            "timezone": "UTC",
            "required_level": 0,
            "is_active": "on",
            "visibility": "public",
        },
    )
    assert invalid.status_code == 400
    assert "Weekly series require a day and start time." in invalid.content.decode()


# ---------------------------------------------------------------------------
# API series detail + attach/detach
# ---------------------------------------------------------------------------


def test_api_series_detail_attach_and_detach(client):
    staff = make_user("staff@example.com", is_staff=True)
    client.force_login(staff)

    series = EventSeries.objects.create(name="API Series", slug="api-series", cadence="none")
    item = make_event(title="API Session", slug="api-session")

    attached = client.post(
        f"/api/v1/event-series/{series.pk}/events/{item.pk}/attach",
        data=json.dumps({}),
        content_type="application/json",
    )
    assert attached.status_code == 200
    assert attached.json()["event"]["event_series_id"] == series.pk
    assert attached.json()["event"]["series_position"] == 1

    detail = client.get(f"/api/v1/event-series/{series.pk}")
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["event_series"]["event_count"] == 1
    assert payload["event_series"]["published_event_count"] == 1
    assert len(payload["events"]) == 1

    detached = client.delete(f"/api/v1/event-series/{series.pk}/events/{item.pk}/detach")
    assert detached.status_code == 200
    assert detached.json()["event"]["event_series_id"] is None
