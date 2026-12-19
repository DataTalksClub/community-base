# Mail

`community_base.mail.send()` records one durable logical delivery and one job inside the caller's
transaction. It requires `purpose`, recipient address, JSON context and an idempotency key. Exact
replays return the original delivery; changed work under the same key raises `MailConflict`.
`send(..., enqueue=False)` records the delivery without its job; the caller then owns the
submission, which is what a batch does.

The projection states are `pending`, `queued`, `leased`, `provider_accepted`, `delivered`,
`retryable`, `ambiguous`, `suppressed`, `dead`, `hard_bounced` and `complained`. Provider acceptance
does not mean delivery. Callback transitions are monotonic and callback event IDs are deduplicated.

`MAIL_BACKEND` defaults to `memory`. Its `outbox` is a process-local test surface and supports
`outbox.clear()`. The `relay` backend submits the durable delivery to
`POST /api/transactional/send`; connection failures retry, an uncertain acknowledgement becomes
`ambiguous`, and Relay suppression is terminal.

Relay forwards the validated `extra` recipient options: `cc` and `bcc` remain address lists,
and a singleton `reply_to` list becomes Relay's native `reply_to` address string. Absent or empty
options add no fields. Relay currently supports one Reply-To address; a longer list raises the
sanitized, nonretryable `RelayMailError("unsupported_relay_reply_to_count")` before any HTTP
request. It never truncates the list. The SES-only `configuration_set` and unrelated stored
options are not forwarded, and cannot override the native request envelope.

Both backends use the same template key as the mail purpose, without translation. A key is 1 to
128 ASCII characters: it starts with a letter or digit, then contains only letters, digits,
periods, underscores or hyphens. This admits existing purposes such as
`coursework.review_assigned` alongside `password_reset` and `event-registration`. Slashes,
backslashes, leading dots and longer keys are rejected before a local template file or override
loader is used, and by Relay catalog methods before their requests. Local SES reports
`invalid_mail_template_key` as a permanent job error; Relay catalog methods raise `ValueError`
for an invalid caller key.

`ses_local` is a transitional AISL migration backend. It renders frontmatter markdown from
`MAIL_TEMPLATE_DIR`, sends through SES v2 with an HTML and a derived plain-text part, and accepts
`extra={"cc": ..., "bcc": ..., "reply_to": ..., "configuration_set": ...}` on `send()`. A
delivery-level `sender` wins over the `SES_FROM_EMAIL` runtime setting. The backend
declares `AWS_SES_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `SES_FROM_EMAIL` in the
runtime configuration registry. SES event ingress remains site-owned. Phase 6 removes this backend
after AISL templates and delivery move to Relay.

## Batches

An audience is never sent to one recipient at a time. `community_base.mail.batch` submits many
recipients to Relay in one request, and no member gets a delivery job.

- `send(..., enqueue=False)` records each member as a `pending` delivery.
- `build_batch(deliveries, idempotency_key=..., name=...)` freezes them. Every member must be
  pending, must render one template with one category, one sender and one version, carries no
  `cc`, `bcc` or `reply_to`, and must already be keyed `<batch key>:<member key>`. Each member's
  context is what the deliver job would have passed to the backend, so `MAIL_CONTEXT_RESOLVER`
  reaches batch members too.
- `submit_batch(batch)` hands the batch to the selected backend.

The `relay` backend calls `POST /api/transient-recipient-lists/transactional-send`, Relay's bulk
contract for an explicit recipient snapshot. Relay stores each message under
`<batch key>:<member key>`; that key is the `client_reference` in its callbacks and in
reconciliation, so batch members are reached through the projection every other delivery uses.
Resubmitting a batch is a replay: Relay counts the members it already holds and sends none twice.
A value equal across the batch travels in the shared `context`, the rest as member `metadata`, so
each member renders with exactly the context it was built with.

The answer is Relay's own account of the batch, by member key. A member Relay queued becomes
`queued`; one Relay skipped becomes `suppressed` with Relay's reason. Nothing else moves a member
out of `pending`: a failed submission raises, the job retries or dies, and the rows stay as they
were, so the same batch can be submitted again once the cause is fixed.

- `RELAY_AUDIENCE`, `RELAY_CLIENT`: the scope every batch request must name. Both are required at
  submission time; a missing one fails the job with `relay_batch_not_configured` before any
  request.
- A batch cannot pin a template version: Relay renders the template's latest published version.
  Reconciliation records on each member the version Relay used.
- A batch does not call `MAIL_SEND_RECORDER`. Relay's answer carries no per-member render, and
  the delivery projection is the record.
- The request waits up to 60 seconds, because Relay renders and stores every member inside it.

The `memory` backend records one `MemoryBatch` in its `outbox` per batch. A backend without
`deliver_batch` cannot submit one, and `submit_batch` raises `ImproperlyConfigured`.

## Service announcements

`community_base.mail.announcements` sends a staff-authored message to everyone registered for an
event, a series or a cohort. A site supplies the audience through `SERVICE_ANNOUNCEMENT_ADAPTER`: a
dotted path to an adapter class, which the package instantiates, a dotted path to a zero-argument
factory, or an adapter instance. The adapter has `resolve_audience(scope_type, scope_id,
audience_mode)` returning a `ResolvedAudience`.

Queueing freezes the audience: one `ServiceAnnouncementRecipient` and one durable delivery per
recipient, deduplicated by address, with consent decided by `MAIL_PREFERENCE_RESOLVER` at that
moment. A recipient the resolver cannot classify stops the queue before anything is written. The
submission job then sends the frozen rows as one batch keyed `sa:<announcement id>`, with member
keys `sa:<announcement id>:<digest of address>`. The adapter is not consulted again, so what is
queued is exactly what is submitted.

Relay's answer to a batch is not a send. A member Relay holds is `queued`, and it counts against
the announcement as not sent until Relay reports otherwise.

Studio displays what Relay reports, never local acceptance. `summarize_announcements` counts the
delivery projection in one query: a recipient is sent once Relay reports the provider accepted
their message (`provider_accepted`, `delivered`) and delivered only once Relay says so.
`queued_count` recipients are held by Relay and not yet reported sent (`queued`, `leased`,
`retryable`, `ambiguous`); `pending_count` recipients were never accepted by Relay.
`ServiceAnnouncement.status` and its counts are a snapshot from the last time the package wrote
the row, which is why views read the summary instead. A submission Relay never accepted is shown
as failed with the job's error, and an audience nobody could receive is `suppressed`.

The package reads the announcement back to learn what Relay did, because Relay announces no send
by itself: it posts `delivery.accepted` both when it queues a message and when it hands it to the
provider, and it posts nothing for a permanent failure. The submission job schedules one read a
minute after Relay accepts the batch. A read is `check_service_announcement`, running
`reconcile_deliveries` over Relay's message list since a little before the announcement was
queued, and each read of an announcement Relay has not settled schedules the next, after 4, 15,
60 and 360 minutes. One read covers the whole announcement in pages, never a request per
recipient. A read that reaches its budget (5 pages or 20 seconds) continues from its cursor in
the next run. The reads are durable jobs (`cb_mail.check_service_announcement`) on the site's
jobs backend, so they need no schedule sync.

`reconcile_deliveries(since)` reads `GET /api/transactional/messages?since=` in pages of 1000
rows, each request starting from the `updated_at` of the row before it, matches
`client_reference` to the local idempotency key and applies the same monotonic projection. It
returns the cursor it reached and whether Relay's list ended, so a caller with a time budget can
read on from there.

The site must publish the announcement purpose as a transactional template in its Relay catalog
before the flow is enabled; the package creates no template.

## Runtime settings

- `SES_FROM_EMAIL`: default From address when a delivery does not name a `sender`. Optional; sends
  without either value fail in `ses_local`.
- `AWS_SES_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`: the SES sending identity and its
  IAM credentials.

Sites that declare these keys first keep their own operator-facing group, label and docs link; the
backend declarations then apply unchanged metadata instead of conflicting.

Mount `community_base.mail.urls` at the site root. It owns the exact recipient-link routes plus
`POST /internal/mail/callback`. Relay callbacks use HMAC-SHA256 over
`<X-Relay-Timestamp>.<raw body>` with `RELAY_WEBHOOK_SECRET`, accept at most five minutes of clock
skew, deduplicate `event_id`, and monotonically project delivery state. Bodies and signatures are
never logged. A `delivery.accepted` callback projects as `queued`: Relay posts it when it queues a
message and again when it hands the message to the provider, and the payload does not say which.

The Relay client also provides draft upsert, catalog/version listing, publish, preview and
allowlisted test-send operations. Mount `community_base.mail.studio_urls` under `/studio/` for
delivery and template operations.

The catalog, versioned send, callback and reconciliation endpoints are package-pinned contracts for
Relay issues R1.3 and R1.4. FakeRelay proves them locally; real conformance is not claimed until
those issues merge.

## Relay contacts and subscriptions

`RelayContactsClient` (`community_base.mail.relay_contacts`) speaks Relay's contact and
subscription contracts for the site adoptions (A6.2). It is constructed with a base URL, an API key
and the Relay client slug; `configured_contacts_client(client)` reads `RELAY_BASE_URL` and
`RELAY_API_KEY`.

- `upsert_contact(email, audience, ...)`: `POST /api/contacts` with optional `tags`, subscription
  `status`, `verified`, `email_validation` and `suppression` inputs. `contact_status(email,
  audience)` reads the same document.
- `contact_preferences` and `update_contact_preferences`: `GET`/`PUT /api/contacts/preferences`
  for canonical category preferences.
- `replace_tags`, `add_tag`, `remove_tag`: `PUT /api/contacts/<id>/tags` and
  `POST`/`DELETE /api/contacts/<id>/tags/<slug>`. The contact id comes from an upsert or status
  response.
- `subscribe`, `unsubscribe`: `POST /api/subscriptions/subscribe|unsubscribe`; unsubscribe takes a
  `client`, `audience` or `global` scope.
- `request_verification` and `confirm_verification`: the double opt-in handoff over
  `POST /api/subscriptions/request-verification|confirm`. Relay delivers the confirm URL through
  the client-named template; the site hands the token from the message to
  `confirm_verification`, which returns the verified email and the resulting preference state.
- Errors raise `RelayContactsError` carrying a code, `status`, `retryable`, `ambiguous` and Relay
  validation field names. A POST timeout is `relay_ack_unknown` and is never auto-resent. Raised
  errors never contain recipient data.

Callback projection for contact-level events:

- `subscription.changed` and `delivery.bounced` callbacks are recorded on `CallbackEvent` with the
  transition `sequence` and `occurred_at`, so a site can read contact state in transition order
  regardless of delivery order. Bounces keep the monotonic delivery projection (`hard_bounced` or
  `retryable`).
- the `relay_callback_processed` signal (`community_base.mail.signals`) fires after each verified,
  deduplicated callback with the projected facts (`event_type`, `reason_code`, `state`,
  `sequence`, `occurred_at`, `delivery`). Sites connect receivers to update their own
  `unsubscribed` and `bounce_state` state; the payload carries identifiers and safe reason codes
  only.
- contract version 1 `subscription.changed` payloads carry no contact identity. A site correlates
  contact-level changes through its own records; Relay conformance for this flow: Not run here,
  needs R6.1.

Hooks:

- `MAIL_CONTEXT_RESOLVER`: callable receiving `delivery` and its persisted `context`; returns the
  ephemeral context passed to the selected backend. The default accounts resolver creates signed
  verification, password-reset and email-change links in the worker so bearer tokens are never
  retained in `EmailDelivery.context_data`.
- `MAIL_PREFERENCE_RESOLVER`: callable receiving `purpose`, `category`, `to`, and `user`; return
  true/none to allow, false or a safe reason code to suppress. The default accounts resolver
  suppresses globally unsubscribed users, permanent bounces and categories explicitly set false;
  users without shared preference fields remain allowed for composability.
- `MAIL_SEND_RECORDER`: optional callable `(delivery, rendered, result)` for transitional audit
  integration. The Relay backend previews the same published version and context before sending,
  then calls the recorder in the database transaction that marks the delivery provider-accepted.
  `rendered.subject` is therefore the subject Relay rendered for that immutable version. A recorder
  failure rolls back both its database writes and the delivery transition; the retry uses Relay's
  idempotency key and does not create a second provider message.
- `MAIL_TEMPLATE_VERSION_RESOLVER`: optional callable `(template_key) -> positive int`. The
  selected version is persisted when the durable delivery is created. With no resolver, version
  `1` remains the default. A queued worker retry and an exact `send()` replay use the version already
  stored on that delivery, even after a release changes or temporarily breaks the resolver. Other
  immutable input changes still conflict. A new logical send uses a new idempotency key and resolves
  the current version policy.
- `MAIL_TEMPLATE_OVERRIDE_LOADER`: optional callable `(template_key) -> (subject, body) | None`.
  Transitional sites may return `(subject, body, footer_note)` to preserve their existing footer.
- `MAIL_UNSUBSCRIBE_URL_BUILDER`: optional callable `(delivery) -> str | None` used only by the
  transitional `ses_local` backend. It returns `None` for mail that must not carry an unsubscribe
  action.
- `MAIL_VERIFY_EMAIL_URL_BUILDER`: optional callable `(delivery) -> str | None` used by
  `ses_local` to resolve short-lived verification links in the worker instead of durable context.

Delivery rows retain the non-secret JSON template context needed for durable execution and its
canonical hash, but never rendered bodies or bearer URLs. Callers must pass only retention-approved
template inputs; secret-bearing values are resolved by the worker at send time. Recipient addresses,
stored context and raw
unsubscribe tokens must never be logged, returned by APIs or placed in job payloads.

The DTC link-bridge contract tests were adapted for the package settings and URL configuration.
Site-owned exclusions are the legacy-path inventory, site branding, site response middleware,
Gunicorn access-log class and observability backend wiring; the package tests retain the route,
forwarding, outage, redirect, token-confidentiality and durable replay behavior.

## Enrollment-relative email sequences

Call `sequences.enroll(user=..., key=..., started_at=..., steps=...)` from the
site's enrollment transaction. Supply one `Step` per day, starting on day one
at enrollment. The package snapshots each step and deduplicates by user and
sequence key. Use a new key for a distinct run.

Configure `COMMUNITY_BASE["MAIL_SEQUENCE_ELIGIBILITY"]` with a site callable
that receives `key` and `user`. Return `Eligibility.READY` only for an active
member with a currently confirmed, subscribed mailbox. Return `WAIT` for
a pending confirmation and `STOP` for an unsubscribe. Call
`sequences.stop(user_id=..., key=...)` on opt-out so a subsequent resubscribe
does not silently restart the run. The mail worker rechecks eligibility and
the recipient address before passing a sequence delivery to Relay.
Relay applies the step category as a consent scope using `RELAY_AUDIENCE` and
`RELAY_CLIENT`. Supply `unsubscribe_url` via the delivery context resolver
for a body link and one-click headers.

Run `sequences.dispatch_due(key)` from a recurring site job. It queues
`cb_mail.deliver` through the usual durable mail interface. A delayed or
unconfirmed run waits and spaces its remaining steps by a day. Inspect
`enrollment.steps` for the original schedule and each linked delivery's
current state, and `enrollment.next_at` for the next scheduler attempt.
