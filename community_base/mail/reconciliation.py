from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from django.db import transaction
from django.utils.dateparse import parse_datetime

from community_base.mail.callbacks import apply_callback
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import (
    MESSAGES_PAGE_LIMIT,
    RelayMailClient,
    RelayMailError,
    configured_client,
)

STATUS_STATES = {
    "queued": EmailDelivery.State.QUEUED,
    "retrying": EmailDelivery.State.RETRYABLE,
    "retryable": EmailDelivery.State.RETRYABLE,
    "sent": EmailDelivery.State.PROVIDER_ACCEPTED,
    "provider_accepted": EmailDelivery.State.PROVIDER_ACCEPTED,
    "delivered": EmailDelivery.State.DELIVERED,
    "ambiguous": EmailDelivery.State.AMBIGUOUS,
    "skipped": EmailDelivery.State.SUPPRESSED,
    "suppressed": EmailDelivery.State.SUPPRESSED,
    "failed": EmailDelivery.State.DEAD,
    "dead": EmailDelivery.State.DEAD,
    "bounced": EmailDelivery.State.HARD_BOUNCED,
    "hard_bounced": EmailDelivery.State.HARD_BOUNCED,
    "complained": EmailDelivery.State.COMPLAINED,
}

# A caller that sets no bound still returns.
DEFAULT_MAX_PAGES = 50


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    received: int
    matched: int
    changed: int
    missing: int
    # Relay's own `updated_at` for the last message read. It is the `since`
    # that reads on from where this read stopped.
    through: datetime | None = None
    # False when Relay may hold more messages for the window than this call
    # read, because a budget ran out first.
    exhausted: bool = True


def reconcile_deliveries(
    since: datetime,
    *,
    client: RelayMailClient | None = None,
    max_pages: int | None = None,
    max_seconds: float | None = None,
) -> ReconciliationResult:
    """Apply what Relay reports to every local delivery it has moved.

    Relay answers oldest first and caps one answer at `MESSAGES_PAGE_LIMIT`
    rows. It has no cursor, so a long window is read a page at a time, each
    request starting from the `updated_at` of the row before it.
    """
    reader = client or configured_client()
    pages = DEFAULT_MAX_PAGES if max_pages is None else max_pages
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
        raise ValueError("max pages must be a positive integer")
    started = time.monotonic()
    received = matched = changed = missing = 0
    cursor = since
    through: datetime | None = None
    # Relay's filter includes `since`, so the rows sharing the timestamp at
    # the edge of a page come back in the next one.
    boundary: str | None = None
    read_at_boundary: set[str] = set()
    exhausted = False
    for page_number in range(pages):
        if page_number and _spent(started, max_seconds):
            break
        page = reader.messages_since(cursor)
        received += len(page)
        fresh = [
            message
            for message in page
            if not (message.updated_at == boundary and message.message_id in read_at_boundary)
        ]
        if fresh:
            local = {
                delivery.idempotency_key: delivery
                for delivery in EmailDelivery.objects.filter(
                    idempotency_key__in=[message.client_reference for message in fresh]
                )
            }
            for message in fresh:
                state = STATUS_STATES.get(message.status)
                updated_at = parse_datetime(message.updated_at)
                if state is None or updated_at is None:
                    raise RelayMailError("malformed_messages_response")
                through = updated_at
                delivery = local.get(message.client_reference)
                if delivery is None:
                    missing += 1
                    continue
                matched += 1
                if delivery.template_key != message.template_key:
                    raise RelayMailError("message_delivery_conflict")
                if (
                    delivery.external_message_id == message.message_id
                    and delivery.template_version == message.template_version
                    and delivery.state == state
                ):
                    # The projection already holds exactly what Relay reports.
                    continue
                with transaction.atomic():
                    locked = EmailDelivery.objects.select_for_update().get(pk=delivery.pk)
                    if (
                        locked.external_message_id
                        and locked.external_message_id != message.message_id
                    ):
                        raise RelayMailError("message_delivery_conflict")
                    EmailDelivery.objects.filter(pk=locked.pk).update(
                        external_message_id=message.message_id,
                        template_version=message.template_version,
                    )
                    digest = hashlib.sha256(
                        f"{message.message_id}\0{message.status}\0{message.updated_at}".encode()
                    ).hexdigest()
                    result = apply_callback(
                        event_id=f"reconcile:{digest}",
                        event_type=f"reconciliation.{message.status}",
                        delivery_id=locked.id,
                        state=state,
                        reason_code=message.reason_code,
                    )
                changed += int(result.applied)
        if len(page) < MESSAGES_PAGE_LIMIT:
            exhausted = True
            break
        if not fresh:
            # More than a page shares one timestamp, and `since` cannot read
            # past it. What remains is read when any of it changes.
            break
        boundary = page[-1].updated_at
        read_at_boundary = {
            message.message_id for message in page if message.updated_at == boundary
        }
        cursor = _aware(parse_datetime(boundary))
    return ReconciliationResult(
        received, matched, changed, missing, through=through, exhausted=exhausted
    )


def _spent(started: float, max_seconds: float | None) -> bool:
    return max_seconds is not None and time.monotonic() - started >= max_seconds


def _aware(value: datetime | None) -> datetime:
    if value is None:
        raise RelayMailError("malformed_messages_response")
    # Relay stamps with its own clock; a stamp with no offset is its UTC.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
