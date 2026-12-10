"""Derived audiences of a series, invited once to each session that joins it.

A ``SeriesRegistration`` seats a member.  A course is different: its registrants
did not ask for the sessions, so they are invited, not seated, and registering
stays their own choice.  A site names the audiences a series reaches through
``COMMUNITY_BASE["EVENT_SERIES_AUDIENCE_PROVIDER"]`` (for DataTalks.Club the
confirmed registrants of the cohort the series belongs to); the package owns
everything else:

- the trigger: only a session that is still to come joining a series, by being
  published or by being attached.  Nothing runs for a session that is over, was
  announced before this existed, or is linked in bulk by a backfill;
- the record: one ``EventAudienceInvitation`` row per person and session, unique
  in the database, so a retry, a replay or a second audience never invites twice;
- the overlap: nobody is invited to a session they already hold a seat for or
  explicitly skipped. A standing registration can have no seat for a session;
  it does not, by itself, replace an invitation;
- the retry: the work is one durable job per session and series, and the site's
  mailer runs inside its transaction, so a failure leaves no half-invited state.

The package sends nothing itself.  ``COMMUNITY_BASE["EVENT_AUDIENCE_INVITATION_MAILER"]``
records the site's mail for the invitations it is given and settles each one
with :func:`record_invitation_outcome`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from community_base.events.models import (
    Event,
    EventAudienceInvitation,
    EventRegistration,
    SeriesOccurrenceOptOut,
)
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.kernel.hooks import configured_callable

logger = logging.getLogger(__name__)

#: The durable job that invites a session's audiences, once per session and series.
INVITE_AUDIENCES_HANDLER = "events.invite_audiences"
#: An audience key: stable, and safe inside a job key and a log line.
AUDIENCE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
#: A provider naming more people than this is refused, not mailed.  A series
#: reaches a course cohort, not a contact list; a runaway query must not turn
#: one publish into a campaign.
MAX_AUDIENCE_RECIPIENTS = 20_000
_SEAT_OR_CANCELLATION = (
    EventRegistration.Status.PENDING_VERIFICATION,
    EventRegistration.Status.CONFIRMED,
    EventRegistration.Status.ATTENDED,
    EventRegistration.Status.NO_SHOW,
    EventRegistration.Status.CANCELLED,
)


@dataclass(frozen=True)
class AudienceRecipient:
    """One person a derived audience reaches: an address and the mail's own context."""

    email: str
    context: Mapping[str, Any] = field(default_factory=dict)
    user_id: int | str | UUID | None = None


@dataclass(frozen=True)
class SeriesAudience:
    """One derived audience of a series; ``key`` names it and must stay stable."""

    key: str
    recipients: Iterable[AudienceRecipient]
    label: str = ""


@dataclass
class InvitationReport:
    """What one invitation run did.  Counts only: never an address."""

    event_id: int | None = None
    #: ``""`` when invitations were written, else why none were.
    reason: str = ""
    invited: int = 0
    already_seated: int = 0
    already_invited: int = 0
    invalid: int = 0


def audience_provider():
    """The site's audience provider, or ``None`` where series reach no audience."""
    return configured_callable("EVENT_SERIES_AUDIENCE_PROVIDER")


def invitation_mailer():
    """The site's invitation mailer, or ``None``."""
    return configured_callable("EVENT_AUDIENCE_INVITATION_MAILER")


def invitations_configured() -> bool:
    return audience_provider() is not None and invitation_mailer() is not None


def queue_audience_invitations(event) -> bool:
    """Inside the transaction a session joins its series in: queue its invitations.

    One durable job per session and series.  A repeated call (the session is
    attached again, a draft is published after an attach) finds the same job and
    queues nothing more.  Returns whether a job covers the session, including
    on a retry. Only sessions that have yet to start can trigger an invitation.
    """
    if (
        event.event_series_id is None
        or not event.is_upcoming
        or event.start_datetime <= timezone.now()
    ):
        return False
    if not invitations_configured():
        return False
    dispatch_after_commit(
        INVITE_AUDIENCES_HANDLER,
        f"{INVITE_AUDIENCES_HANDLER}:{event.pk}:{event.event_series_id}",
        {"event_id": event.pk, "series_id": event.event_series_id},
    )
    return True


def record_invitation_outcome(invitation, *, status, delivery=None, reason=""):
    """Store what happened to one invitation; the mailer calls this once per row."""
    if status == EventAudienceInvitation.Status.PENDING:
        raise ValueError("an invitation outcome cannot be pending")
    invitation.status = status
    invitation.reason = str(reason)[:128]
    invitation.delivery = delivery
    invitation.save(update_fields=("status", "reason", "delivery", "updated_at"))


def _linked_audiences(series, event):
    """``(key, label, recipients)`` per audience, recipients read once and validated.

    The provider may hand back a generator, so its recipients are read here, in
    full, before anything is written.
    """
    provider = audience_provider()
    if provider is None:
        return ()
    linked = []
    total = 0
    for audience in provider(series, event) or ():
        if not isinstance(audience, SeriesAudience):
            raise ImproperlyConfigured("Event series audience provider must return SeriesAudience.")
        if not isinstance(audience.key, str) or not AUDIENCE_KEY_PATTERN.fullmatch(audience.key):
            raise ImproperlyConfigured("Event series audience key is invalid.")
        linked.append((audience.key, str(audience.label or "")[:300], tuple(audience.recipients)))
        total += len(linked[-1][2])
    if total > MAX_AUDIENCE_RECIPIENTS:
        raise ImproperlyConfigured("Event series audience is larger than the allowed maximum.")
    return tuple(linked)


def _usable_recipients(recipients):
    """Normalized address, context, and optional account ID for each usable recipient."""
    rows = []
    invalid = 0
    for recipient in recipients:
        if not isinstance(recipient, AudienceRecipient) or not isinstance(recipient.email, str):
            invalid += 1
            continue
        if recipient.user_id is not None and not isinstance(recipient.user_id, (int, str, UUID)):
            invalid += 1
            continue
        email = recipient.email.strip().lower()
        try:
            validate_email(email)
            context = dict(recipient.context)
            json.dumps(context, allow_nan=False)
        except (ValidationError, TypeError, ValueError):
            invalid += 1
            continue
        rows.append((email, context, recipient.user_id))
    return rows, invalid


def occurrence_invitation_exclusions(event) -> tuple[set[str], set[int | str | UUID]]:
    """Addresses and accounts covered by a seat or explicit session cancellation or skip."""
    addresses = set()
    accounts = set()
    seats = event.registrations.filter(status__in=_SEAT_OR_CANCELLATION).values_list(
        "user_id", "user__email", "normalized_email"
    )
    for user_id, account_email, seat_email in seats:
        if user_id is not None:
            accounts.add(user_id)
        addresses.update(email.strip().lower() for email in (account_email, seat_email) if email)
    skips = SeriesOccurrenceOptOut.objects.filter(event=event).values_list("user_id", "user__email")
    for user_id, email in skips:
        accounts.add(user_id)
        if email:
            addresses.add(email.strip().lower())
    return addresses, accounts


@transaction.atomic
def invite_linked_audiences(event_id, *, series_id=None) -> InvitationReport:
    """Invite every derived audience of the event's series to the event, once each.

    The body of the ``events.invite_audiences`` job. It reads current seats,
    skips and previous invitations, writes the missing invitations, and hands
    those to the site's mailer in the same transaction.
    """
    try:
        event = (
            Event.objects.select_for_update(of=("self",))
            .select_related("event_series")
            .get(pk=event_id)
        )
    except Event.DoesNotExist:
        return InvitationReport(reason="event_missing")
    series = event.event_series
    if series is None or (series_id is not None and series.pk != series_id):
        return InvitationReport(event_id=event.pk, reason="not_in_series")
    if not event.is_upcoming or event.start_datetime <= timezone.now():
        return InvitationReport(event_id=event.pk, reason="not_upcoming")
    mailer = invitation_mailer()
    if mailer is None:
        return InvitationReport(event_id=event.pk, reason="not_configured")

    excluded_emails, excluded_accounts = occurrence_invitation_exclusions(event)
    invited = set(
        EventAudienceInvitation.objects.filter(event=event).values_list(
            "recipient_email", flat=True
        )
    )

    report = InvitationReport(event_id=event.pk)
    created = []
    considered = set()
    for key, label, recipients in _linked_audiences(series, event):
        rows, invalid = _usable_recipients(recipients)
        report.invalid += invalid
        for email, context, user_id in rows:
            if email in considered:
                continue
            considered.add(email)
            if email in excluded_emails or user_id in excluded_accounts:
                report.already_seated += 1
            elif email in invited:
                report.already_invited += 1
            else:
                created.append(
                    EventAudienceInvitation.objects.create(
                        event=event,
                        audience_key=key,
                        audience_label=label,
                        recipient_email=email,
                        context=context,
                    )
                )
                invited.add(email)
    report.invited = len(created)
    if not created:
        return report

    mailer(event, created)
    unsettled = EventAudienceInvitation.objects.filter(
        pk__in=[row.pk for row in created], status=EventAudienceInvitation.Status.PENDING
    ).count()
    if unsettled:
        # A mailer that leaves a row pending would strand it: no later run picks
        # it up.  Undo the whole run rather than keep a half-invited session.
        raise ImproperlyConfigured(
            "Event audience invitation mailer left invitations without an outcome."
        )
    logger.info(
        "event_audience_invited",
        extra={
            "event_id": event.pk,
            "series_id": series.pk,
            "invited": report.invited,
            "already_seated": report.already_seated,
            "already_invited": report.already_invited,
            "invalid": report.invalid,
        },
    )
    return report
