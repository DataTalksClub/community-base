from __future__ import annotations

from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from community_base.jobs.runner import PermanentJobError, RetryableJobError
from community_base.kernel.conf import require
from community_base.kernel.hooks import configured_callable
from community_base.mail.batch import (
    BatchResult,
    MailBatch,
    SkippedMember,
    apply_batch_result,
    split_context,
)
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import BatchMember as RelayBatchMember
from community_base.mail.relay import (
    RelayMailClient,
    RelayMailError,
    configured_client,
)


@dataclass(frozen=True, slots=True)
class RelayRenderedEmail:
    """Published Relay output supplied to the transitional send recorder."""

    subject: str
    html_body: str
    text_body: str

    @property
    def body_html(self) -> str:
        return self.html_body

    @property
    def html(self) -> str:
        return self.html_body

    @property
    def plain_text(self) -> str:
        return self.text_body


# A send answers with the status of the message Relay holds, and for a key it
# already holds that is wherever the earlier request got to. These are the
# statuses that end a delivery without a mail in flight; the reason codes are
# the ones Relay's own reconciliation feed reports for them.
_SETTLED_STATUSES = {
    "skipped": (EmailDelivery.State.SUPPRESSED, "relay_suppressed"),
    "suppressed": (EmailDelivery.State.SUPPRESSED, "relay_suppressed"),
    "bounced": (EmailDelivery.State.HARD_BOUNCED, "hard_bounce"),
    "hard_bounced": (EmailDelivery.State.HARD_BOUNCED, "hard_bounce"),
    "complained": (EmailDelivery.State.COMPLAINED, "complaint"),
    "failed": (EmailDelivery.State.DEAD, "send_failed"),
    "dead": (EmailDelivery.State.DEAD, "send_failed"),
}


def deliver(delivery: EmailDelivery, context) -> None:
    client = configured_client()
    recorder = configured_callable("MAIL_SEND_RECORDER")
    try:
        rendered = (
            _preview_for_recorder(client, delivery, context) if recorder is not None else None
        )
        result = client.send(delivery, context=context)
    except RelayMailError as error:
        if error.suppressed:
            _update(delivery, EmailDelivery.State.SUPPRESSED, error.reason_code)
            return
        if error.ambiguous:
            _update(delivery, EmailDelivery.State.AMBIGUOUS, error.code)
            raise PermanentJobError("mail_delivery_ambiguous") from error
        if error.retryable:
            _update(delivery, EmailDelivery.State.RETRYABLE, error.code)
            raise RetryableJobError("relay_mail_unavailable") from error
        _update(delivery, EmailDelivery.State.DEAD, error.code)
        raise PermanentJobError("relay_mail_rejected") from error
    settled = _SETTLED_STATUSES.get(result.status)
    if settled is not None:
        # Relay holds the message and has already finished with it without
        # the mail being in flight: nothing is left to send or to record.
        state, reason_code = settled
        EmailDelivery.objects.filter(pk=delivery.pk).update(
            state=state,
            reason_code=reason_code,
            external_message_id=result.message_id,
        )
        delivery.state = state
        delivery.reason_code = reason_code
        delivery.external_message_id = result.message_id
        if state == EmailDelivery.State.DEAD:
            raise PermanentJobError("relay_mail_rejected")
        return
    # Every other status means Relay holds the message and sends it, or has
    # sent it. `duplicate_blocked` is Relay declining a second copy of content
    # the same address already received, so the person has the mail.
    reason_code = "duplicate_blocked" if result.status == "duplicate_blocked" else ""
    with transaction.atomic():
        EmailDelivery.objects.filter(pk=delivery.pk).update(
            state=EmailDelivery.State.PROVIDER_ACCEPTED,
            reason_code=reason_code,
            external_message_id=result.message_id,
        )
        delivery.state = EmailDelivery.State.PROVIDER_ACCEPTED
        delivery.reason_code = reason_code
        delivery.external_message_id = result.message_id
        if recorder is not None:
            recorder(delivery, rendered, result)


def deliver_batch(batch: MailBatch) -> BatchResult:
    """Submit the whole batch in one request and record only what Relay answers.

    A failure leaves every member pending. Member keys are stable, so a retry
    is a replay at Relay rather than a second send, and the batch can also be
    submitted again by hand once the cause is fixed. Nothing but Relay's own
    answer or callbacks ever move a member out of pending.
    """
    context, metadata = split_context(batch)
    reference = batch.members[0].delivery
    try:
        scope = (require("RELAY_AUDIENCE"), require("RELAY_CLIENT"))
    except ImproperlyConfigured as error:
        raise PermanentJobError("relay_batch_not_configured") from error
    try:
        result = configured_client().send_batch(
            audience=scope[0],
            client=scope[1],
            template_key=reference.template_key,
            idempotency_key=batch.idempotency_key,
            context=context,
            members=[
                RelayBatchMember(
                    member.member_key, member.delivery.recipient_email, metadata[index]
                )
                for index, member in enumerate(batch.members)
            ],
            sender_id=reference.sender_id,
            name=batch.name,
        )
    except RelayMailError as error:
        if error.retryable or error.ambiguous or error.code.startswith("malformed"):
            # Asking again is safe, because stable keys make it a replay, and
            # it is the only way to learn what Relay holds.
            raise RetryableJobError("relay_mail_unavailable") from error
        # Relay refused the batch before creating anything. The members stay
        # pending: once the cause is fixed the same batch can be submitted.
        raise PermanentJobError("relay_mail_rejected") from error
    settled = BatchResult(
        enqueued=result.enqueued,
        skipped=tuple(
            SkippedMember(item.member_key, item.reason, item.message_id) for item in result.skipped
        ),
        replayed_count=result.replayed_count,
    )
    apply_batch_result(batch, settled)
    return settled


def _update(delivery: EmailDelivery, state: str, reason_code: str) -> None:
    EmailDelivery.objects.filter(pk=delivery.pk).update(state=state, reason_code=reason_code)


def _preview_for_recorder(
    client: RelayMailClient,
    delivery: EmailDelivery,
    context,
) -> RelayRenderedEmail:
    try:
        preview = client.preview_template(
            delivery.template_key,
            context,
            version=delivery.template_version,
        )
    except RelayMailError as error:
        if error.ambiguous:
            raise RelayMailError("relay_preview_unavailable", retryable=True) from error
        raise
    return RelayRenderedEmail(
        subject=preview["subject"],
        html_body=preview["html_body"],
        text_body=preview["text_body"],
    )
