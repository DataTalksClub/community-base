# Events

Use `community_base.events` for event identity, registration, reminders and integrations. It also
provides public pages, Studio operations and session APIs. The app has no imports from either
website, so each site can supply access rules and optional integrations through package settings.

## Install and mount

Add the app after the package kernel. Registration also needs the package accounts, jobs and mail
apps.

```python
INSTALLED_APPS = [
    "community_base.kernel",
    "community_base.accounts",
    "community_base.events",
    "community_base.api",
    "community_base.jobs",
    "community_base.mail",
    "community_base.studio",
]
```

Mount public routes below `events/`, session APIs below `api/v1/`, and event Studio routes below
the shared Studio prefix.

```python
from django.urls import include, path

from community_base.api.registry import urlpatterns as api_urlpatterns

urlpatterns = [
    path("events/", include("community_base.events.urls")),
    path("api/v1/", include((api_urlpatterns(), "cb_api"))),
    path("studio/", include("community_base.studio.urls")),
    path("studio/", include("community_base.events.studio_urls")),
]
```

Call `api_urlpatterns()` after Django loads the apps because `EventsConfig.ready()` registers the
event API definitions.

## Public routes and templates

Set `COMMUNITY_BASE["EVENT_URL_STYLE"]` to `slug` or `public_id`, and keep both route forms mounted
so requests to the other form receive a permanent redirect to the configured canonical URL. An
event is addressed by its canonical URL only; superseded paths return 404.

The package owns these stable URL names:

- `events_list` and `event_detail`
- `event_series_detail`, `event_series_redirect`, `event_series_register` and `event_series_cancel`
- `event_register`, `event_unregister` and `event_feedback`
- `event_registration_verify` and `event_registration_manage`
- `event_calendar`

You can override `event_list.html`, `event_detail.html`, `event_series.html`,
`registration_result.html` and `registration_manage.html` with the same paths under
`templates/events/`.

## Event series

`EventSeries` groups either a weekly recurring schedule (`cadence="weekly"`) or a curated
collection (`cadence="none"`). `EventSeries.visibility` is `public` (default) or `hidden`.
A hidden series is excluded from public event and series listings; its public series page
returns 404 unless the viewer is staff or authorized by the optional
`EVENT_SERIES_ENTITLEMENT_CHECK` hook. `is_active` is a separate flag that hides the public
series page from non-staff visitors regardless of `visibility`.

Reusable service helpers live in `community_base.events.series_lookup` (`resolve_event_series`)
and `community_base.events.services` (`attach_event_to_series`, `detach_event_from_series`,
`publish_series_drafts`, `is_entitled_for_series`, `public_series_queryset`,
`get_public_series`, `series_public_events`, `series_public_context`). Manage series, attach
or detach events, and publish draft occurrences from Studio (`events_studio_series_list`,
`events_studio_series_detail`, `events_studio_series_edit`) or the `event-series` API routes.

### Standing registration

`register_for_series` in `community_base.events.registration` is one standing `SeriesRegistration`
per member and series: every session still to come seats them, and so does each session that joins
the series later (`publish_event` and `attach_event_to_series` both run
`services.series_occurrence_joined`; a site that puts a published session into a series its own way
calls it too). Replayed registration preserves individual cancellations and skips. Explicitly
rejoining after ending a standing registration restores eligible seats cancelled by ending the
series registration. A direct seat or a session the member cancelled on its own stays as it was.

`cancel_series_registration` ends it. The standing row and its per-session skips go, the sessions
still to come lose the seats the standing registration created
(`acquisition_metadata["source"] == "series-registration"`), and a seat taken directly stays.
`unregister_from_event` on one session of a series the member is registered for records a
`SeriesOccurrenceOptOut` instead, so the rest of the series is kept.

Signals sent after the commit: `series_registered` (`standing`, `series`, `user`, `summary`,
`registrations` created), `series_occurrence_enrolled` (`series`, `event`, `user`, `registration`)
and `series_registration_cancelled` (`series`, `user`, `cancelled`). `event_registered` is sent for
every seat a fan-out creates, as it is for a direct registration.

The occurrence job takes the series lock, then checks the event again. This picks up a
standing signup that overlapped publication or attachment. Inside that transaction,
`series_occurrence_reconciled` (`event`, `series`) lets a site stage one idempotent mail batch
for the occurrence's seats. Any external submission belongs in a separate durable job.

### Derived audiences

A course's registrants did not ask for its sessions, so they are invited, not seated.
`community_base.events.audiences` runs one durable job, `events.invite_audiences`, when a session
that is still to come joins a series, and writes one `EventAudienceInvitation` per person
(unique per session and address, whichever audience named them). Nobody is invited to a session
they hold a seat for or that their standing registration covers. A session that is over, one linked
by `reconcile_events_into_series` (the backfills), and every session published before the hooks
were configured is never announced, so a deploy or a backfill sends nothing.

## Configuration and hooks

Configure `SITE_URL`, `ACCESS_POLICY` and `EVENT_URL_STYLE` in `COMMUNITY_BASE` for every site. Set
`EVENT_PRIVACY_NOTICE_VERSION` and `EVENT_NEWSLETTER_CONSENT_VERSION` in `COMMUNITY_BASE` to the
versions shown by the site registration form. Set `EVENT_ORGANIZER_EMAIL` and `EVENT_ORGANIZER_NAME`
in `community_base.config` for calendar output.

Set `ZOOM_ENABLED` only after providing the account ID, client ID and client secret. The Zoom
client accepts HTTPS endpoints and a timeout from 1 to 60 seconds. It never stores an OAuth token
or raw provider response.

You can provide these optional callables:

- `HOST_PROFILE_RESOLVER` maps a package host to a site profile URL.
- `EVENT_SERIES_ENTITLEMENT_CHECK` returns whether a user may access a hidden `EventSeries`.
- `EVENT_ENROLLMENT_GATE(user, event)` returns whether a fan-out may seat the member there, on
  top of the session being ahead and accessible (a site's registration rule, room left).
- `EVENT_ENROLLMENT_SEATER(event, user, enrollment=...)` seats a member the site's own way and
  returns `(registration, created)`; `(None, False)` holds the session back. The default creates a
  confirmed seat and never re-activates one.
- `EVENT_SEAT_RELEASER(registration)` ends one seat the standing registration created and returns
  whether it changed. The default cancels an active seat.
- `EVENT_SERIES_AUDIENCE_PROVIDER(series, event)` returns the relevant derived audiences
  (`SeriesAudience(key, recipients, label)` of `AudienceRecipient(email, context, user_id)`).
  Provide the account ID when known to match a seat or skip across addresses.
- `EVENT_AUDIENCE_INVITATION_MAILER(event, invitations)` records the site's mail for the
  invitations it is given and settles each with `record_invitation_outcome`, inside the job's
  transaction. Before submitting asynchronous mail, adapters can recheck current seats,
  cancellations and skips with `occurrence_invitation_exclusions(event)` and apply their own
  access and equivalent-mail checks. A standing registration with no occurrence seat does
  not exclude an eligible recipient. `community_base.events.E001` reports a provider without a
  mailer.
- `EVENT_BANNER_GENERATOR` returns a banner URL.
- `EVENT_WRITEUP_RESOLVER` returns a dictionary with `url` and `title`.
- `EVENT_RECORDING_PROCESSOR` converts an opaque provider reference into safe recording URLs.
- `EVENT_RECORDING_READY_HOOK` runs after recording URLs commit.

Django event callbacks for publish, cancel, reschedule, register and unregister run after the
surrounding transaction commits. Studio mutations call `STUDIO_AUDIT_WRITER` with an actor and
target reference.

## Jobs and mail

The app registers these durable handlers:

- `events.plan_reminders` and `events.send_reminder`
- `events.expire_registration_verifications`
- `events.invite_audiences` and `events.reconcile_series_occurrence`
- `events.sync_zoom`
- `events.process_recording`
- `events.invite_audiences`

Reminder planning and verification expiry run every 15 minutes, while provider jobs store scalar
IDs or opaque references. A durable `EventIntegrationAttempt` row prevents a retry from repeating
a Zoom mutation after a worker loses the response.

The app sends registration, reminder and guest-invitation mail through `community_base.mail`.
Verification and management tokens are created inside the mail worker and never stored in job or
delivery context.

## Session API ownership

All event API routes use cookie-session authentication and CSRF protection. Staff can manage
events, series, hosts and registrant lists. They can also queue guest invitations, Zoom sync and
recording processing. Members can read or cancel only their own registration and can submit
feedback only for that registration. Run the OpenAPI command after changing a route.

```bash
uv run python testproject/manage.py openapi --output community_base/api/openapi.json
uv run python testproject/manage.py openapi --check --output community_base/api/openapi.json
```

## Migration status

The package keeps the donor `events` app label. Its migrations are provisional and must remain
untagged until C4.3 records the exact donor migration inventory, verifies `replaces`, compares the
schemas and completes the database rehearsals.
