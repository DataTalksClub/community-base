"""One durable submission for many recipients.

A batch is a set of pending `EmailDelivery` rows that travel to Relay in a single
request. Each row keeps its own idempotency key, `<batch key>:<member key>`, which
is also the `client_reference` Relay reports later, so callbacks and
reconciliation reach every member through the projection they already use.
Nothing here queues a job per recipient.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from community_base.kernel.conf import get
from community_base.kernel.hooks import resolve
from community_base.mail.backends import get_backend
from community_base.mail.models import EmailDelivery
from community_base.mail.service import MailError

SHARED_FIELDS = ("purpose", "category", "template_version", "sender_id")


@dataclass(frozen=True, slots=True)
class BatchMember:
    """One pending delivery, its Relay member key and the context it renders with."""

    delivery: EmailDelivery
    member_key: str
    context: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class MailBatch:
    idempotency_key: str
    name: str
    members: tuple[BatchMember, ...]


@dataclass(frozen=True, slots=True)
class SkippedMember:
    member_key: str
    reason: str
    message_id: str = ""


@dataclass(frozen=True, slots=True)
class BatchResult:
    """What Relay holds after a submission, by member key.

    `enqueued` lists every member Relay holds as a queued message, created by
    this request or already there under the same key.
    """

    enqueued: tuple[str, ...]
    skipped: tuple[SkippedMember, ...]
    replayed_count: int


def build_batch(
    deliveries: Sequence[EmailDelivery],
    *,
    idempotency_key: str,
    name: str = "",
) -> MailBatch:
    """Freeze pending deliveries into the batch their keys already name.

    Every member must render the same template the same way, so the fields a
    single request can carry once have to agree. Each member's context is the
    one the deliver job would have passed to the backend for it.
    """
    rows = list(deliveries)
    if not rows:
        raise MailError("a batch needs at least one delivery")
    prefix = f"{idempotency_key}:"
    reference = rows[0]
    members = []
    member_keys = set()
    for delivery in rows:
        if any(getattr(delivery, field) != getattr(reference, field) for field in SHARED_FIELDS):
            raise MailError("batch members must share one template, category and sender")
        if delivery.transport_options:
            raise MailError("batch members cannot carry transport options")
        if delivery.state != EmailDelivery.State.PENDING:
            raise MailError("only pending deliveries join a batch")
        key = delivery.idempotency_key
        member_key = key.removeprefix(prefix) if key.startswith(prefix) else ""
        if not member_key or member_key in member_keys:
            raise MailError("delivery is not keyed as a member of this batch")
        member_keys.add(member_key)
        members.append(BatchMember(delivery, member_key, _resolved_context(delivery)))
    return MailBatch(
        idempotency_key=idempotency_key,
        name=name,
        members=tuple(members),
    )


def split_context(batch: MailBatch) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The context every member shares, then what differs for each member.

    Relay takes one context for the batch and merges each member's metadata into
    it. A value equal across the batch therefore belongs to the shared context
    and the rest travels as metadata, which leaves each member rendering with
    exactly the context it was built with.
    """
    contexts = [dict(member.context) for member in batch.members]
    shared = dict(contexts[0])
    for context in contexts[1:]:
        shared = {
            field: value
            for field, value in shared.items()
            if field in context and type(context[field]) is type(value) and context[field] == value
        }
    metadata = [
        {field: value for field, value in context.items() if field not in shared}
        for context in contexts
    ]
    return shared, metadata


def submit_batch(batch: MailBatch) -> BatchResult:
    """Hand the whole batch to the selected backend in one submission."""
    backend = get_backend()
    deliver_batch = getattr(backend, "deliver_batch", None)
    if deliver_batch is None:
        raise ImproperlyConfigured("the selected mail backend cannot submit a batch")
    return deliver_batch(batch)


def apply_batch_result(batch: MailBatch, result: BatchResult) -> None:
    """Move each member to the state Relay reported for it."""
    skipped = {item.member_key: item for item in result.skipped}
    with transaction.atomic():
        for member in batch.members:
            item = skipped.get(member.member_key)
            if item is None:
                _settle(member.delivery, EmailDelivery.State.QUEUED, "")
            else:
                _settle(
                    member.delivery,
                    EmailDelivery.State.SUPPRESSED,
                    item.reason,
                    message_id=item.message_id,
                )


def _settle(delivery: EmailDelivery, state: str, reason: str, *, message_id: str = "") -> None:
    fields = {"state": state, "reason_code": reason, "updated_at": timezone.now()}
    if message_id:
        fields["external_message_id"] = message_id
    # Conditional on pending: a callback that arrived meanwhile is never regressed.
    EmailDelivery.objects.filter(pk=delivery.pk, state=EmailDelivery.State.PENDING).update(**fields)


def _resolved_context(delivery: EmailDelivery) -> Mapping[str, Any]:
    context_data = dict(delivery.context_data)
    context_resolver = get("MAIL_CONTEXT_RESOLVER")
    if context_resolver is not None:
        resolver = (
            resolve(context_resolver) if isinstance(context_resolver, str) else context_resolver
        )
        context_data = resolver(delivery=delivery, context=context_data)
        if not isinstance(context_data, dict):
            raise MailError("invalid mail context")
    return MappingProxyType(context_data)
