from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email

from community_base.kernel.conf import get
from community_base.kernel.context import is_safe_external_context_id
from community_base.kernel.relay import (
    DEFAULT_TIMEOUT_SECONDS as DEFAULT_TIMEOUT_SECONDS,
)
from community_base.kernel.relay import (
    RETRYABLE_HTTP_STATUSES as RETRYABLE_HTTP_STATUSES,
)
from community_base.kernel.relay import (
    RelayClientBase,
    Transport,
)
from community_base.kernel.relay import (
    RequestsTransport as RequestsTransport,
)
from community_base.kernel.relay import (
    _absolute_http_url as _absolute_http_url,
)
from community_base.kernel.relay import (
    _json_object as _json_object,
)
from community_base.mail.idempotency import IDEMPOTENCY_PATTERN
from community_base.mail.models import SequenceStep
from community_base.mail.relay_options import recipient_options
from community_base.mail.template_keys import TEMPLATE_KEY_PATTERN as TEMPLATE_KEY_PATTERN

BATCH_SEND_PATH = "/api/transient-recipient-lists/transactional-send"
# Relay renders and stores every member of a batch inside the one request. The
# client default sizes a single send; a cohort-sized audience needs longer, and
# Relay's own web workers are killed at 60 seconds, so nothing is gained beyond.
BATCH_TIMEOUT_SECONDS = 60
# Relay answers the message list oldest first, caps one answer at this many
# rows and offers no cursor. `since` is the `updated_at` of the last row read.
MESSAGES_PAGE_LIMIT = 1000
# What Relay holds a message as. A send answers with the message's own status
# (Relay `TransactionalMessageStatus`), and a replay of a key Relay already
# holds answers with wherever that message has got to, so every one of them is
# a well-formed answer. The message list uses the reconciliation vocabulary
# (`retrying`, `delivered`, `suppressed`), and the rest are this package's own
# delivery states, which a Relay build may answer with as well.
RELAY_MESSAGE_STATUSES = frozenset(
    {
        "queued",
        "sending",
        "sent",
        "failed",
        "skipped",
        "bounced",
        "complained",
        "duplicate_blocked",
    }
)
MESSAGE_STATUSES = RELAY_MESSAGE_STATUSES | frozenset(
    {
        "retrying",
        "provider_accepted",
        "delivered",
        "retryable",
        "ambiguous",
        "suppressed",
        "dead",
        "hard_bounced",
    }
)


class RelayMailError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        retryable: bool = False,
        ambiguous: bool = False,
        suppressed: bool = False,
        reason_code: str = "",
        status: int | None = None,
    ):
        self.code = code
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.suppressed = suppressed
        self.reason_code = reason_code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class RelaySendResult:
    message_id: str
    status: str
    template_version: int
    idempotent_replay: bool


@dataclass(frozen=True, slots=True)
class RelayMessage:
    message_id: str
    client_reference: str
    status: str
    template_key: str
    template_version: int
    reason_code: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class BatchMember:
    """One recipient of a bulk submission.

    `member_key` is Relay's `source_object_key`. Relay stores each message under
    `<idempotency_key>:<member_key>`, so a stable key turns a retry of the same
    batch into a replay instead of a second send. `metadata` reaches only this
    member's template context.
    """

    member_key: str
    email: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RelaySkippedMember:
    member_key: str
    reason: str
    message_id: str = ""


@dataclass(frozen=True, slots=True)
class RelayBatchResult:
    """Relay's own account of one bulk submission, by member key."""

    idempotency_key: str
    enqueued: tuple[str, ...]
    skipped: tuple[RelaySkippedMember, ...]
    replayed_count: int


class RelayMailClient(RelayClientBase):
    error_class = RelayMailError

    def _timeout_error(self) -> RelayMailError:
        # A POST timeout can happen after Relay accepted the request. Never auto-resend it.
        return RelayMailError("relay_ack_unknown", ambiguous=True)

    def send(self, delivery, *, context=None) -> RelaySendResult:
        payload = {
            "email": delivery.recipient_email,
            "template_key": delivery.template_key,
            "template_version": delivery.template_version,
            "idempotency_key": delivery.idempotency_key,
            "context": delivery.context_data if context is None else context,
        }
        if delivery.category:
            payload["category"] = delivery.category
        if getattr(delivery, "related_object_type", "") == SequenceStep._meta.label_lower:
            payload.update(_sequence_options(delivery.category, payload["context"]))
        if delivery.sender_id:
            # Relay's existing API calls the approved sender identifier `from_email`.
            payload["from_email"] = delivery.sender_id
        payload.update(recipient_options(delivery.transport_options))
        document = self._request(
            "POST",
            "/api/transactional/send",
            payload,
            expected={200, 202},
            error_response=_suppression_error,
        )
        message = document.get("message")
        if not isinstance(message, dict):
            raise RelayMailError("malformed_send_response")
        raw_id = message.get("id")
        message_id = str(raw_id) if isinstance(raw_id, str | int) else ""
        status = message.get("status")
        version = message.get("template_version", delivery.template_version)
        replay = document.get("idempotent_replay")
        if (
            not is_safe_external_context_id(message_id)
            or status not in MESSAGE_STATUSES
            or not isinstance(version, int)
            or isinstance(version, bool)
            or version < 1
            or version != delivery.template_version
            or not isinstance(replay, bool)
            or message.get("idempotency_key") != delivery.idempotency_key
            or message.get("template_key") != delivery.template_key
        ):
            raise RelayMailError("malformed_send_response")
        return RelaySendResult(message_id, status, version, replay)

    def send_batch(
        self,
        *,
        audience: str,
        client: str,
        template_key: str,
        idempotency_key: str,
        context: Mapping[str, Any],
        members: Sequence[BatchMember],
        sender_id: str = "",
        name: str = "",
    ) -> RelayBatchResult:
        """Submit every member to Relay as one immutable batch.

        This is Relay's bulk contract for an explicit recipient snapshot: one
        request, one shared transactional template, one message per member. A
        member whose `idempotency_key:member_key` Relay already holds is counted
        as a replay and is never sent twice. An invalid argument raises
        `ValueError` before any request; raised errors carry no recipient data.
        """
        key = _template_key(template_key)
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(
            idempotency_key
        ):
            raise ValueError("invalid batch idempotency key")
        if not isinstance(context, Mapping):
            raise ValueError("batch context must be an object")
        scope = _batch_scope(audience, client)
        if not isinstance(members, Sequence) or isinstance(members, str) or not members:
            raise ValueError("a batch needs at least one member")
        payload_members = []
        member_keys = []
        seen = set()
        for member in members:
            if not isinstance(member, BatchMember):
                raise ValueError("invalid batch member")
            member_key = member.member_key
            if (
                not isinstance(member_key, str)
                or not member_key.strip()
                or "/" in member_key
                or len(member_key) > 255
                or member_key in seen
                or not IDEMPOTENCY_PATTERN.fullmatch(f"{idempotency_key}:{member_key}")
            ):
                raise ValueError("invalid batch member key")
            try:
                validate_email(member.email)
            except ValidationError as error:
                raise ValueError("invalid batch member email") from error
            if not isinstance(member.metadata, Mapping):
                raise ValueError("batch member metadata must be an object")
            seen.add(member_key)
            member_keys.append(member_key)
            payload_members.append(
                {"source_object_key": member_key, "email": member.email}
                | ({"metadata": dict(member.metadata)} if member.metadata else {})
            )
        if not isinstance(sender_id, str):
            raise ValueError("invalid batch sender")
        payload = {
            "audience": scope[0],
            "client": scope[1],
            "template_key": key,
            "idempotency_key": idempotency_key,
            "context": dict(context),
            "list": {"key": idempotency_key, "name": name or idempotency_key},
            "members": payload_members,
        }
        if sender_id:
            payload["from_email"] = sender_id
        # The longer wait belongs to this request alone: a shallow copy keeps
        # the transport and leaves a client the caller may share untouched.
        # `_request` takes no new keyword here on purpose. A site replaces that
        # method with a fixed-signature wrapper (DataTalksClub/website,
        # core/relay_diagnostics.py), and an extra keyword raises there.
        requester = copy(self)
        requester.timeout_seconds = BATCH_TIMEOUT_SECONDS
        document = requester._request("POST", BATCH_SEND_PATH, payload, expected={202})
        return _parse_batch(
            document,
            template_key=key,
            idempotency_key=idempotency_key,
            member_keys=tuple(member_keys),
        )

    def messages_since(self, since: datetime) -> tuple[RelayMessage, ...]:
        """One page of what Relay holds: messages updated at or after `since`.

        `status` is Relay's own account of a message. `queued` and `retrying`
        mean Relay holds it and the provider has not accepted it; only `sent`
        and `delivered` do. The Bearer key scopes the answer to this site.
        """
        if not isinstance(since, datetime) or since.tzinfo is None:
            raise ValueError("since must be a timezone-aware datetime")
        document = self._request(
            "GET",
            "/api/transactional/messages",
            expected={200},
            params={"since": since.isoformat()},
        )
        rows = document.get("messages")
        if not isinstance(rows, list):
            raise RelayMailError("malformed_messages_response")
        return tuple(_parse_message(row) for row in rows)

    def templates(self) -> tuple[dict, ...]:
        document = self._request("GET", "/api/transactional/templates", expected={200})
        rows = document.get("templates")
        if not isinstance(rows, list):
            raise RelayMailError("malformed_templates_response")
        return tuple(_parse_template(item) for item in rows)

    def template_versions(self, template_key: str) -> tuple[dict, ...]:
        key = _template_key(template_key)
        document = self._request(
            "GET", f"/api/transactional/templates/{key}/versions", expected={200}
        )
        rows = document.get("versions")
        if not isinstance(rows, list):
            raise RelayMailError("malformed_templates_response")
        return tuple(_parse_version(item, key) for item in rows)

    def put_template(self, template_key: str, draft: dict) -> dict:
        key = _template_key(template_key)
        if not isinstance(draft, dict):
            raise ValueError("template draft must be an object")
        document = self._request(
            "PUT", f"/api/transactional/templates/{key}", draft, expected={200, 201}
        )
        return _parse_template(document.get("template"))

    def publish_template(self, template_key: str) -> dict:
        key = _template_key(template_key)
        document = self._request(
            "POST", f"/api/transactional/templates/{key}/publish", {}, expected={200, 201}
        )
        return _parse_version(document.get("version"), key)

    def preview_template(
        self, template_key: str, context: dict, *, version: int | None = None
    ) -> dict:
        key = _template_key(template_key)
        payload = {"context": context}
        if version is not None:
            payload["template_version"] = _version(version)
        document = self._request(
            "POST", f"/api/transactional/templates/{key}/preview", payload, expected={200}
        )
        if any(
            not isinstance(document.get(field), str)
            for field in ("subject", "html_body", "text_body")
        ):
            raise RelayMailError("malformed_preview_response")
        return document

    def test_send_template(
        self,
        template_key: str,
        recipient: str,
        context: dict,
        *,
        version: int | None = None,
    ) -> RelaySendResult:
        key = _template_key(template_key)
        payload = {"email": recipient, "context": context}
        if version is not None:
            payload["template_version"] = _version(version)
        document = self._request(
            "POST", f"/api/transactional/templates/{key}/test-send", payload, expected={200, 202}
        )
        return _parse_send_result(document, key, version or 1)


def configured_client(*, transport: Transport | None = None) -> RelayMailClient:
    return RelayMailClient(get("RELAY_BASE_URL"), get("RELAY_API_KEY"), transport=transport)


def _suppression_error(status: int | None, document: dict | None) -> RelayMailError | None:
    if status == 409 and _is_suppression(document):
        return RelayMailError(
            "relay_suppressed",
            suppressed=True,
            reason_code=_suppression_reason(document),
            status=status,
        )
    return None


def _is_suppression(document: dict | None) -> bool:
    if document is None:
        return False
    error = document.get("error")
    message = document.get("message")
    return (
        isinstance(error, dict)
        and error.get("code") == "transactional_suppressed"
        and isinstance(message, dict)
        and message.get("status") in {"skipped", "suppressed"}
    )


def _suppression_reason(document: dict) -> str:
    error = document.get("error", {})
    reason = error.get("reason") if isinstance(error, dict) else None
    if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", reason):
        return reason
    return "relay_suppressed"


def _batch_scope(audience: object, client: object) -> tuple[str, str]:
    if not isinstance(audience, str) or not audience.strip():
        raise ValueError("audience is required")
    if not isinstance(client, str) or not client.strip():
        raise ValueError("client is required")
    return audience.strip(), client.strip()


def _parse_batch(
    document: dict,
    *,
    template_key: str,
    idempotency_key: str,
    member_keys: tuple[str, ...],
) -> RelayBatchResult:
    counts = {}
    for name in ("created_count", "enqueued_count", "skipped_count", "idempotent_replay_count"):
        value = document.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise RelayMailError("malformed_batch_response")
        counts[name] = value
    rows = document.get("skipped")
    accounted = counts["created_count"] + counts["idempotent_replay_count"] == len(member_keys)
    balanced = counts["enqueued_count"] + counts["skipped_count"] == counts["created_count"]
    # Relay keeps a batch in one transaction, so its counts account for exactly
    # the members submitted: each is either created now or already held. It
    # lists a member it skipped before again on replay, which is why the list
    # can be longer than the count of new skips.
    listed = (
        isinstance(rows, list)
        and counts["skipped_count"] <= len(rows)
        and len(rows) <= counts["skipped_count"] + counts["idempotent_replay_count"]
    )
    if (
        document.get("template_key") != template_key
        or document.get("idempotency_key") != idempotency_key
        or not accounted
        or not balanced
        or not listed
    ):
        raise RelayMailError("malformed_batch_response")
    skipped = []
    seen = set()
    for row in rows:
        member_key = row.get("source_object_key") if isinstance(row, dict) else None
        message_id = row.get("message_id") if isinstance(row, dict) else None
        if isinstance(message_id, int) and not isinstance(message_id, bool):
            message_id = str(message_id)
        if (
            member_key not in member_keys
            or member_key in seen
            or (message_id and not is_safe_external_context_id(message_id))
        ):
            raise RelayMailError("malformed_batch_response")
        seen.add(member_key)
        reason = row.get("reason")
        skipped.append(
            RelaySkippedMember(
                member_key,
                reason
                if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", reason)
                else "relay_suppressed",
                message_id if isinstance(message_id, str) else "",
            )
        )
    # A member Relay does not list as skipped holds a queued message, from this
    # request or from an earlier one with the same key.
    enqueued = tuple(member_key for member_key in member_keys if member_key not in seen)
    if counts["enqueued_count"] > len(enqueued):
        raise RelayMailError("malformed_batch_response")
    return RelayBatchResult(
        idempotency_key=idempotency_key,
        enqueued=enqueued,
        skipped=tuple(skipped),
        replayed_count=counts["idempotent_replay_count"],
    )


def _parse_send_result(document: dict, template_key: str, fallback_version: int) -> RelaySendResult:
    message = document.get("message")
    if not isinstance(message, dict):
        raise RelayMailError("malformed_send_response")
    raw_id = message.get("id")
    message_id = str(raw_id) if isinstance(raw_id, str | int) else ""
    status = message.get("status")
    version = message.get("template_version", fallback_version)
    replay = document.get("idempotent_replay", False)
    if (
        not is_safe_external_context_id(message_id)
        or status not in MESSAGE_STATUSES
        or not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
        or not isinstance(replay, bool)
        or message.get("template_key") != template_key
    ):
        raise RelayMailError("malformed_send_response")
    return RelaySendResult(message_id, status, version, replay)


def _parse_message(row) -> RelayMessage:
    if not isinstance(row, dict):
        raise RelayMailError("malformed_messages_response")
    raw_id = row.get("id")
    message_id = str(raw_id) if isinstance(raw_id, str | int) else ""
    fields = ("client_reference", "status", "template_key", "updated_at")
    if not is_safe_external_context_id(message_id) or any(
        not isinstance(row.get(field), str) or not row[field] for field in fields
    ):
        raise RelayMailError("malformed_messages_response")
    version = _version(row.get("template_version"))
    reason = row.get("reason_code", "")
    if not isinstance(reason, str) or len(reason) > 128:
        raise RelayMailError("malformed_messages_response")
    return RelayMessage(
        message_id=message_id,
        client_reference=row["client_reference"],
        status=row["status"],
        template_key=row["template_key"],
        template_version=version,
        reason_code=reason,
        updated_at=row["updated_at"],
    )


def _parse_template(item) -> dict:
    if not isinstance(item, dict):
        raise RelayMailError("malformed_templates_response")
    key = item.get("key")
    if not isinstance(key, str) or not TEMPLATE_KEY_PATTERN.fullmatch(key):
        raise RelayMailError("malformed_templates_response")
    result = dict(item)
    if "latest_version" in result and result["latest_version"] is not None:
        result["latest_version"] = _version(result["latest_version"])
    return result


def _parse_version(item, template_key: str) -> dict:
    if not isinstance(item, dict) or item.get("template_key") != template_key:
        raise RelayMailError("malformed_templates_response")
    result = dict(item)
    result["version"] = _version(item.get("version"))
    return result


def _template_key(value: str) -> str:
    if not isinstance(value, str) or not TEMPLATE_KEY_PATTERN.fullmatch(value):
        raise ValueError("invalid template key")
    return value


def _version(value) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RelayMailError("malformed_templates_response")
    return value


def _sequence_options(category: str, context: Mapping[str, Any]) -> dict[str, Any]:
    audience = get("RELAY_AUDIENCE")
    client = get("RELAY_CLIENT")
    if not (audience and client and category):
        raise RelayMailError("sequence_relay_scope_missing")
    options = {"audience": audience, "client": client, "category_tag": category}
    unsubscribe_url = context.get("unsubscribe_url")
    if unsubscribe_url:
        try:
            URLValidator(schemes=["https", "http"])(unsubscribe_url)
        except ValidationError as error:
            raise RelayMailError("sequence_unsubscribe_url_invalid") from error
        options["headers"] = {
            "List-Unsubscribe": f"<{unsubscribe_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    return options
