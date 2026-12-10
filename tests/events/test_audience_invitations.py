"""Derived audiences are invited once per session, by a session joining its series."""

import json
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse
from django.utils import timezone

from community_base.events import jobs
from community_base.events.audiences import (
    INVITE_AUDIENCES_HANDLER,
    AudienceRecipient,
    SeriesAudience,
    invite_linked_audiences,
    queue_audience_invitations,
    record_invitation_outcome,
)
from community_base.events.models import (
    Event,
    EventAudienceInvitation,
    EventRegistration,
    EventSeries,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.events.registration import (
    register_for_event,
    register_for_series,
    unregister_from_event,
)
from community_base.events.series_sync import reconcile_events_into_series
from community_base.events.services import attach_event_to_series, publish_event
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import PermanentJobError
from community_base.mail import send
from community_base.mail.models import EmailDelivery

pytestmark = pytest.mark.django_db


def user(email):
    return get_user_model().objects.create_user(email=email)


def series(**values):
    values.setdefault("name", "MediaGen")
    values.setdefault("cadence", "none")
    return EventSeries.objects.create(**values)


def session(collection=None, *, days=3, status="upcoming", title="Session"):
    return Event.objects.create(
        title=title,
        event_series=collection,
        series_position=None,
        status=status,
        start_datetime=timezone.now() + timedelta(days=days),
        end_datetime=timezone.now() + timedelta(days=days, hours=1),
    )


class Mailer:
    """A site's mailer: records one durable delivery per invitation and settles it."""

    def __init__(self):
        self.calls = []

    def __call__(self, event, invitations):
        self.calls.append((event.pk, [row.pk for row in invitations]))
        for invitation in invitations:
            delivery = send(
                "events.session_invitation",
                invitation.recipient_email,
                dict(invitation.context),
                f"session-invitation:{invitation.pk}",
                category="events",
            )
            record_invitation_outcome(
                invitation,
                status=EventAudienceInvitation.Status.QUEUED,
                delivery=delivery,
            )


@pytest.fixture
def invited(settings):
    """A site that reaches one audience of each series and mails what it invites."""
    mailer = Mailer()
    cohorts = {}

    def provider(collection, _event):
        return cohorts.get(collection.pk, ())

    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "EVENT_SERIES_AUDIENCE_PROVIDER": provider,
        "EVENT_AUDIENCE_INVITATION_MAILER": mailer,
    }
    return mailer, cohorts


def audience(*emails, key="cohort:1"):
    return (
        SeriesAudience(
            key=key,
            label="MediaGen, cohort 2026",
            recipients=[AudienceRecipient(email, {"course_title": "MediaGen"}) for email in emails],
        ),
    )


def queued(event):
    """The invitation job queued for ``event``, or ``None``."""
    intent = JobIntent.objects.filter(handler=INVITE_AUDIENCES_HANDLER).last()
    if intent is None or intent.payload.get("event_id") != event.pk:
        return None
    return intent


def run(intent):
    jobs.invite_audiences_handler(None, intent.payload)


def invited_emails(event):
    return set(
        EventAudienceInvitation.objects.filter(event=event).values_list(
            "recipient_email", flat=True
        )
    )


def test_without_a_provider_publishing_a_session_queues_nothing(settings):
    collection = series()
    draft = session(collection, status="draft")

    publish_event(draft)

    assert not JobIntent.objects.filter(handler=INVITE_AUDIENCES_HANDLER).exists()


def test_a_provider_without_a_mailer_queues_nothing(settings):
    collection = series()
    draft = session(collection, status="draft")
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "EVENT_SERIES_AUDIENCE_PROVIDER": lambda _series, _event: audience("learner@example.com"),
    }

    publish_event(draft)

    assert not JobIntent.objects.filter(handler=INVITE_AUDIENCES_HANDLER).exists()
    assert not EventAudienceInvitation.objects.exists()


def test_publishing_a_session_invites_the_audience_once_each(invited):
    mailer, cohorts = invited
    collection = series()
    first = session(collection)
    draft = session(collection, status="draft", title="New session")
    cohorts[collection.pk] = audience(
        "Earlier@example.com ", "later@example.com", "again@example.com", "Earlier@example.com"
    )

    publish_event(draft)

    intent = queued(draft)
    assert intent is not None
    assert intent.payload == {"event_id": draft.pk, "series_id": collection.pk}
    # The job, not the publish, invites: nothing is written before it runs.
    assert not EventAudienceInvitation.objects.exists()

    run(intent)

    rows = {row.recipient_email: row for row in EventAudienceInvitation.objects.all()}
    # One row per person, whatever the case they were named in.
    assert set(rows) == {"earlier@example.com", "later@example.com", "again@example.com"}
    assert {row.audience_key for row in rows.values()} == {"cohort:1"}
    assert {row.audience_label for row in rows.values()} == {"MediaGen, cohort 2026"}
    assert [row.context for row in rows.values()] == [{"course_title": "MediaGen"}] * 3
    assert {row.status for row in rows.values()} == {EventAudienceInvitation.Status.QUEUED}
    assert EmailDelivery.objects.filter(purpose="events.session_invitation").count() == 3
    assert all(row.delivery_id for row in rows.values())
    assert mailer.calls == [
        (
            draft.pk,
            [
                rows["earlier@example.com"].pk,
                rows["later@example.com"].pk,
                rows["again@example.com"].pk,
            ],
        )
    ]
    # A session that was already published when the audience was named is not announced.
    assert not EventAudienceInvitation.objects.filter(event=first).exists()


def test_a_rerun_of_the_job_invites_nobody_twice(invited):
    _mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    cohorts[collection.pk] = audience("learner@example.com")
    publish_event(draft)
    intent = queued(draft)
    run(intent)

    run(intent)

    assert EventAudienceInvitation.objects.count() == 1
    assert EmailDelivery.objects.filter(purpose="events.session_invitation").count() == 1


def test_publishing_again_queues_the_same_job_not_a_second_one(invited):
    _mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    cohorts[collection.pk] = audience("learner@example.com")
    publish_event(draft)

    publish_event(draft)

    assert JobIntent.objects.filter(handler=INVITE_AUDIENCES_HANDLER).count() == 1


@pytest.mark.parametrize("has_publication_stamp", [True, False])
def test_publishing_already_announced_session_does_not_create_new_invitation_job(
    invited, has_publication_stamp
):
    _mailer, cohorts = invited
    collection = series()
    occurrence = session(collection)
    if has_publication_stamp:
        Event.objects.filter(pk=occurrence.pk).update(published_at=timezone.now())
    cohorts[collection.pk] = audience("learner@example.com")

    publish_event(occurrence)

    assert queued(occurrence) is None


def test_reconciliation_seats_standing_signup_before_course_audience_is_invited(invited):
    _mailer, cohorts = invited
    collection = series()
    occurrence = session(collection, status="draft")
    overlapping = user("member@example.com")
    cohorts[collection.pk] = audience("MEMBER@example.com", "cohort-only@example.com")
    publish_event(occurrence)
    # Signup commits after publication's inline enrollment pass.
    SeriesRegistration.objects.create(series=collection, user=overlapping)

    run(queued(occurrence))

    assert EventRegistration.objects.get(event=occurrence, user=overlapping).status == (
        EventRegistration.Status.CONFIRMED
    )
    assert invited_emails(occurrence) == {"cohort-only@example.com"}


def test_standing_registration_without_a_seat_still_gets_one_invitation(invited, settings):
    mailer, cohorts = invited
    collection = series()
    occurrence = session(collection, status="draft")
    member = user("standing@example.com")
    expired = user("expired@example.com")
    skipped = user("skipped@example.com")
    for account in (member, expired, skipped):
        register_for_series(collection, account)
    EventRegistration.objects.create(
        event=occurrence,
        user=expired,
        original_email=expired.email,
        normalized_email=expired.email,
        status=EventRegistration.Status.EXPIRED,
    )
    SeriesOccurrenceOptOut.objects.create(series=collection, event=occurrence, user=skipped)
    cohorts[collection.pk] = (
        SeriesAudience(
            key="cohort:1",
            recipients=[
                AudienceRecipient(member.email, user_id=member.pk),
                AudienceRecipient(member.email.upper()),
                AudienceRecipient(expired.email),
                AudienceRecipient("alias@example.com", user_id=skipped.pk),
            ],
        ),
    )
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "EVENT_ENROLLMENT_GATE": lambda _user, _event: False,
    }

    publish_event(occurrence)
    run(queued(occurrence))
    run(queued(occurrence))

    assert not EventRegistration.objects.filter(event=occurrence, user=member).exists()
    assert invited_emails(occurrence) == {member.email, expired.email}
    assert EmailDelivery.objects.filter(purpose="events.session_invitation").count() == 2
    assert len(mailer.calls) == 1


@pytest.mark.parametrize("surface", ["api", "studio"])
@pytest.mark.parametrize("operation", ["publish", "attach"])
def test_operator_event_edit_triggers_invitation_for_a_new_occurrence(
    client, invited, surface, operation
):
    _mailer, cohorts = invited
    staff = user("staff@example.com")
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    client.force_login(staff)
    collection = series()
    occurrence = session(status="draft" if operation == "publish" else "upcoming")
    cohorts[collection.pk] = audience("learner@example.com")
    change = {"event_series": collection.pk, "series_position": 1, "status": "upcoming"}

    if surface == "api":
        response = client.patch(
            f"/api/v1/events/{occurrence.pk}", json.dumps(change), content_type="application/json"
        )
        assert response.status_code == 200
    else:
        response = client.post(
            reverse("events_studio_edit", kwargs={"event_id": occurrence.pk}),
            {
                **change,
                "title": occurrence.title,
                "slug": occurrence.slug,
                "kind": occurrence.kind,
                "platform": occurrence.platform,
                "start_datetime": occurrence.start_datetime.isoformat(),
                "timezone": "UTC",
                "required_level": 0,
            },
        )
        assert response.status_code == 302

    run(queued(occurrence))
    assert invited_emails(occurrence) == {"learner@example.com"}


def test_nobody_is_invited_to_a_session_they_are_already_part_of(invited):
    """A seat, occurrence cancellation, or explicit opt-out covers the recipient."""
    _mailer, cohorts = invited
    collection = series()
    first = session(collection)
    seated = user("seated@example.com")
    cancelled = user("cancelled@example.com")
    standing = user("standing@example.com")
    skipped = user("skipped@example.com")
    draft = session(collection, status="draft")
    # Seats the session already carries, as a direct registration or an import left them.
    for member, status in (
        (seated, EventRegistration.Status.CONFIRMED),
        (cancelled, EventRegistration.Status.CANCELLED),
    ):
        EventRegistration.objects.create(
            event=draft,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=status,
        )
    # Two standing registrants; one of them asked to skip this session.
    register_for_series(collection, standing)
    register_for_series(collection, skipped)
    unregister_from_event(first, skipped)
    SeriesOccurrenceOptOut.objects.create(series=collection, event=draft, user=skipped)
    cohorts[collection.pk] = audience(
        "Seated@example.com",
        "cancelled@example.com",
        "standing@example.com",
        "skipped@example.com",
        "course-only@example.com",
    )

    publish_event(draft)
    run(queued(draft))

    # Publication seated the standing registrant. The course-only member is
    # the only recipient without a seat, cancellation or opt-out.
    assert invited_emails(draft) == {"course-only@example.com"}


def test_a_seat_taken_between_the_publish_and_the_job_cancels_the_invitation(invited):
    """The audience is read when the job runs, so a signup in between wins."""
    mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    cohorts[collection.pk] = audience("quick@example.com", "course-only@example.com")
    publish_event(draft)
    intent = queued(draft)
    register_for_event(draft, user("Quick@Example.com"))

    run(intent)

    assert invited_emails(draft) == {"course-only@example.com"}
    assert len(mailer.calls) == 1


def test_one_person_in_two_audiences_is_invited_once(invited):
    _mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    cohorts[collection.pk] = (
        *audience("both@example.com", "one@example.com", key="cohort:1"),
        *audience("Both@example.com", "two@example.com", key="cohort:2"),
    )

    publish_event(draft)
    run(queued(draft))

    assert invited_emails(draft) == {"both@example.com", "one@example.com", "two@example.com"}
    assert EventAudienceInvitation.objects.get(recipient_email="both@example.com").audience_key == (
        "cohort:1"
    )


def test_a_session_attached_after_it_was_published_is_invited_too(invited):
    mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com")
    standalone = session()

    attach_event_to_series(standalone, collection)
    run(queued(standalone))

    assert invited_emails(standalone) == {"learner@example.com"}
    assert mailer.calls == [(standalone.pk, [EventAudienceInvitation.objects.get().pk])]


def test_attaching_a_draft_waits_for_its_publish(invited):
    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com")
    draft = session(status="draft")

    attach_event_to_series(draft, collection)
    assert queued(draft) is None

    publish_event(draft)
    run(queued(draft))
    assert invited_emails(draft) == {"learner@example.com"}
    assert JobIntent.objects.filter(handler=INVITE_AUDIENCES_HANDLER).count() == 1


def test_a_session_that_is_over_is_never_invited(invited):
    """Nothing is announced for a session that already happened, whenever it runs."""
    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com")
    over = Event.objects.create(
        title="Long gone",
        status="draft",
        start_datetime=timezone.now() - timedelta(days=2),
        end_datetime=timezone.now() - timedelta(days=2, hours=-1),
    )
    attach_event_to_series(over, collection)

    assert queued(over) is None
    # And should a job from an earlier attach reach it after it ended.
    assert invite_linked_audiences(over.pk, series_id=collection.pk).reason == "not_upcoming"
    assert not EventAudienceInvitation.objects.exists()


def test_a_session_archived_before_the_job_runs_is_not_invited(invited):
    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com")
    draft = session(collection, status="draft")
    publish_event(draft)
    Event.objects.filter(pk=draft.pk).update(status="archived")

    run(queued(draft))

    assert not EventAudienceInvitation.objects.exists()


def test_a_series_linked_in_bulk_by_a_backfill_invites_nobody(invited):
    """The backfill and the cohort-assignment reconcile announce nothing."""
    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com")
    published = session()
    draft = session(title="Draft", status="draft")

    report = reconcile_events_into_series(
        series_model=EventSeries,
        event_model=Event,
        events=[published, draft],
        series_name=collection.name,
        series_slug=collection.slug,
        existing_series=collection,
    )

    assert report.linked_count == 2
    assert queued(published) is None
    assert not JobIntent.objects.filter(handler=INVITE_AUDIENCES_HANDLER).exists()


def test_a_job_for_another_series_invites_nobody(invited):
    _mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    publish_event(draft)
    intent = queued(draft)
    other = series(name="Other")

    invite_linked_audiences(draft.pk, series_id=other.pk)

    assert intent is not None
    assert not EventAudienceInvitation.objects.exists()


def test_a_failed_mail_leaves_no_invitation_behind(invited):
    """A mailer that fails is a job to retry, never a half-invited session."""

    def broken_mailer(event, invitations):
        raise RuntimeError("mail is down")

    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com", "other@example.com")
    draft = session(collection, status="draft")
    publish_event(draft)
    from community_base.events import audiences

    original = audiences.invitation_mailer
    try:
        audiences.invitation_mailer = lambda: broken_mailer
        with pytest.raises(RuntimeError, match="mail is down"):
            run(queued(draft))
    finally:
        audiences.invitation_mailer = original

    assert not EventAudienceInvitation.objects.exists()
    assert not EmailDelivery.objects.exists()


def test_a_mailer_that_leaves_an_invitation_unsettled_undoes_the_run(invited):
    def forgetful_mailer(event, invitations):
        record_invitation_outcome(invitations[0], status=EventAudienceInvitation.Status.QUEUED)

    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com", "other@example.com")
    draft = session(collection, status="draft")
    publish_event(draft)
    from community_base.events import audiences

    original = audiences.invitation_mailer
    try:
        audiences.invitation_mailer = lambda: forgetful_mailer
        with pytest.raises(PermanentJobError) as caught:
            run(queued(draft))
    finally:
        audiences.invitation_mailer = original
    assert caught.value.code == "event_audience_invitation_misconfigured"

    assert not EventAudienceInvitation.objects.exists()


def test_the_job_refuses_a_misconfigured_provider_and_does_not_retry(invited):
    _mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    cohorts[collection.pk] = {"not": "an audience"}
    publish_event(draft)

    with pytest.raises(PermanentJobError) as caught:
        run(queued(draft))

    assert caught.value.code == "event_audience_invitation_misconfigured"
    assert not EventAudienceInvitation.objects.exists()


def test_an_audience_key_must_be_safe(invited):
    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = audience("learner@example.com", key="has space")

    with pytest.raises(ImproperlyConfigured):
        invite_linked_audiences(session(collection).pk, series_id=collection.pk)


def test_an_audience_larger_than_the_limit_is_refused_not_mailed(invited):
    from community_base.events import audiences

    _mailer, cohorts = invited
    collection = series()
    cohorts[collection.pk] = (
        SeriesAudience(
            key="cohort:1",
            recipients=(AudienceRecipient(f"learner{number}@example.com") for number in range(5)),
        ),
    )
    original = audiences.MAX_AUDIENCE_RECIPIENTS
    try:
        audiences.MAX_AUDIENCE_RECIPIENTS = 4
        with pytest.raises(ImproperlyConfigured):
            invite_linked_audiences(session(collection).pk, series_id=collection.pk)
    finally:
        audiences.MAX_AUDIENCE_RECIPIENTS = original
    assert not EventAudienceInvitation.objects.exists()


def test_an_address_that_cannot_be_mailed_is_skipped_and_counted(invited):
    _mailer, cohorts = invited
    collection = series()
    draft = session(collection, status="draft")
    cohorts[collection.pk] = (
        SeriesAudience(
            key="cohort:1",
            recipients=[
                AudienceRecipient("learner@example.com"),
                AudienceRecipient("not-an-address"),
                AudienceRecipient(""),
                AudienceRecipient("ok@example.com", {"bad": {1, 2}}),
            ],
        ),
    )
    publish_event(draft)

    report = invite_linked_audiences(draft.pk, series_id=collection.pk)

    assert invited_emails(draft) == {"learner@example.com"}
    assert report.invalid == 3
    assert report.invited == 1


def test_a_missing_session_is_a_finished_job(invited):
    _mailer, _cohorts = invited

    report = invite_linked_audiences(999999, series_id=1)

    assert report.reason == "event_missing"


def test_the_job_payload_holds_ids_only():
    with pytest.raises(PermanentJobError):
        jobs.invite_audiences_handler(None, {"event_id": 1})
    with pytest.raises(PermanentJobError):
        jobs.invite_audiences_handler(None, {"event_id": 1, "series_id": "one"})
    with pytest.raises(PermanentJobError):
        jobs.invite_audiences_handler(None, {"event_id": True, "series_id": 1})


def test_queueing_outside_a_series_or_for_a_past_session_does_nothing(invited):
    _mailer, _cohorts = invited

    assert queue_audience_invitations(session()) is False
    past = Event.objects.create(
        title="Over",
        status="upcoming",
        start_datetime=timezone.now() - timedelta(hours=3),
        end_datetime=timezone.now() - timedelta(hours=2),
    )
    assert queue_audience_invitations(past) is False
    assert not JobIntent.objects.exists()


def test_an_outcome_cannot_be_pending():
    row = EventAudienceInvitation.objects.create(
        event=session(), audience_key="cohort:1", recipient_email="learner@example.com"
    )
    with pytest.raises(ValueError):
        record_invitation_outcome(row, status=EventAudienceInvitation.Status.PENDING)
