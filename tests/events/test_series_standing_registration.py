"""A standing series registration: what it seats, what it never overrides, how it ends.

The contract is the one AI Shipping Labs' native series registration settled
(issues #857 and #1460), pinned here against the package functions so both
sites keep the same behavior:

- a first registration seats every eligible session still to come;
- a repeated request is a no-op: one standing row, no second seat, and the
  sessions the member skipped or cancelled since stay that way;
- a session added later seats every standing registrant who did not skip it;
- ending the registration drops the sessions still to come and keeps the past.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event as ThreadEvent

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.utils import timezone

from community_base.events import registration as registration_service
from community_base.events.jobs import reconcile_series_occurrence_handler
from community_base.events.models import (
    Event,
    EventRegistration,
    EventSeries,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.events.registration import (
    SERIES_ENROLLMENT_OCCURRENCE,
    SERIES_ENROLLMENT_REGISTRATION,
    SERIES_SEAT_SOURCE,
    cancel_series_registration,
    enroll_series_registrants_in_event,
    is_series_seat,
    register_for_event,
    register_for_series,
    register_occurrence_with_series,
    unregister_from_event,
)
from community_base.events.services import attach_event_to_series, publish_event
from community_base.events.signals import (
    event_registered,
    series_occurrence_enrolled,
    series_registered,
    series_registration_cancelled,
)
from community_base.jobs.models import JobIntent

pytestmark = pytest.mark.django_db


def user(email="member@example.com"):
    return get_user_model().objects.create_user(email=email)


def session(series=None, position=None, **values):
    values.setdefault("title", f"Session {position or 0}")
    values.setdefault("start_datetime", timezone.now() + timedelta(days=3 + (position or 0)))
    values.setdefault("status", "upcoming")
    return Event.objects.create(event_series=series, series_position=position, **values)


def series():
    return EventSeries.objects.create(name="Office hours", cadence="none")


def seats(member):
    return set(EventRegistration.objects.filter(user=member).values_list("event_id", flat=True))


def capture(signal):
    """A receiver that records what ``signal`` sent, and its disconnect."""
    received = []

    def receiver(sender, **values):
        received.append(values)

    signal.connect(receiver, weak=False)
    return received, receiver


def test_a_first_registration_seats_every_session_still_to_come(django_capture_on_commit_callbacks):
    member = user()
    collection = series()
    first = session(collection, 1)
    second = session(collection, 2)
    past = session(
        collection,
        3,
        start_datetime=timezone.now() - timedelta(days=2),
        end_datetime=timezone.now() - timedelta(hours=1),
    )
    draft = session(collection, 4, status="draft")
    received, receiver = capture(series_registered)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            standing, created, summary = register_for_series(collection, member)
    finally:
        series_registered.disconnect(receiver)

    assert created is True
    assert standing == SeriesRegistration.objects.get(series=collection, user=member)
    assert summary.registered == 2
    assert summary.total_occurrences == 2
    assert seats(member) == {first.pk, second.pk}
    assert past.pk not in seats(member)
    assert draft.pk not in seats(member)
    seat = EventRegistration.objects.get(event=first, user=member)
    assert seat.status == EventRegistration.Status.CONFIRMED
    assert seat.normalized_email == member.email
    assert is_series_seat(seat)
    assert seat.acquisition_metadata == {
        "source": SERIES_SEAT_SOURCE,
        "series_enrollment": SERIES_ENROLLMENT_REGISTRATION,
        "series_id": collection.pk,
    }
    # One announcement, after the seats are committed, carrying what was seated.
    assert len(received) == 1
    assert received[0]["series"] == collection
    assert received[0]["user"] == member
    assert {registration.event_id for registration in received[0]["registrations"]} == {
        first.pk,
        second.pk,
    }


def test_a_series_with_nothing_published_yet_takes_the_registration_and_seats_later():
    """Standing first, seats when the first session is published."""
    member = user()
    collection = series()
    draft = session(collection, 1, status="draft")

    _standing, created, summary = register_for_series(collection, member)

    assert created is True
    assert summary.registered == 0
    assert summary.total_occurrences == 0
    assert seats(member) == set()

    publish_event(draft)

    assert seats(member) == {draft.pk}
    assert (
        EventRegistration.objects.get(event=draft, user=member).acquisition_metadata[
            "series_enrollment"
        ]
        == SERIES_ENROLLMENT_OCCURRENCE
    )


@pytest.mark.parametrize("operation", ["publish", "attach"])
def test_reconciliation_seats_signup_invisible_to_occurrence_transaction(operation):
    member = user()
    collection = series()
    if operation == "publish":
        occurrence = session(collection, 1, status="draft")
        publish_event(occurrence)
    else:
        occurrence = session()
        attach_event_to_series(occurrence, collection)

    # Model the committed state after each transaction took its read: signup
    # saw no eligible occurrence, and publish/attach saw no standing row.
    SeriesRegistration.objects.create(series=collection, user=member)
    assert not seats(member)
    job = JobIntent.objects.get(handler="events.reconcile_series_occurrence")

    reconcile_series_occurrence_handler(None, job.payload)
    reconcile_series_occurrence_handler(None, job.payload)

    assert EventRegistration.objects.get(event=occurrence, user=member).status == (
        EventRegistration.Status.CONFIRMED
    )


@pytest.mark.django_db(transaction=True)
def test_publish_commits_during_standing_signup_on_postgresql(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks and read-committed snapshots")
    # The production queue submits out of process. Keep the durable intent,
    # then run it after the concurrent signup commits.
    monkeypatch.setattr("community_base.jobs.dispatch._best_effort_submit", lambda _: True)
    member = user()
    collection = series()
    occurrence = session(collection, 1, status="draft")
    observed_draft = ThreadEvent()
    publication_committed = ThreadEvent()
    eligible_occurrences = registration_service._eligible_occurrences

    def read_occurrences(series):
        events = eligible_occurrences(series)
        observed_draft.set()
        assert publication_committed.wait(timeout=10)
        return events

    def sign_up():
        try:
            return register_for_series(collection, member)
        finally:
            connections.close_all()

    monkeypatch.setattr(registration_service, "_eligible_occurrences", read_occurrences)
    with ThreadPoolExecutor(max_workers=1) as pool:
        signup = pool.submit(sign_up)
        try:
            assert observed_draft.wait(timeout=10)
            publish_event(occurrence)
            assert not seats(member)
        finally:
            publication_committed.set()
        _standing, created, summary = signup.result(timeout=10)

    assert created and summary.registered == 0
    job = JobIntent.objects.get(handler="events.reconcile_series_occurrence")
    reconcile_series_occurrence_handler(None, job.payload)
    assert seats(member) == {occurrence.pk}


@pytest.mark.django_db(transaction=True)
def test_publish_does_not_seat_a_concurrently_cancelled_subscription_on_postgresql(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks and read-committed snapshots")
    monkeypatch.setattr("community_base.jobs.dispatch._best_effort_submit", lambda _: True)
    member = user()
    collection = series()
    occurrence = session(collection, 1, status="draft")
    register_for_series(collection, member)
    cancellation_pending = ThreadEvent()
    publication_committed = ThreadEvent()

    def cancel():
        try:
            with transaction.atomic():
                cancel_series_registration(collection, member)
                cancellation_pending.set()
                assert publication_committed.wait(timeout=10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        cancellation = pool.submit(cancel)
        try:
            assert cancellation_pending.wait(timeout=10)
            publish_event(occurrence)
        finally:
            publication_committed.set()
        cancellation.result(timeout=10)

    job = JobIntent.objects.get(handler="events.reconcile_series_occurrence")
    reconcile_series_occurrence_handler(None, job.payload)
    assert not seats(member)


def test_explicit_occurrence_with_series_restores_only_the_requested_seat():
    member = user()
    collection = series()
    requested = session(collection, 1)
    skipped = session(collection, 2)
    register_for_series(collection, member)
    unregister_from_event(requested, member)
    unregister_from_event(skipped, member)

    summary = register_occurrence_with_series(member, requested)

    assert summary.registered == 1
    assert summary.opted_out == 1
    assert status_of(member, requested) == EventRegistration.Status.CONFIRMED
    assert status_of(member, skipped) == EventRegistration.Status.CANCELLED


def test_cancelling_new_series_preserves_seat_taken_before_occurrence_moved():
    member = user()
    old_series = series()
    new_series = EventSeries.objects.create(name="New series", cadence="none")
    occurrence = session(old_series, 1)
    register_for_series(old_series, member)
    register_for_series(new_series, member)
    attach_event_to_series(occurrence, new_series)

    summary = cancel_series_registration(new_series, member)

    assert summary.cancelled == 0
    assert status_of(member, occurrence) == EventRegistration.Status.CONFIRMED


def test_registration_rechecks_series_after_locking_occurrence(monkeypatch):
    member = user()
    original = series()
    new_series = EventSeries.objects.create(name="New series", cadence="none")
    stale_occurrence = session(original, 1)
    Event.objects.filter(pk=stale_occurrence.pk).update(event_series=new_series)
    monkeypatch.setattr(
        registration_service, "_eligible_occurrences", lambda _series: [stale_occurrence]
    )

    _standing, _created, summary = register_for_series(original, member)

    assert summary.registered == 0
    assert not seats(member)


def test_a_repeated_request_changes_nothing_the_member_decided_since(
    django_capture_on_commit_callbacks,
):
    """A second click or a replayed form is not a second registration."""
    member = user()
    collection = series()
    first = session(collection, 1)
    second = session(collection, 2)
    register_for_series(collection, member)
    # Since then: one session skipped, one seat cancelled by hand.
    unregister_from_event(second, member)
    EventRegistration.objects.filter(event=first, user=member).update(
        status=EventRegistration.Status.CANCELLED, cancelled_at=timezone.now()
    )
    received, receiver = capture(series_registered)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            standing, created, summary = register_for_series(collection, member)
    finally:
        series_registered.disconnect(receiver)

    assert created is False
    assert standing == SeriesRegistration.objects.get(series=collection, user=member)
    assert summary.registered == 0
    assert summary.opted_out == 1
    assert summary.already_registered == 1
    assert SeriesOccurrenceOptOut.objects.filter(event=second, user=member).exists()
    assert (
        EventRegistration.objects.get(event=first, user=member).status
        == EventRegistration.Status.CANCELLED
    )
    assert (
        EventRegistration.objects.get(event=second, user=member).status
        == EventRegistration.Status.CANCELLED
    )
    assert received == []


def status_of(member, item):
    return EventRegistration.objects.get(event=item, user=member).status


def test_a_seat_cancelled_before_the_series_registration_is_left_alone():
    """A fan-out never takes back a session the member cancelled; only they can."""
    member = user()
    collection = series()
    first = session(collection, 1)
    second = session(collection, 2)
    register_for_event(first, member)
    unregister_from_event(first, member)

    register_for_series(collection, member)

    assert status_of(member, first) == EventRegistration.Status.CANCELLED
    assert status_of(member, second) == EventRegistration.Status.CONFIRMED
    # The member's own click on that session is what registers them again.
    _registration, changed = register_for_event(first, member)
    assert changed is True
    assert status_of(member, first) == EventRegistration.Status.CONFIRMED


def test_a_session_added_later_seats_every_standing_registrant_once(
    django_capture_on_commit_callbacks,
):
    first_member = user("one@example.com")
    second_member = user("two@example.com")
    outsider = user("three@example.com")
    collection = series()
    first = session(collection, 1)
    register_for_series(collection, first_member)
    register_for_series(collection, second_member)
    register_for_event(first, outsider)
    draft = session(collection, 2, status="draft")
    received, receiver = capture(series_occurrence_enrolled)
    registered, register_receiver = capture(event_registered)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            published = publish_event(draft)
    finally:
        series_occurrence_enrolled.disconnect(receiver)
        event_registered.disconnect(register_receiver)

    assert seats(first_member) == {first.pk, published.pk}
    assert seats(second_member) == {first.pk, published.pk}
    # Someone registered for one session only is not a standing registrant.
    assert seats(outsider) == {first.pk}
    assert {value["user"] for value in received} == {first_member, second_member}
    assert all(value["event"] == published for value in received)
    assert all(is_series_seat(value["registration"]) for value in received)
    assert len(registered) == len(received)


def test_a_published_session_attached_later_seats_standing_registrants_too(
    django_capture_on_commit_callbacks,
):
    member = user()
    collection = series()
    register_for_series(collection, member)
    standalone = session(status="upcoming")

    with django_capture_on_commit_callbacks(execute=True):
        attach_event_to_series(standalone, collection)

    assert seats(member) == {standalone.pk}
    seat = EventRegistration.objects.get(event=standalone, user=member)
    assert seat.acquisition_metadata["series_enrollment"] == SERIES_ENROLLMENT_OCCURRENCE


def test_attaching_a_draft_seats_nobody_until_it_is_published():
    member = user()
    collection = series()
    register_for_series(collection, member)
    draft = session(status="draft")

    attach_event_to_series(draft, collection)
    assert seats(member) == set()

    publish_event(draft)
    assert seats(member) == {draft.pk}


def test_a_skipped_session_stays_skipped_when_it_is_added_again():
    member = user()
    collection = series()
    first = session(collection, 1)
    register_for_series(collection, member)
    unregister_from_event(first, member)

    summary = enroll_series_registrants_in_event(first)

    assert summary.opted_out == 1
    assert summary.registered == 0
    assert (
        EventRegistration.objects.get(event=first, user=member).status
        == EventRegistration.Status.CANCELLED
    )


def test_a_session_that_is_over_or_cancelled_seats_nobody():
    member = user()
    collection = series()
    register_for_series(collection, member)
    over = session(
        collection,
        1,
        start_datetime=timezone.now() - timedelta(hours=2),
        end_datetime=timezone.now() - timedelta(hours=1),
    )
    cancelled = session(collection, 2, status="cancelled")

    assert enroll_series_registrants_in_event(over).registered == 0
    assert enroll_series_registrants_in_event(cancelled).registered == 0
    assert seats(member) == set()


def test_the_gate_hook_holds_a_session_back_and_the_fan_out_carries_on(settings):
    """A site's own rule (a registration rule, room left) is part of eligibility."""
    member = user()
    collection = series()
    first = session(collection, 1)
    session(collection, 2, title="Invitation only")
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "EVENT_ENROLLMENT_GATE": lambda _user, event: event.title != "Invitation only",
    }

    _standing, _created, summary = register_for_series(collection, member)

    assert seats(member) == {first.pk}
    assert summary.registered == 1
    assert summary.no_access == 1


def test_an_occupied_session_is_held_back_through_the_gate_hook(settings):
    member = user()
    collection = series()
    first = session(collection, 1, max_participants=1)
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "EVENT_ENROLLMENT_GATE": lambda _user, event: (
            not EventRegistration.objects.filter(event=event).exists()
        ),
    }
    register_for_event(first, user("someone@example.com"))

    _standing, _created, summary = register_for_series(collection, member)

    assert seats(member) == set()
    assert summary.no_access == 1


def test_the_seater_hook_seats_with_the_sites_own_semantics(settings):
    member = user()
    collection = series()
    first = session(collection, 1)
    second = session(collection, 2)
    asked = []

    def seater(event, user_, *, enrollment):
        asked.append((event.pk, user_.pk, enrollment))
        if event == second:
            return None, False  # the site's own rule refused this one
        return register_for_event(event, user_)

    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, "EVENT_ENROLLMENT_SEATER": seater}

    _standing, _created, summary = register_for_series(collection, member)

    assert asked == [
        (first.pk, member.pk, SERIES_ENROLLMENT_REGISTRATION),
        (second.pk, member.pk, SERIES_ENROLLMENT_REGISTRATION),
    ]
    assert seats(member) == {first.pk}
    assert summary.registered == 1
    assert summary.no_access == 1


def test_two_registrations_at_once_leave_one_standing_row_and_one_seat_each():
    member = user()
    collection = series()
    first = session(collection, 1)

    register_for_series(collection, member)
    register_for_series(collection, member)

    assert SeriesRegistration.objects.filter(series=collection, user=member).count() == 1
    assert EventRegistration.objects.filter(event=first).count() == 1


def test_ending_the_registration_drops_future_sessions_and_keeps_the_rest(
    django_capture_on_commit_callbacks,
):
    member = user()
    collection = series()
    direct = session(collection, 1)
    via_series = session(collection, 2)
    skipped = session(collection, 3)
    attended = session(collection, 4)
    in_progress = session(collection, 6)
    past = session(
        collection,
        5,
        start_datetime=timezone.now() - timedelta(days=2),
        end_datetime=timezone.now() - timedelta(hours=1),
    )
    register_for_event(direct, member)
    register_for_event(attended, member)
    register_for_series(collection, member)
    unregister_from_event(skipped, member)
    now = timezone.now()
    Event.objects.filter(pk=in_progress.pk).update(
        start_datetime=now - timedelta(minutes=15), end_datetime=now + timedelta(minutes=45)
    )
    EventRegistration.objects.filter(event=attended, user=member).update(
        status=EventRegistration.Status.ATTENDED
    )
    # A session that has since ended, seated in its day by the series registration.
    past_seat = EventRegistration.objects.create(
        event=past,
        user=member,
        original_email=member.email,
        normalized_email=member.email,
        status=EventRegistration.Status.CONFIRMED,
        acquisition_metadata={"source": SERIES_SEAT_SOURCE},
    )
    before = {
        name: EventRegistration.objects.get(event=item, user=member).version
        for name, item in (("direct", direct), ("attended", attended))
    }
    received, receiver = capture(series_registration_cancelled)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            result = cancel_series_registration(collection, member)
    finally:
        series_registration_cancelled.disconnect(receiver)

    assert result.registered is True
    assert result.cancelled == 1
    assert not SeriesRegistration.objects.filter(series=collection, user=member).exists()
    assert not SeriesOccurrenceOptOut.objects.filter(series=collection, user=member).exists()
    assert status_of(member, via_series) == EventRegistration.Status.CANCELLED
    # Taken directly, so not the series registration's to cancel.
    assert status_of(member, direct) == EventRegistration.Status.CONFIRMED
    assert EventRegistration.objects.get(event=direct, user=member).version == before["direct"]
    # Already settled: skipped by the member, attended, or over.
    assert status_of(member, skipped) == EventRegistration.Status.CANCELLED
    assert status_of(member, attended) == EventRegistration.Status.ATTENDED
    assert status_of(member, in_progress) == EventRegistration.Status.CONFIRMED
    past_seat.refresh_from_db()
    assert past_seat.status == EventRegistration.Status.CONFIRMED
    assert len(received) == 1
    assert [seat.pk for seat in received[0]["cancelled"]] == [
        EventRegistration.objects.get(event=via_series, user=member).pk
    ]


def test_ending_a_registration_the_member_does_not_hold_changes_nothing():
    member = user()
    collection = series()

    result = cancel_series_registration(collection, member)

    assert result.registered is False
    assert result.cancelled == 0


def test_registering_again_after_ending_starts_clean(django_capture_on_commit_callbacks):
    member = user()
    collection = series()
    first = session(collection, 1)
    register_for_series(collection, member)
    unregister_from_event(first, member)
    cancel_series_registration(collection, member)
    assert SeriesOccurrenceOptOut.objects.filter(user=member).exists() is False
    received, receiver = capture(series_registered)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            standing, created, summary = register_for_series(collection, member)
    finally:
        series_registered.disconnect(receiver)

    assert created is True
    # The skipped session keeps its cancelled seat: a fan-out never takes it back.
    assert summary.registered == 0
    assert summary.already_registered == 1
    assert standing == SeriesRegistration.objects.get(series=collection, user=member)
    assert len(received) == 1


def test_the_releaser_hook_ends_the_seats_the_sites_way(settings):
    member = user()
    collection = series()
    via_series = session(collection, 1)
    register_for_series(collection, member)
    seat = EventRegistration.objects.get(event=via_series, user=member)
    released = []

    def releaser(registration):
        released.append(registration.pk)
        registration.delete()
        return True

    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, "EVENT_SEAT_RELEASER": releaser}

    result = cancel_series_registration(collection, member)

    assert result.cancelled == 1
    assert released == [seat.pk]
    assert not EventRegistration.objects.filter(pk=seat.pk).exists()


# ---------------------------------------------------------------------------
# The package's own series page
# ---------------------------------------------------------------------------


def test_the_series_page_offers_all_sessions_then_the_registered_state(client):
    from django.urls import reverse

    member = user()
    collection = series()
    first = session(collection, 1)
    page = collection.get_absolute_url()
    register = reverse(
        "event_series_register", kwargs={"series_id": collection.pk, "slug": collection.slug}
    )
    cancel = reverse(
        "event_series_cancel", kwargs={"series_id": collection.pk, "slug": collection.slug}
    )

    anonymous = client.get(page)
    assert anonymous.status_code == 200
    assert b"Register for all sessions" not in anonymous.content
    assert client.post(register).status_code == 403
    assert client.post(cancel).status_code == 403

    client.force_login(member)
    offered = client.get(page)
    assert b"Register for all sessions" in offered.content
    assert b"Cancel series registration" not in offered.content

    assert client.post(register).status_code == 302

    registered = client.get(page)
    body = registered.content
    assert b"Cancel series registration" in body
    assert b"Register for all sessions" not in body
    assert b"New sessions are added to your registration" in body
    assert b"Registered" in body
    # A repeated POST is harmless and stays on the registered page.
    assert client.post(register).status_code == 302
    assert SeriesRegistration.objects.filter(series=collection, user=member).count() == 1
    assert EventRegistration.objects.filter(event=first, user=member).count() == 1

    assert client.post(cancel).status_code == 302
    assert not SeriesRegistration.objects.filter(series=collection, user=member).exists()
    assert status_of(member, first) == EventRegistration.Status.CANCELLED

    back = client.get(page)
    assert b"Register for all sessions" in back.content
    assert b"Cancel series registration" not in back.content


def test_a_member_who_is_not_registered_cannot_cancel(client):
    from django.urls import reverse

    collection = series()
    session(collection, 1)
    client.force_login(user())
    response = client.post(
        reverse(
            "event_series_cancel", kwargs={"series_id": collection.pk, "slug": collection.slug}
        ),
        follow=True,
    )
    assert response.status_code == 200
    assert b"You are not registered for this series." in response.content


def test_an_audience_without_a_mailer_is_a_configuration_error(settings):
    from community_base.events import checks

    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "EVENT_SERIES_AUDIENCE_PROVIDER": lambda _series, _event: (),
    }
    assert [message.id for message in checks.check_audience_invitation_hooks(None)] == [
        "community_base.events.E001"
    ]
    settings.COMMUNITY_BASE = {**settings.COMMUNITY_BASE, "EVENT_SERIES_AUDIENCE_PROVIDER": None}
    assert checks.check_audience_invitation_hooks(None) == []


def test_rejoining_restores_series_cancelled_seat_without_overriding_individual_skip():
    member = user()
    collection = series()
    first = session(collection, 1)
    skipped = session(collection, 2)
    register_for_series(collection, member)
    unregister_from_event(skipped, member)
    cancel_series_registration(collection, member)

    _standing, created, summary = register_for_series(collection, member)

    assert created is True
    assert summary.registered == 1
    assert status_of(member, first) == EventRegistration.Status.CONFIRMED
    assert status_of(member, skipped) == EventRegistration.Status.CANCELLED
