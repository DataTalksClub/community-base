from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from django.db import DEFAULT_DB_ALIAS, connections

from community_base.jobs.dispatch import DispatchConflict, dispatch_after_commit
from community_base.kernel.conf import get
from community_base.kernel.hooks import resolve
from community_base.mail.idempotency import IDEMPOTENCY_PATTERN
from community_base.mail.models import EmailDelivery, SequenceStep

# A Relay outage of several minutes (e.g. a CDN/WAF 403) must not kill deliveries: 12 attempts
# with the job runner's exponential backoff (5s, 10s, ... capped at 1h) span well over 15 minutes.
DELIVER_MAX_ATTEMPTS = 12


class MailError(RuntimeError):
    pass


class MailConflict(MailError):
    pass


def send(
    purpose: str,
    to: str,
    context: Mapping[str, Any],
    idempotency_key: str,
    category: str | None = None,
    user=None,
    related=None,
    sender: str | None = None,
    extra: Mapping[str, Any] | None = None,
    *,
    using: str = DEFAULT_DB_ALIAS,
    enqueue: bool = True,
    template_key: str | None = None,
) -> EmailDelivery:
    """Record one durable logical delivery inside the caller's transaction.

    `enqueue=False` records it without its own `cb_mail.deliver` job. The caller
    then owns the submission, which is what a batch does: its members travel to
    Relay together and no delivery job is queued per recipient.
    """
    if not connections[using].in_atomic_block:
        raise MailError("durable mail requires an active transaction")
    _validate_identifier("purpose", purpose, 128)
    template_key = purpose if template_key is None else template_key
    _validate_identifier("template_key", template_key, 128)
    if not isinstance(to, str) or not to or len(to) > 254 or "@" not in to:
        raise MailError("invalid recipient")
    if not isinstance(context, Mapping):
        raise MailError("mail context must be an object")
    if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
        raise MailError("invalid mail idempotency key")
    category_value = category or ""
    sender_value = sender or ""
    transport_options = _transport_options(extra)
    context_hash = _context_hash(context)
    related_type, related_id = _related_reference(related)
    immutable = {
        "purpose": purpose,
        "category": category_value,
        "template_key": template_key,
        "recipient_email": to,
        "recipient_user_id": getattr(user, "pk", None),
        "context_hash": context_hash,
        "transport_options": transport_options,
        "sender_id": sender_value,
        "related_object_type": related_type,
        "related_object_id": related_id,
    }
    existing = EmailDelivery.objects.using(using).filter(idempotency_key=idempotency_key).first()
    if existing is not None:
        if any(getattr(existing, field) != value for field, value in immutable.items()):
            raise MailConflict("idempotency key conflicts with an existing mail delivery")
        return existing

    immutable["template_version"] = _template_version(template_key)
    resolver = get("MAIL_PREFERENCE_RESOLVER")
    resolver = resolve(resolver) if isinstance(resolver, str) else resolver
    decision = resolver(
        purpose=purpose,
        category=category_value or None,
        to=to,
        user=user,
    )
    allowed, reason = _preference_decision(decision)
    delivery_id = uuid.uuid4()
    job = None
    if allowed and enqueue:
        try:
            job, _ = dispatch_after_commit(
                "cb_mail.deliver",
                f"mail:{idempotency_key}",
                {"delivery_id": str(delivery_id)},
                max_attempts=DELIVER_MAX_ATTEMPTS,
                using=using,
            )
        except DispatchConflict as error:
            raise MailConflict("mail job conflicts with an existing delivery") from error
    delivery = EmailDelivery.objects.using(using).create(
        id=delivery_id,
        idempotency_key=idempotency_key,
        state=EmailDelivery.State.PENDING if allowed else EmailDelivery.State.SUPPRESSED,
        reason_code="" if allowed else reason,
        context_data=dict(context),
        job=job,
        **immutable,
    )
    return delivery


def resend(
    original: EmailDelivery,
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> EmailDelivery:
    """Create a new audited logical delivery related to an earlier one."""
    if original.related_object_type == SequenceStep._meta.label_lower:
        raise MailError("sequence steps cannot be resent as standalone deliveries")

    return send(
        purpose=original.purpose,
        template_key=original.template_key,
        to=original.recipient_email,
        context=original.context_data,
        idempotency_key=f"resend:{original.id}:{uuid.uuid4()}",
        category=original.category or None,
        user=original.recipient_user,
        related=original,
        sender=original.sender_id or None,
        extra=original.transport_options,
        using=using,
    )


def _validate_identifier(name: str, value: object, limit: int) -> None:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise MailError(f"invalid {name}")


def _context_hash(context: Mapping[str, Any]) -> str:
    try:
        encoded = json.dumps(context, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise MailError("mail context must contain JSON values") from error
    return hashlib.sha256(encoded.encode()).hexdigest()


def _transport_options(extra: Mapping[str, Any] | None) -> dict[str, Any]:
    if extra is None:
        return {}
    if not isinstance(extra, Mapping):
        raise MailError("mail extra must be an object")
    unknown = set(extra) - {"cc", "bcc", "reply_to", "configuration_set", "calendar_alternative"}
    if unknown:
        raise MailError("unsupported mail extra option")
    result = {}
    for name in ("cc", "bcc", "reply_to"):
        raw = extra.get(name)
        values = [raw] if isinstance(raw, str) else raw
        if values is None:
            continue
        if not isinstance(values, (list, tuple)):
            raise MailError(f"mail {name} must be an email or list of emails")
        normalized = []
        for value in values:
            if not isinstance(value, str) or not value.strip() or "@" not in value:
                raise MailError(f"invalid mail {name} recipient")
            normalized.append(value.strip())
        if normalized:
            result[name] = normalized
    configuration_set = extra.get("configuration_set")
    if configuration_set is not None:
        if not isinstance(configuration_set, str) or not configuration_set.strip():
            raise MailError("mail configuration_set must be a name")
        result["configuration_set"] = configuration_set.strip()
    calendar = extra.get("calendar_alternative")
    if calendar is not None:
        result["calendar_alternative"] = _calendar_alternative(calendar)
    return result


#: Relay renders ``calendar_alternative`` as the iTIP MIME part (``text/calendar``
#: with ``method=REQUEST`` or ``CANCEL``): the native calendar invitation the
#: event confirmation carries beside its template body (AISL parity).
_CALENDAR_METHODS = frozenset({"REQUEST", "CANCEL"})


def _calendar_alternative(calendar: Any) -> dict[str, str]:
    if not isinstance(calendar, Mapping):
        raise MailError("mail calendar_alternative must be an object")
    content = calendar.get("content")
    if not isinstance(content, str) or not content.strip():
        raise MailError("mail calendar_alternative needs ICS content")
    method = calendar.get("method")
    if not isinstance(method, str) or method.upper() not in _CALENDAR_METHODS:
        raise MailError("mail calendar_alternative method must be REQUEST or CANCEL")
    name = calendar.get("name", "event.ics")
    if not isinstance(name, str) or not name.strip():
        raise MailError("mail calendar_alternative needs a file name")
    return {"content": content, "method": method.upper(), "name": name.strip()}


def _related_reference(related) -> tuple[str, str]:
    if related is None:
        return "", ""
    meta = getattr(related, "_meta", None)
    pk = getattr(related, "pk", None)
    if meta is None or pk is None:
        raise MailError("related must be a saved Django model")
    return meta.label_lower, str(pk)


def _preference_decision(decision) -> tuple[bool, str]:
    if decision is True or decision is None:
        return True, ""
    if decision is False:
        return False, "preference_suppressed"
    if isinstance(decision, str) and re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", decision):
        return False, decision
    raise MailError("mail preference resolver returned an invalid decision")


def _template_version(template_key: str) -> int:
    resolver = get("MAIL_TEMPLATE_VERSION_RESOLVER")
    if resolver is None:
        return 1
    resolver = resolve(resolver) if isinstance(resolver, str) else resolver
    version = resolver(template_key)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise MailError("mail template version resolver returned an invalid version")
    return version
