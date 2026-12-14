from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from uuid import UUID

from community_base.mail.batch import BatchResult, MailBatch, apply_batch_result, split_context


@dataclass(frozen=True, slots=True)
class MemoryMessage:
    delivery_id: UUID
    purpose: str
    recipient_email: str
    context: Mapping[str, Any]
    sender_id: str
    calendar: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class MemoryBatch:
    """One batch submission: a single entry for all of its recipients."""

    idempotency_key: str
    purpose: str
    context: Mapping[str, Any]
    recipients: tuple[str, ...]


outbox: list[MemoryMessage | MemoryBatch] = []


def deliver(delivery, context: Mapping[str, Any]) -> None:
    options = getattr(delivery, "transport_options", None) or {}
    outbox.append(
        MemoryMessage(
            delivery_id=delivery.id,
            purpose=delivery.purpose,
            recipient_email=delivery.recipient_email,
            context=MappingProxyType(dict(context)),
            sender_id=delivery.sender_id,
            calendar=MappingProxyType(dict(options["calendar_alternative"]))
            if options.get("calendar_alternative")
            else None,
        )
    )


def deliver_batch(batch: MailBatch) -> BatchResult:
    context, _ = split_context(batch)
    outbox.append(
        MemoryBatch(
            idempotency_key=batch.idempotency_key,
            purpose=batch.members[0].delivery.purpose,
            context=MappingProxyType(dict(context)),
            recipients=tuple(member.delivery.recipient_email for member in batch.members),
        )
    )
    result = BatchResult(
        enqueued=tuple(member.member_key for member in batch.members),
        skipped=(),
        replayed_count=0,
    )
    apply_batch_result(batch, result)
    return result
