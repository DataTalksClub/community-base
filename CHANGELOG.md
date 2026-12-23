# Changelog

## 0.5.66

- Instantiate class-based `COURSEWORK_CERTIFICATE_REISSUE_BACKEND` targets in `resolve_reissue_backend`.

## 0.5.65

- Shorten `CertificateReissueItem` index name to satisfy Django `models.E034` (<= 30 characters).

## 0.5.64

- Add self-service profile name correction and certificate reissue with audit trail and retryable failure tracking.

## 0.5.63

- Add reusable stage-completion milestones and progress- or reply-driven inactivity nudges.

## 0.5.62

- Preserve the Relay client contract for delivery objects without sequence metadata.

## 0.5.61

- Add enrollment-relative email sequences with durable per-step delivery, verification and opt-out checks (AISL #2175).

## 0.5.60

- Relay client: an answer that is not a JSON object is no longer taken as Relay's refusal. An
  error status with an HTML or empty body (a WAF block or rate-limit page, a gateway error) and a
  success status without JSON are `retryable`, so `cb_mail.deliver` retries them with the job
  backoff up to `max_attempts` instead of marking the delivery `dead` on the first one. A JSON
  error from Relay (a `validation_error`, any 4xx with a body) stays permanent; 408, 425, 429 and
  5xx stay retryable.
- Relay mail: a send accepts Relay's own message statuses (`queued`, `sending`, `sent`, `failed`,
  `skipped`, `bounced`, `complained`, `duplicate_blocked`), which a replay of an already held key
  answers with. `sent`, `sending` and `duplicate_blocked` settle the delivery as
  `provider_accepted`, `skipped` as `suppressed`, `bounced` as `hard_bounced`, `complained` as
  `complained` and `failed` as `dead` with reason `send_failed`. They used to end as
  `dead / malformed_send_response` although Relay had sent the mail.

## 0.5.59

- `cb_mail.deliver` jobs created by `community_base.mail.send` now use `max_attempts=12`
  (was the default 5, ~75s of backoff), so transient Relay outages of 15+ minutes are retried
  instead of marking deliveries dead.

## 0.5.58

- Add `calendar_alternative` to durable mail transport options: `community_base.mail.send`
  accepts `extra={"calendar_alternative": {"content", "method", "name"}}`, the Relay backend
  forwards it as the native iTIP MIME part, and the memory backend captures it (event
  registration confirmations carry the ICS calendar invite beside the template body).

## 0.5.57

- Add `community_base.coursework.certificate_share`: one builder for every course certificate's
  share links and snippets (LinkedIn "Add to profile" and post, X post, an HTML embed for the
  learner's own page, a GitHub README Markdown badge and a personal-page Markdown link), plus the
  default share panel `community_base/coursework/_certificate_share_panel.html`.
- Add the public certificate page `coursework_certificate_public` (`certificates/<uuid>/`); the
  recipient sees the share panel there and on `coursework_certificate`. New settings
  `CERTIFICATE_ORGANIZATION_NAME` and `CERTIFICATE_ORGANIZATION_LINKEDIN_ID`.

## 0.5.56

- Add shared public course and event catalog feeds, a guide view, and llms.txt discovery.

## 0.5.55

- Add `community_base.curriculum.md_links` (`rewrite_md_links`,
  `rewrite_workshop_md_links`, `rewrite_cross_workshop_md_links`) extracted from
  AI Shipping Labs so both sites share one relative markdown link rewriter for
  course lessons, module overviews, and workshops.

## 0.5.54

- Schedule targeted homework, project submission, and peer-review reminders,
  and share durable notification jobs between manual and scheduled closeout (#432).

## 0.5.53

- Share automatic closure of dated homework, project submissions and peer reviews,
  with a 12-hour grace period and durable follow-up jobs for results and certificates (#431).

## 0.5.52

- Content sync keeps public repositories off the GitHub REST API when no GitHub
  App credentials are configured (DTC production incident 2026-12-09: every
  sync failed with "GitHub request failed with status 403" because the
  anonymous 60 requests/hour quota of the shared egress IP was exhausted by
  other processes). `GitHubClient` now resolves the commit from the git
  smart-HTTP ref advertisement (`github.com/<repo>.git/info/refs`) and
  downloads `codeload.github.com/<repo>/tar.gz/<sha>`, neither of which is
  charged against the REST quota. With App credentials the authenticated REST
  path is unchanged. A refused request now says why: `rate limited` vs
  `credentials rejected`/`forbidden`, the quota left, its reset time (UTC),
  `Retry-After` and GitHub's own message.

## 0.5.51

- Device login: a pending poll answers from the cache (website intake
  `14588913`). The first poll that finds its grant pending flags it in the
  default cache (`device-pending:<device code hash>`) for 30 seconds; the polls
  inside that window answer `authorization_pending` (or `slow_down`, from the
  cached poll time) with no database statement. Before, every poll read the
  grant and saved `last_poll_at` on the primary. Approving or denying marks the
  flag decided at once and again on commit, so the next poll reads the grant
  from the database; a cache outage takes the database path. Also released as
  0.5.48.1 from v0.5.48.

## 0.5.50

- Invite eligible course registrants who could not get a standing series seat
  (intake `5e92fca7`). An active seat, cancellation, or explicit occurrence
  opt-out still excludes the recipient. Adapters can identify a recipient by
  account ID and reuse the exclusion check at delivery time.

## 0.5.49

- A series registration stands for every session (intake `5e92fca7`, follow-up).
  `register_for_series` is safe to repeat: an existing standing registration is
  left as it is, so a second click or a replayed form adds no second
  `SeriesRegistration`, no second seat and no second mail, and the sessions the
  member skipped or cancelled since stay that way. Before, every repeat deleted
  the member's per-session opt-outs and re-confirmed the seats they cancelled.
- A fan-out never takes back a seat. `enroll_user_in_series` and
  `enroll_series_registrants_in_event` leave a seat the member already holds, in
  any state, exactly as it is and count it as already registered. A fan-out
  created seat carries `acquisition_metadata["source"] = "series-registration"`
  and `acquisition_metadata["series_enrollment"]` of `registration` (the member
  registered for the series) or `occurrence` (a session added later seated
  them). Sessions are seated soonest first.
- `cancel_series_registration(series, user)` ends a standing registration: the
  standing row and its per-session skips go, the sessions still to come lose the
  seats the standing registration created, and a seat taken directly stays. It
  returns `SeriesCancellationSummary(registered, cancelled)`.
- Explicit rejoin restores eligible future seats cancelled by the prior series
  cancellation and preserves individual session cancellations.
- A durable reconciliation pass serializes with standing signup after publication
  or attachment. The `series_occurrence_reconciled` signal lets sites stage a single
  occurrence batch after that pass, before derived audience invitations.
- New signals, each sent after the commit: `series_registered` (`series`,
  `user`, `summary`, `registrations`), `series_occurrence_enrolled` (`series`,
  `event`, `user`, `registration`) and `series_registration_cancelled`
  (`series`, `user`, `cancelled`).
- New `COMMUNITY_BASE` hooks, all optional; without them behavior is as above.
  `EVENT_ENROLLMENT_GATE(user, event)` adds a site's own rule to who a fan-out
  may seat (a registration rule, room left). `EVENT_ENROLLMENT_SEATER(event,
  user, enrollment=...)` seats a member the site's own way and returns
  `(registration, created)`, or `(None, False)` to hold the session back.
  `EVENT_SEAT_RELEASER(registration)` ends one seat and returns whether it
  changed.
- New route `event_series_cancel` and a package series page whose one primary
  action is "Register for all sessions", with the registered state and a
  "Cancel series registration" action. `series_public_context` adds
  `can_register_for_series` and `opted_out_event_ids`.
- New `EventAudienceInvitation` (migration `events.0005`) and
  `community_base.events.audiences`: a series' derived audience, for example the
  confirmed registrants of the course cohort it belongs to, is invited to each
  session that joins the series while still to come. One row per person and
  session (unique) is the record that they were invited, so a retry, a replay or
  a second audience never invites twice. Nobody is invited to a session they
  hold a seat for or that their standing registration covers. The work is one
  durable job, `events.invite_audiences`, per session and series, queued by
  `services.series_occurrence_joined` (run by `publish_event` and
  `attach_event_to_series`). The package sends nothing: a site supplies the
  audience through `EVENT_SERIES_AUDIENCE_PROVIDER(series, event)` and the mail through
  `EVENT_AUDIENCE_INVITATION_MAILER(event, invitations)`, which settles each
  invitation with `record_invitation_outcome` inside the job's transaction.
  A session that is over, one linked in bulk by `reconcile_events_into_series`,
  and every session published before the hooks were set is never announced, so
  a deploy or a backfill sends nothing. `community_base.events.E001` reports an
  audience provider without a mailer.
- `tests/events/test_series_standing_registration.py` pins the series
  registration contract AI Shipping Labs settled in its native events app
  (issues #857 and #1460) against the package functions.

## 0.5.48

- A service announcement stays Queued until Relay reports a send (intake `9a29c3d8`).
  In v0.5.46 a recipient counted as sent as soon as Relay held the message, so a
  batch Relay had only queued read as Sent. `queued`, `leased`, `retryable` and
  `ambiguous` deliveries now count as not sent; only `provider_accepted` and
  `delivered` do. A member Relay holds stays `pending` on its recipient row.
- A `delivery.accepted` callback projects as `queued`, and its `CallbackEvent` records
  that state. Relay posts the event when it queues a message and again when it hands
  the message to the provider, and the payload does not say which. It announces no
  permanent failure at all.
- The package reads an announcement back from Relay. The submission job schedules
  `cb_mail.check_service_announcement`, which runs `reconcile_deliveries` over
  `GET /api/transactional/messages?since=` and stores what Relay reports. Reads follow
  after 4, 15, 60 and 360 minutes until every recipient has an outcome. One read
  covers the whole announcement in pages, never a request per recipient.
- `reconcile_deliveries` reads a window longer than Relay's 1000-row page to its end
  and returns the cursor it reached and whether Relay's list ended. It read nothing
  past the first page before.
- `summarize_announcements` returns `queued_count` and `settled`; `pending_count`
  keeps meaning the recipients Relay never accepted. The announcement detail page
  shows a Queued at Relay count in place of the Recipients tile and names the
  audience size in its status line. A site that overrides
  `community_base/mail/announcements/detail.html` can bind a tile to
  `summary.queued_count`.
- `FakeRelay` answers the message list as Relay does: only messages updated at or
  after `since`, oldest first, capped at 1000 rows.
- The committed `studio.css` is rebuilt. It lacked `grid-cols-2` and `sm:grid-cols-3`,
  so the announcement delivery tiles stacked in one column; they now lay out 3 x 2 on
  desktop and 2 x 3 on a phone.
- No migration, setting or job schedule is added.

## 0.5.46

- The announcement Studio routes and the Announcements menu entry exist only where the
  site sets `SERVICE_ANNOUNCEMENT_ADAPTER`; a site that has not adopted the flow
  mounts and resolves nothing. Event lock queries lock the base row only
  (`of=("self",)`) so nullable `select_related` joins work on PostgreSQL.
- Staff can send one service announcement to everyone registered for an event, a
  series or a cohort (intake `5e92fca7`). A site supplies the audience through
  `SERVICE_ANNOUNCEMENT_ADAPTER`; Studio gets compose, preview, draft and
  delivery pages under Mail, Announcements.
- An announcement reaches Relay as one immutable batch (intake `5166aaf2`).
  Queueing freezes the audience and records one durable delivery per recipient
  with no delivery job, and the submission job sends exactly those rows in one
  `POST /api/transient-recipient-lists/transactional-send` under the stable key
  `sa:<announcement id>`. A retry is a replay at Relay, never a second send.
  Before this correction the first draft sent one transactional mail job per
  recipient and marked recipients Sent before Relay had been contacted.
  `tests/mail/test_service_announcements_batch.py` fails seven ways on that
  draft.
- Studio shows what Relay reports for an announcement, not local acceptance. A
  recipient counts as sent once Relay holds a message for them and as delivered
  only once Relay says so; a submission Relay never accepted is shown as failed
  with the job's error.
- `community_base.mail.batch` is the reusable half: `send(..., enqueue=False)`
  records a delivery without its job, `build_batch` freezes pending deliveries
  into one submission and `submit_batch` sends it. New settings `RELAY_AUDIENCE`
  and `RELAY_CLIENT` name the Relay scope every batch request carries. A batch
  cannot pin a template version and does not call `MAIL_SEND_RECORDER`.
- Course events reconcile into their `EventSeries` idempotently through
  `community_base.events.series_sync`, and `community_base.events.reminder_engine`
  runs AISL's 24 hour and 20 minute reminder cycle behind a site adapter.
- `community_base.events.reminder_planning` plans one reminder per registration
  through `plan_due_reminders` and keeps pending reminders in step with
  rescheduled or cancelled events through `reconcile_pending_reminders`, each
  inside its own transaction.
- Migration `cb_mail.0007` adds the announcement submission job, Relay's
  acceptance time and the `suppressed` announcement status.

## 0.5.45

- CLI device login is one shared loop for every app (intake `3200b997`).
  `community_base.device_login.device_login` now runs `dtc_device_login` from
  DataTalksClub/auth (new dependency `dtc-shared-auth`, the module the DataOps
  and Dapier CLIs use) through a requests/httpx adapter, so the `dtc` and `asl`
  CLIs print the same prompt, raise the same concrete errors and retry
  transient network failures the same way (connection/TLS errors and 5xx
  answers; `network_error` after 20 consecutive failures).
  `community_base.device_login.DeviceLoginError` is `dtc_device_login.DeviceLoginError`
  (`message, code, description`). `device_login()` keeps its keyword API and adds
  `sleeper=`/`clock=` for tests.
- Device-login endpoints add the RFC `error_description` next to `message`.
  A site minter that refuses with `ValueError` (for example DTC when the
  approver lacks event or launch read access) now answers `access_denied` with
  the reason instead of an HTTP 500, and its partial writes roll back.

## 0.5.44

- Homework steps read the learner's draft with a plain routed query instead of
  `exists()` plus `get_or_create` (whose lookup always goes to the write
  database), and a save no longer reads the draft back after its
  revision-checked `UPDATE` (DTC intake `df83d0ef`). A save is now one draft read
  and one write. Every save checks the draft it read against the posted
  revision and token and re-reads the write database when they differ, so a
  lagging read replica can never drop a saved answer. `save_answer` and
  `save_final_fields` accept the already-read `draft=`.

## 0.5.43

- Pool HTTPS/TLS connections across Relay clients via a fork-safe process-wide
  `RequestsTransport` (`HTTPAdapter` pool, cookie-blocking policy) shared by
  `RelayClient`, `RelayMailClient`, and `RelayContactsClient`.
- Offload best-effort `on_commit` Relay webhook submission off the web request
  thread via a bounded fork-safe background thread pool in
  `community_base.jobs.backends.relay` (`RELAY_SUBMIT_ASYNC`, default `True`).
  Failures and queue saturation log `durable_job_submit_failed` /
  `durable_job_submit_queue_full` loudly without exception text, leaving the
  durable `JobIntent` in `pending` state for retry by `jobs_run_due`.

## 0.5.42

- Event series parity with AI Shipping Labs (intake `eae4bdb7`):
  - `EventSeries` model methods and properties: Markdown `description_html` rendering on save,
    `get_absolute_url()`, `published_event_count`, `is_publicly_visible()`, `cadence_prefix`,
    `list_badge_label`, `is_regular_cadence`, and `schedule_label`. No migrations.
  - Canonical lookup service in `community_base.events.series_lookup` (`resolve_event_series`,
    `EventSeriesLookupResult`, `EventSeriesLookupStatus`).
  - Series-event operations and public read helpers in `community_base.events.services`
    (`attach_event_to_series`, `detach_event_from_series`, `publish_series_drafts`,
    `is_entitled_for_series`, `public_series_queryset`, `get_public_series`,
    `series_public_events`, `series_public_context`) and optional
    `COMMUNITY_BASE["EVENT_SERIES_ENTITLEMENT_CHECK"]` hook.
  - Series registration helpers in `community_base.events.registration` (`clear_series_opt_outs`,
    `record_series_opt_out`, `register_occurrence_with_series`, `series_registration_summary`).
  - Public series routes (`event_series_detail`, `event_series_redirect`, `event_series_register`)
    with overridable `templates/events/event_series.html`.
  - Studio series list, detail, create/edit, attach/detach, and publish-all views and templates
    using shared Studio design components, plus staff API detail/attach/detach routes.

## 0.5.41

- Staff-triggered project results email for exact attempt submitters (`C5.2t`, #427):
  `community_base.coursework.project_results_notifications` (`preview_project_results_notifications`,
  `send_project_results_notifications`, `get_project_results_notification_status`,
  `retry_failed_project_results_notifications`), `PROJECT_RESULTS_PURPOSE = "coursework.project_results"`,
  `COURSEWORK_PROJECT_RESULTS_URL_BUILDER` hook, `ProjectResultsNotification` and
  `ProjectResultsNotificationRecipient` models (migration `cb_coursework.0009`), and Studio
  preview, send, and retry views.

## 0.5.40

- Attempt-scoped graduate certificate orchestration and private preview (#428): `community_base.coursework.attempt_certificates` (`evaluate_attempt_certificates`, `generate_missing_attempt_certificates`, `render_private_certificate_preview`, `ExistingCertificate`, `CompletionPolicyDecision`, `CertificateStatus`). No migrations.

## 0.5.39

- Learner attempt flow extracted from AI Shipping Labs: `coursework.attempt_flow`
  (`attempt_nav_items`, `learner_attempt_phases`, `phase_row`, `criteria_page_context`,
  `review_heading`), review autosave (`peer_review_form.autosave` + static
  `community_base/peer_review_autosave.js`), and a duck-typed `send_review_assigned_notifications`
  for sites that assign reviews with their own models. No migrations.
- Stored review criteria lacking optional keys render instead of raising `KeyError`:
  `project_criteria.normalize_stored_criteria`, applied by `evaluation_form` and `criteria_summary`.
- Refresh cached project criteria assignment on reassignment (#426).

## 0.5.38

- Homework state change with CMP parity (intake `52159dbe`): `community_base.coursework.homework_state`
  (`set_homework_state`, `close_homework`, `parse_homework_state`, `InvalidHomeworkState`), staff
  bearer routes `GET`/`POST courses/<course>/cohorts/<cohort>/homeworks/<homework>/state` and
  `POST .../close` (scopes `coursework.read`/`coursework.write`, in `staff_api_views` beside the
  peer-review routes), and the Studio action `coursework_studio_homework_set_state`
  with a state select and Close button on the homework detail page. No migrations.
- Reusable standalone review criteria sets and per-project references (#425): `review_criteria`
  content-sync kind, `ReviewCriteriaSet` and `ProjectCriteriaSetAssignment` models (migration
  `cb_coursework.0008`), criteria-set resolution helpers in `coursework.project_criteria`.

## 0.5.37

- Extract peer-review, YAML criteria, commit lookup, and staff API from AISL (#422):
  `project_criteria`, `project_results`, `peer_review_form`, `peer_pseudonym`,
  `project_state`, `project_phase`, `github_commit`, `staff_api_views`,
  `set_project_state` / `close_peer_review` management commands, and
  `coursework.review_assigned` email dispatch. No migrations.

- Trim `community_base.curriculum.rendering` to `render_annotated_markdown`,
  `ANNOTATED_CODE_BLOCK_TEMPLATE`, and `ANNOTATED_CODE_BLOCK_HEADING`, removing the
  re-exports of `community_base.content_sync.rendering` (`inject_heading_ids`,
  `plain_text`, `render_document`, `render_markdown`, `sanitize_rendered_html`,
  `strip_leading_title_h1`) after moving AI Shipping Labs onto
  `community_base.content_sync.rendering` (`t1832u`, intake `539c865f`). No
  migrations.
- Remove uncalled public helpers and compatibility shims (`t1832u`, intake `76b1c14d`):
  `community_base.events.registration.unregister_from_series`,
  `community_base.knowledge_base.hierarchy.sibling_navigation`, the shadowed
  `studio/base.html` template shell (`community_base/studio/base.html` remains the
  shared Studio shell), and `CohortGraph.curriculum_format` together with
  `FORMAT_LEGACY` and `FORMAT_MODULES` in `community_base.curriculum.source`. No
  migrations.

## 0.5.36

- C3.2b: restore shared questionnaire service helpers and add configurable LLM, provider identity
  and runtime onboarding settings seams. Preserve legacy onboarding prompt/option aliases when
  rerouting draft responses. No migrations.

## 0.5.35

- Relay mail: immutable template version selection via `MAIL_TEMPLATE_VERSION_RESOLVER`
  (default version 1 unchanged; recorded version replays without re-resolving), real
  post-acceptance send recording via `MAIL_SEND_RECORDER` (truthful previewed subject
  and bodies; recorder failure rolls back the accepted projection), and preview
  parsing matching the deployed top-level Relay document. No migrations.

## 0.5.34

- #415 / C1.2c: preserve singleton Reply-To and CC/BCC recipient lists on the native
  Relay mail request. Multiple Reply-To addresses fail safely before HTTP because
  Relay currently accepts one address. SES delivery behavior is unchanged. No migrations.

## 0.5.33

- Remove duplicate `role="status"` from the device login identity banner to resolve
  strict ARIA live-region resolution in Playwright and screen readers. No migrations.

## 0.5.32

- Shared admin device login hardening and CLI integration:
  canonical dakit fonts and styling, same-network warning, dakit code normalization,
  and CLI polling fix (`/api/auth/device/token`). Export `default_label` and
  `save_private_json` / `read_private_json` for site CLIs. No migrations.

## 0.5.31

- Device login routes are slashless (`/device`, `/api/auth/device`, `/token`,
  `/pending`, `/approve`): consuming sites strip trailing slashes, and a 301
  would turn the CLI POST into a GET. No migrations.

## 0.5.30

- New shared app `community_base.device_login`: admin-only CLI device login (RFC 8628-shaped).
  `POST /api/auth/device/` starts a short-lived grant and returns the user code plus the
  verification URL; `POST /api/auth/device/token` polls to approval, denial or expiry;
  `GET /device/` is the session verification page (anonymous users go through `LOGIN_URL`,
  so Google sign-in works as today) backed by `pending`/`approve` JSON endpoints. Only
  admins approve (default `is_staff or is_superuser`, overridable via
  `DEVICE_LOGIN_ADMIN_CHECK`); normal users get an `admin_only` refusal and no token is
  minted. Grants are single use with hashed codes at rest, poll pacing, per-IP budgets
  and a shared attempt budget. The default minter issues a staff `community_base.api` key;
  sites mint their own operator credential through `DEVICE_LOGIN_TOKEN_MINTER`. Ships the
  shared CLI loop (`client.device_login`) and atomic 0600 credential writes
  (`storage.save_private_json`). Appends `cb_device_login.0001_initial`. Device login is
  the preferred operator sign-in; existing admin tokens keep working.

## 0.5.29

- DataTalksClub/website#462: content sync no longer refuses a repository that tracks agent or
  editor tooling symlinks such as `.claude/skills -> ../.agents/skills`. A symlink, to a file or a
  directory, inside a top-level dot-directory (first path segment starts with `.`) is skipped by
  both checkout paths, `ImmutableCheckout` (disk) and `_extract_archive` (GitHub tarball): it is
  never followed or written, is absent from `files()` and the manifest, does not count toward
  `max_files`, and is listed on the new `checkout.skipped_links`. `sync_content_source` records
  each skipped path in `SyncLog.warnings` as `Ignored symlink outside content: <path>`, capped at
  20 entries plus a count, and the sync still succeeds. Every other symlink still fails the sync:
  a non-dot top level, a nested dot-directory (`faq/.hidden/link`), or a top-level dot-named link
  itself. Hard links, devices and FIFOs refuse everywhere, and regular files in dot-directories
  are snapshotted as before. No migrations.

## 0.5.28

- #412: render the shared project submission status time explicitly in UTC
  (`N j, Y, P (e)` inside `{% timezone 'UTC' %}`); the machine `datetime` attribute is unchanged.
  DataTalksClub's accessibility registry flagged the naive visible saved-at time on the learner
  project surface (`date/time text has no explicit timezone`).
- C5.2q (#396): preserve valid project repository URLs through 500 characters in the shared model and form;
  reject 501 characters without truncation. The form derives capacity from model metadata.
  Existing URL validation, host restrictions, access, lifecycle, controls and layout remain.
- Append `cb_coursework.0007_alter_projectsubmission_github_link`. Narrowing back to 200 after
  longer writes is unsafe; retain the widened schema for application rollback unless a separate
  safe narrowing rehearsal exists. Fresh SQLite and safe synthetic reversal do not establish
  PostgreSQL enforcement, populated donor equivalence or adoption compatibility. Release and
  consumer pin work remain separately coordinated outside the guard release inventory.
- C7.12i (#406): preserve DTC article metadata, publication/media provenance and deterministic
  identity during conversion. Admit only balanced Liquid raw wrappers around one closed fenced
  code block, preserving the enclosed bytes, and retain supported YouTube include line boundaries;
  malformed wrappers and unknown includes still refuse. Public converter entry points, UUID/report
  identity, replay behavior and other profiles remain stable. Full 55-article parity, remaining
  include-bearing candidates, consumer verification, release and DTC adoption remain separate.

## 0.5.25

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.24; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). No
migrations are added in this release.

- C5.2p (#376, PR #390): add the visible, non-secret
  `COURSEWORK_AUTOMATION_ENABLED` runtime guard, default `true`, with consumer-first declaration
  and a public immutable policy contract at guard version `"1"`. The policy reports the five
  registered formation, expiry and reminder handlers and the three direct pooled operations.
  When a consumer resolves the setting to `false`, all eight entries stop before coursework
  queries, writes, hooks or mail while retaining their successful no-op returns, job registration
  and transport bookkeeping. Learner submission/review actions, explicit scoring calculation and
  persistence, and deadline-mode operator scoring remain available. Workers read database
  overrides per call; web processes use the existing stamp-cache contract, and consumer rollout
  owns any required cross-process cache or restart proof. No learner UI, generic configuration
  framework, model or migration change.

- C7.32 (#394): share curriculum collection read-error scope between the course parser and
  source validator, preserving collection isolation, parser rejection and semantic diagnostics.

## 0.5.24

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.23; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). No
migrations are added in this release.

- C7.12g (#379): keep the package course parser as the single converted-course owner while
  supporting one conflict-checked site adapter for policy, render-only graph changes, atomic host
  extensions and rich reporting. Preserve the ordinary package path, structural and homework
  identity, per-item rollback and valid siblings, fatal checkout boundaries, provenance and stale
  cleanup. Immutable release and AISL adoption remain separate.

- C7.12h (#381): make the package the sole converted wiki and documentation
  page parser, storage and cleanup owner. Add a bounded site projection and
  reporting adapter while preserving package defaults, page identity,
  provenance, family-scoped diagnostics, partial sibling imports and safe
  cleanup. No migration, setting, generic registry, UI or site import change.

## 0.5.23

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.22; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). No
migrations are added in this release.

- C7.12f (#378): support consumer-owned instructor Host models without a `kind` field. The course
  importer applies `kind="instructor"` only when the installed Host defines that concrete field;
  package Host lookup and creation, identity, ordering and biography updates remain unchanged.
  No migration, setting, parser-routing or UI change.

## 0.5.22

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.21; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). No
migrations are added in this release.

- C7.12e (#373): resolve imported course instructors through the installed `events.Host`
  relation. Support consumers retaining their own events app, including instructor-free
  imports, without importing package events models. Preserve host identity, order and biography
  updates. No migrations or site UI changes; tagged AISL adoption remains separate.

## 0.5.21

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.20; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). No
migrations are added in this release.

- C7.12c (#363): preserve semantic `section` and `aside` include containers through the shared
  sanitizer. Keep existing media hooks, iframe rejection and public rendering APIs unchanged;
  isolate the existing HTML policy from the renderer. AISL article rendering and media hydration
  still require separate site adoption and visible-output verification in #1851.

- C7.12d (#366): refuse a cohort with nonempty legacy `flow` before rewriting its manifest or
  homework. Preserve ordered module/project placement in the untouched source and continue
  unrelated valid scopes. DTC source/import/projection mapping remains required before adoption.

## 0.5.20

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.19; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). No
migrations are added in this release.

- C7.12b (#347): preserve mixed module, direct unit and YAML-homework order and identities in the
  one-time course converter. Carry legacy `units:` list order, module section and bonus metadata,
  stored slugs, course-tree homework questions, both cohort binding forms and project references.
  Validate proposed mixed and bound output through the shared readers, keep affected refused inputs
  unchanged while unrelated valid files convert, and identify dry-run changes as proposals. Live
  source conversion and cutover remain A7.3/D7.4.

## 0.5.19

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`, unchanged from v0.5.18; `C3.7` and
`C4.3` may still rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). It adds
one package-owned migration, `cb_coursework.0006_project_module_commit_id_field`, which is not a
kept-label migration. Both changes default to today's behaviour for sites that do not opt in.

- C5.2n (PR #352): the shared, embeddable project submission form (AI-Shipping-Labs/website#1696).
  `coursework.project_forms` adds `ProjectSubmissionForm` (building blocks in `project_form_fields`)
  and `coursework.project_submission_flow` adds `build_project_submission_form` and
  `process_project_submission`, rendered by `coursework/_project_submission_form.html`: GitHub link,
  commit ID, learning in public links, time spent, an optional certificate name and a status line,
  with CMP's validation and a deadline lock. New `COMMUNITY_BASE` key
  `COURSEWORK_PROJECT_CERTIFICATE_NAME_FIELD` (default `True`). `submit_project` gains
  `before_save`, and `projects` gains `project_accepts_submissions` and `submission_editable`. The
  package project page now uses the form and posts after the due date are refused. Sites add fields
  (such as a FAQ contribution URL) by subclassing the form. No migration.
- C5.2m (#350, PR #351): coursework adoption gaps for AISL (AI-Shipping-Labs/website#1696).
  Migration `cb_coursework.0006_project_module_commit_id_field` adds a nullable `Project.module` FK
  (`SET_NULL`, like `Homework.module`) and `Project.commit_id_field` (default `True`), and makes
  `ProjectSubmission.commit_id` blank-able; a commit id is still required whenever the project's
  toggle is on. New `COMMUNITY_BASE` keys `COURSEWORK_STUDIO_ENABLED` and
  `COURSEWORK_MEMBER_API_ENABLED` (both default `True`) let a site install coursework with no
  package Studio section and no member API routes. CMP and DTC behaviour is unchanged by default.

## 0.5.18

Adoption-provisional under D33. This release retains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`; `C3.7` and `C4.3` may still
rewrite them, and donor-schema adoption remains gated on `C5.3` (0.6.0). Those migrations are
unchanged from v0.5.17. This release adds two package-owned migrations:
`cb_coursework.0005_authored_homework_metadata` and
`cb_curriculum.0005_module_unit_source_sibling_position`. Neither is a kept-label migration.

- C5.4a (#335, PR #336): preserve unit identities and learner links when a stable source unit
  moves between modules, including valid destination swaps. Reject ambiguous identities and
  destination conflicts before writes; retain existing missing-ID and slug-fallback behavior.
- C5.4b (#338, PR #339): preserve module, child and learner-linked identities during reparenting,
  promotion and demotion. Apply the complete module tree before retiring stale source modules.
- C5.4c (#341, PR #342): import course-tree `homework.yaml` with its `homework.md` companion through
  explicit cohort bindings. Preserve stable unit/question identities and authored question order;
  add optional question step labels and homework stepper metadata. Keep cohort-manifest encrypted
  answers separate from the course-tree answer representation, and keep unrevealed answers out of
  learner projections. The new coursework migration adds these source metadata fields with
  backward-compatible defaults.
- C5.4 (#306, PR #346): accept ordered direct lessons, YAML homework and child modules together.
  Store authored mixed-sibling position separately from public and cohort order, in nullable,
  non-editable Module and Unit fields. Reuse one prefetched tree for syllabus and reader
  projections, retaining existing flat output/routes and adding ancestry-scoped generic nested
  destinations. Validate host-owned project-module references through a registered reader.
- Security (#344, PR #345): require PyJWT 2.14 or newer so a malformed RSA key does not abort an
  entire JWK set. Existing token verification and authentication policies are unchanged.

The shared parser capability does not complete source conversion or site adoption. C7.12b (#347)
remains pending: the one-time converter still needs mixed-tree, YAML-homework, authored-order and
metadata preservation corrections. DTC/AISL pin changes require their own verification and must
preserve existing UI, routes and features. DTC development recovery and donor compatibility remain
separate open gates.

## 0.5.17

Adoption-provisional. This release still contains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`; `C3.7` and `C4.3` may still
rewrite them, and donor adoption happens from `C5.3`, not from this tag. It adds one package-owned
migration, `cb_coursework.0004_optional_self_paced_due_dates` (nullable due dates), which is not a
kept-label migration.

- C5.2l (#323): self-paced coursework follows the owner's spec. A pooled batch of `n + 1` sends
  exactly one `coursework.pool_ready` email per member, with the review count, the batch due date
  and a direct link to each assigned review (new `COURSEWORK_REVIEW_URL_BUILDER` hook); pooled
  batches no longer also send `coursework.review_assigned`. Every batch a backlog allows forms per
  trigger, and a new `coursework.form_pooled_batches` job (every 15 minutes) forms missed batches.
  Homework and project due dates are optional for a self-paced cohort (migration
  `cb_coursework.0004`), a pooled project row shows no deadline before assignment, and self-paced
  work gets no deadline reminders. A self-paced homework is scored for the learner on submit,
  counts on the leaderboard at once, reveals correctness and correct answers, and accepts no
  second submission. `homework_steps` gains the optional `Assignment.question_results`
  descriptor. Dated cohorts are unchanged.

## 0.5.16

Adoption-provisional. This release still contains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`; `C3.7` and `C4.3` may still
rewrite them, and donor adoption happens from `C5.3`, not from this tag.

- C5.2ga (#329): share the Relay template-key policy with transitional SES file templates so
  existing dotted coursework purposes render and deliver. Keep purpose names, template content,
  override loading and delivery behavior unchanged.
- C5.2ja (#327): record the completed v0.5.15 homework form correction in the shared plan status.
- Course unification (#328): publish the updated simplification plan, retirement inventory and
  coordination evidence; this documentation does not change runtime behavior.

## 0.5.15

Adoption-provisional. This release still contains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`; `C3.7` and `C4.3` may still
rewrite them, and donor adoption happens from `C5.3`, not from this tag.

- C5.2ja (#324): retain attempted final-field input on open homework review forms after validation
  errors and stale draft revisions, without saving failed writes or changing closed reviews.
- C3.2a (#319): record completion of the persona catalog renderer already released in v0.5.14;
  this PR changed plan status only.
- Course unification plan (#321): document the AISL, DTC and package simplification sequence and
  evidence without changing runtime behavior.
- DTC fresh adoption plan (#322): scope the authorized development data reset and the source,
  feature and compatibility checks required before a DTC course cutover. AISL data remains protected.

## 0.5.14

Adoption-provisional. This release still contains the nine provisional kept-label migrations
listed in `docs/plan/evidence/release-readiness-2026-09-17.md`; `C3.7` and `C4.3` may still
rewrite them, and donor adoption happens from `C5.3`, not from this tag.

- C3.2a (#316): expose the existing pure persona catalog renderer as a supported package API,
  preserving exact prompt output and private import aliases so AISL can remove its duplicate
  in AI-Shipping-Labs/website#1844 without changing visible onboarding behavior.

## 0.5.13

- C5.2k (#312): move the course management platform's per-project learner row into
  `coursework.project_rows` unchanged: stage, badge label, pill surface, link target and
  deadline for every project state, the review-completed threshold, and pooled projects staged
  by `review_state`. Adds `project_rows_for_cohort` and the `coursework/_project_row.html` include.

## 0.5.12

- #308: share compact, accessible homework Review rows with expandable long answers and distinct
  accepted/draft snapshots. Add a configurable Learning in Public link editor that preserves
  autosave, supports an optional blank state, and falls back to a plain textarea without JavaScript.

## 0.5.11

- #301: add a six-state learner homework descriptor and a read-only helper for rendering the same
  state in navigation and homework pages. Closed/scored review keeps the accepted snapshot and
  submission time primary, shows changed drafts separately, and omits submit controls.

## 0.5.10

- Homework review replaces retired choice keys with a clear fallback message, and the stepper
  explains that saved answers remain drafts until the learner submits them.

## 0.5.9

- Add semantic labels for shared homework steps, distinguish accepted submissions from saved
  drafts, and support route-based step URLs while preserving query-string bookmarks.

## 0.5.8

- #297: add an optional source-authored `syllabus_section` heading to top-level course modules,
  carry it through parsing and import into the shared curriculum model, and document the course
  format contract. The heading is presentation metadata and does not affect module ordering,
  access, or progress.

## 0.5.7

- Homework steps: a failed autosave no longer silently loses the learner's choice.
  The stepper intercepts clicks document-wide (links inside `.homework-steps` or a
  `[data-homework-autosave-nav]` container, including the host reader sidebar and
  breadcrumbs), flushes dirty and pending saves before navigating, stays on the page
  when the flush fails, and warns on `beforeunload`. Save-failure wording names the
  recovery ("retry before leaving this page", "Reload this page to get the latest
  version") and separates 409 another-tab conflicts from 403 no-longer-accepted saves.
  A GET without a step param resumes to the review step with the submitted banner when
  the host assignment context marks the homework submitted.
  AI-Shipping-Labs/website#1813.

## 0.5.6

- Events: cancelling an event now notifies its guests. `cancel_event` is idempotent,
  skips the event's pending reminders, and after commit dispatches an
  `events.notify_cancellation` job that sends one `events.event_cancelled` mail per
  active registration, deduped by registration and `ics_sequence`; inactive
  registrations are never mailed. The mail context resolves the absolute event URL and
  a `calendar_cancel_url`: for a cancelled event `calendar.ics` serves a
  `METHOD:CANCEL` invite, so a guest who opens the link removes the calendar entry.
  Cancelled events keep their detail page with a Cancelled badge and
  `schema.org` `EventCancelled` status instead of returning 404, while staying out of
  public listings; registration remains closed. The reminder send handler skips
  reminders whose event is no longer upcoming.

## 0.5.5

- C5.2i: add an optional `homework_steps` app with per-question resumable drafts,
  revision-guarded saves, an accessible inline stepper, and a host-owned final submission
  adapter. The stock coursework adapter is available when a site uses package coursework rows.
- On-call: `scripts/watch-ci.py` watches a package pull request until CI,
  plan-check and both Cross-repo consumer jobs reach a verdict. Dispatch
  `.claude/agents/oncall-engineer.md` after opening or pushing a PR; the
  orchestrator does not poll GitHub Actions.
- C7.31: a shared public page must stay usable before a site writes its `cb-`
  rules. Ugly is acceptable; an action that cannot be found is not. Fields and
  the primary action are blocks under the browser default stylesheet. The
  unsubscribe submit is no longer an inline sibling of the last radio label.
  Colour and button chrome stay site-owned (A7.5, D7.6).
- P16: the DataTalksClub consumer job no longer treats Gate B `pyproject.toml` /
  `uv.lock` seal failures as package regressions. The link step rewrites those
  files on every run; playbook P16 already called that an artefact.
- C7.12a: the sanitiser keeps `target="_blank"` on links and `data-event-widget`
  on the event-widget placeholder, so those two site extensions no longer render
  a stripped link or a permanent "Loading" state. Course testimonials may carry
  `company` (D42). Conversion profiles `aisl-content` and `aisl-workshops` exist
  for the two AI-Shipping-Labs repositories that C7.12 left unprofiled. Member
  wiki storage stays an A7.2a ruling: the shipped `aisl-wiki` profile still
  writes the package wiki kind.
- C7.24: wire up two config capabilities that existed in the code and reached no operator.
  `service.unset(key, actor_ref, reason)` had no caller and no test; the Studio settings page now
  has a "clear override" control per database-backed field, which calls it and records the same
  `SettingChange` audit trail a `set` gets. `registry.declare()`'s `requires_restart` flag was
  written and never read; a field declared with it now carries a "Requires restart" badge in
  Studio at the moment the operator edits it, and saving a group that actually changes or clears
  such a field adds a warning message naming the keys that need a restart.
- C7.30: every shared public template owns the `main` landmark. Seven pages that
  previously left it to the site's chrome now wrap themselves in
  `<main class="cb-page">`, matching the other 34, so a site seam that opens no
  `main` gets exactly one on every package public page and a seam that opens one
  is warned (`community_base.kernel.W005`) rather than producing a nested
  landmark on some routes and none on others.

## 0.5.4

- C7.25: shared public templates extend a package-owned seam,
  `community_base/public/base.html`, instead of the site's `base.html` directly. Django drops the
  content of an undefined block in silence, so a site whose chrome names its slots differently was
  serving package pages with the body missing and nothing raised: AI-Shipping-Labs' mounted
  unsubscribe page returned 21kB of chrome and no form. A site whose base defines `title`,
  `meta_description`, `page_head_metadata`, `content` and `extra_js` does nothing and renders
  byte-identically; a site that names them differently overrides that one path and maps its names
  on, instead of forking templates. `manage.py check` now reads the chain above the seam:
  `community_base.kernel.E001` (a missing `content`) is an error, the other four are warnings, and
  `E002` means the chain could not be read. Adopting sites need the override before pinning this,
  because the error is a system check and Django runs those before tests.
- C7.26: Studio impersonation resolves the site's own authentication backend from
  `AUTHENTICATION_BACKENDS` rather than hardcoding `ModelBackend`, and derives its sensitive
  return prefixes from the mounted Studio URLconf rather than from literal paths. A site with only
  a custom backend previously had the operator go anonymous on the next request with no way to
  stop the session, and a site mounting Studio elsewhere had a return guard that matched nothing
  while appearing to work.
- C7.27: three settings whose shape only happened to match one site now fail loudly. An empty
  `SITE_URL` raises at first use instead of silently making outbound mail links relative;
  `STUDIO_EXTRA_CSS` set to a single string is accepted as one path instead of iterating into
  fifteen character-long stylesheet links; and `community_base.curriculum` tests app installation
  with `apps.is_installed()` instead of a string membership test that did not recognise the
  AppConfig spelling Django accepts, which silently unregistered its Studio section and API views.

## 0.5.3

- C7.29: ship the upstream source map referenced by the pinned Lucide Studio bundle so consumer
  deployments can run WhiteNoise `collectstatic` successfully.

## 0.5.2

- C7.28: add the additive absolute `public_url` field to shared event and published curriculum
  course API representations, sourced from the configured canonical site origin.

## 0.5.1 (never tagged)

No `v0.5.1` tag exists. The version bump landed but the release was superseded by 0.5.2 before it was cut, so everything below shipped to sites in v0.5.2. The
section is kept rather than folded away because a reader looking for where C7.19 and C7.20
landed should find them here.

Cut so the two sites can consume fixes that were stranded on `main`. Both sites' source check
accepts only a `vX.Y.Z` tag (D0.2), so nothing here was reachable by a site before this tag.

Note for anyone reading only this file: v0.5.0 shipped a regression, fixed here. C7.13's
mounted-route filter could not serve a Studio URLconf that declares `app_name`, so a site with a
namespaced Studio lost every registered sidebar destination silently. No site had adopted a
namespaced Studio yet, so nothing broke in production.

- C7.19: the Studio serves a URLconf that declares `app_name`, mounted wherever the site puts it.
  A Studio URL module with `app_name` mounts under a namespace, so its routes reverse and resolve as
  `studio:settings`, and v0.5.0 broke that case: `urlconf_route_names` recorded the bare name while
  `reverse()` and the registration needed the namespaced one, so `mounted_sections()` dropped every
  destination registered with `url_name="studio:settings"`, and registering the bare name instead
  rendered an empty href. C7.13 introduced it by adding `mounted_sections()` and the `_is_live`
  filter over that name set; before it nothing filtered on the set and a namespaced `url_name`
  worked. `urlconf_route_names` now records the name the way `reverse()` takes it, joining nested
  namespaces in mount order, and `route_name_for` returns the resolver match's `view_name`, which
  carries the namespace, instead of its bare `url_name`. A route with no name still has no route
  name.

  The C7.22 audit found two more places the same assumption was baked in, and they are fixed here
  rather than left as a follow-up. The shell hardcoded `{% url 'studio_dashboard' %}` and
  `{% url 'studio_global_search' %}`, which is `NoReverseMatch` on a namespaced mount, so every
  Studio page returned 500 rather than losing a link; package templates now link through
  `{% studio_url %}` and package views redirect through `studio_reverse`, both of which read where
  the site mounted the package's Studio URL module. `route_checks` hardcoded the `studio/` prefix,
  so a site mounting the Studio at `manage/` saw every claimed route reported as `claimed but not
  mounted`; the prefix is now found from that same mount, and `studio_routes --check` takes
  `--mount` for a site whose Studio routes live elsewhere.

  A site that mounts Studio at `studio/` without a namespace is unaffected: with no namespace to
  record `view_name` equals `url_name`, the found mount is the old default, and the tests pin the
  namespace-free case against the same routes. A namespaced site registers `url_name` with the
  namespace, which is what `reverse()` needs; `route_names`, `section_only_routes` and
  `routes_without_home` may be written either way, since a bare entry is read in the namespace of
  the destination's own `url_name`, or of the package's Studio mount, so no existing registration
  has to be rewritten. A site that overrides a package Studio template and links to a package route
  with `{% url %}` keeps working on an unnamespaced mount and should move to `{% studio_url %}`
  before namespacing one.

- Studio shell: the icon library is vendored instead of loaded from `unpkg.com/lucide@latest`.
  The shell now serves `community_base/vendor/lucide.min.js`, the unmodified UMD build of lucide
  1.47.0 taken from the npm tarball, from the site's own static files. The old tag was unpinned,
  so whatever unpkg served that day executed on a staff surface, and it was blocked outright by a
  site setting `script-src 'self'`, which left Studio with no icons and no remedy short of forking
  the shell. The script now sits in a `studio_icon_script` block, so a site that already loads
  lucide can empty it rather than download the library twice; emptying it without loading lucide
  elsewhere leaves `data-lucide` elements blank, which is the site's call to make.
  `community_base/studio/static/community_base/vendor/README.txt` records the version, source URL,
  license and sha256, and how to re-derive them. Run `collectstatic` after upgrading.

- Studio shell: `body_start`, an empty block immediately inside `<body>`, and `id="main-content"`
  with `tabindex="-1"` on `<main>`. A site can now put its own skip link on every Studio page
  without replacing the shell. `main-content` is the conventional id and the one DataTalksClub's
  skip link and accessibility tests already target, so it is a contract and will not change. The
  package ships no skip-link markup or styling; a site that overrides nothing renders exactly what
  it rendered before, the landmark id and `tabindex` aside.

- D37: `NullMediaStore`, the default media backend, returns a site-absolute URL instead of the
  repository path. The sanitiser admits an `img src` only when it is site-absolute or an absolute
  `http(s)` URL, so every site running the default backend stored synced images with a source the
  renderer then dropped, and nothing said so until someone looked at a page. The URL is now the
  repository path under `CONTENT_SYNC_NULL_MEDIA_URL_PREFIX`, defaulting to `/media/content-sync/`;
  serving that prefix is the site's job, and a site that serves it nowhere now gets a visible 404
  rather than an invisible omission. A path that escapes the checkout raises `MediaStoreError`
  rather than producing a URL. Behaviour change to a default: a site already relying on the bare
  repository path sets the prefix to `""` to keep a leading slash only.

- `scripts/plan.py check`: a `done` issue whose dependency is not itself `done` or `skipped` is
  now reported, every occurrence rather than the first. Previously `check` only verified that
  dependency ids resolve and that the graph has no cycles, and never compared statuses across an
  edge, so `D2.2b` could read `done` while its dependency `D2.2a` read `in-progress` and `check`
  called the graph clean. The repository has exactly this violation today; it is reported by
  `check` rather than silently fixed by this change.

- `scripts/plan.py check`: a `blocked` row whose `Link` column names an issue that is now `done`
  or `skipped` is reported as a warning. The `Link` column is free text, so this is a scan for
  issue ids inside it rather than a structured field; a Link may legitimately still mention a
  done issue for context, so this never fails `check` on its own. Motivated by `A2.1` having sat
  `blocked` citing `C7.13` and `C7.14` after `C7.14` had merged, so half its stated reason was
  stale. `A2.1`'s row has since moved on and the repository has no such row today, so this warning
  does not fire on the repository as it stands.

- `docs/01-decisions.md` gains an optional `Lands in:` field: a decision that requires
  implementation names the issue that lands it (`Lands in: `C7.12`.`), or states `Lands in:
  none.` when it lands nothing, since not every decision implies an issue (D21 is `site-owned`).
  `scripts/plan.py check` verifies every issue a `Lands in:` field names exists in the phase
  files, and leaves alone the decisions that do not carry the field. Motivated by D34, D38 and
  D39 being written into that file and carried nowhere else, so `FORMAT.md` still contradicted
  them the next day; a decision recorded in one place and implemented in none looks settled in
  review and is not. No existing decision carries the field yet, so this check does not fire on
  the repository as it stands; retrofitting D34, D38 and D39 (landed by C7.12 and C7.18
  respectively) with it is left as a small follow-up.

- C7.18: the kind registry and the reference resolver now implement what decisions D38 and D39
  ruled and `FORMAT.md` already stated. A cohort's `archive` is a mapping with one optional
  `notice_path` defaulting to `README.md`, not a boolean: seventeen real archived cohorts carry the
  mapping and two point at a leaderboard rather than a README, which a boolean cannot express.
  Presence is what archives a cohort, read from the file rather than from the defaulted values,
  because a mapping key defaults to `{}`. Section 3.7's fourth destination form works: a relative
  destination the checkout holds and no collection claims is a repository file, resolving to the
  source's hosting URL, neither uploaded nor recorded as a reference, while a destination the
  checkout does not hold stays an unresolved reference. `resolve_repository` takes `hosting_url` and
  the knowledge-base parser passes the source's GitHub repository at the synced commit, so no
  setting is added; `check_content` has no source and leaves such a destination as written. Real
  lesson bodies link to `code/`, to `.py` and `.ipynb` files and to sibling cohort directories, and
  every one of them failed the sync before this (refs #253).
- C7.12: the package gains the one-off conversion of the sixteen content repositories.
  `community_base/content_sync/convert/` holds two scripts, one for course repositories and one for
  document collections. Both are idempotent, both refuse rather than guess, and both write a
  per-file inventory taken before and after that refuses to call a run a success while one path is
  unaccounted for; every key a rewrite stops writing is printed with the value it held, and a key
  the format cannot express is moved under `extra` rather than dropped. The course script writes the
  cohort `title` that decision D34 makes required, since no real cohort manifest carries one. A
  directory whose every file `ignore` hides is now invisible rather than an empty node, which is
  what section 3.1 already said and what a course repository's archived cohort and tool directories
  need; a declared collection path stays the exception, so an empty collection is empty rather than
  missing. Six of the eight real course repositories convert with no refusal and pass
  `check_content` with zero errors and zero warnings;
  `docs/plan/evidence/conversion-runs-2026-09-18.md` records every run. The directory is deleted
  once the last conversion merges, which is `D7.4` step 9 (refs #253).
- C7.17: a Studio landing page above `STUDIO_NAV_COLLAPSE_THRESHOLD` no longer opens on a sidebar
  of closed headers. The active section is the headerless built-in `home` section there, which has
  no header of its own to expand server-side, so every titled section rendered collapsed; the
  A2.1 cutover (AI-Shipping-Labs/website#1615) found it live, with 52 destinations against the
  default threshold of 24. `registry._apply_collapse_state` now falls through to the first titled
  section, in registry order, whenever the active section is headerless; a section that genuinely
  owns the active route is unaffected, and behaviour below the threshold is unchanged. No new
  setting is added: the alternative considered, a `STUDIO_NAV_DEFAULT_SECTION` naming which section
  to open, would need every adopting site to carry it for a case only the landing page hits.
- Every shared Studio content template now fills its body inside both `{% block content %}` and,
  nested inside it, `{% block studio_content %}`, instead of picking one name. A site that
  replaces `community_base/studio/base.html` outright with its own shell, as both
  AI-Shipping-Labs/website and DataTalksClub/website already do, only ever exposed one of the two
  names, so every package page that had picked the other one rendered as an empty shell -- HTTP
  200, correct title, no body, nothing in the response to say why. `api_keys.html` was the
  reported instance (AI Shipping Labs, community-base#279); a repository-wide check found 59 more
  templates split about evenly between the two names, so both sites had latent broken pages the
  other direction. Filling both names in every package template fixes all 60 without requiring
  either site to change a template. `community_base.studio.checks.check_studio_content_block_contract`
  now runs on every `manage.py check` and fails with `community_base.studio.E001` when a site's
  Studio base replacement exposes neither contracted name, so a genuinely incompatible shell is
  caught at check time instead of shipping a silently empty page (community-base#279).

## 0.5.0 - 2026-09-17

Adoption-provisional. This release contains the nine provisional kept-label migrations listed in `docs/plan/evidence/release-readiness-2026-09-17.md`; `C3.7` and `C4.3` may still rewrite them, and donor adoption happens from `C5.3`, not from this tag.

- C7.11: a cohort's homework bindings become homework and question rows with encrypted answers. `community_base/coursework/manifests.py` reads the `homework.yaml` manifests that `CohortGraph.homework_bindings` names and `community_base/coursework/importing.py` writes them, both inside the one course sync and from the read the course parser already did, so no repository is walked twice and no key is validated twice. The kind registry now states the manifest instead of deferring to the DataTalks.Club shape in prose: `due_at` is required and carries a UTC offset, a question's `type` and `answer_type` are enumerated, `options` are `{id, label}` pairs, and a `KeySpec` of type `mapping` may name its own keys, which is how the cohort form's five keys are checked (`extra` names none and stays opaque). What is left to the reader is the binding half no single file states -- the manifest a binding points at, resolved against the cohort directory and never outside it, whether the cohort places the module it names, whether its `unit` is a `kind: homework` unit of this course, and whether each sealed answer was encrypted for this course, this homework and this question -- each a located error naming the file, the pointer and rule 3.8. Answers are always the envelope: `answer_crypto.validate_source_envelope` runs the check `decrypt_answer` runs before it touches a key, the importer holds none, and the plaintext `Question.correct_answer` column is cleared on every imported row; a plaintext `correct:` key is refused by the registry as an unknown key. Re-import is idempotent and does not restore `initial_state`, which is the state a homework is created in and not one a second sync reimposes. `Homework` gains `module` and `unit` (migration `cb_coursework.0003`, two nullable foreign keys), and the submission form moves into `coursework/_homework_form.html` so a bound unit's page shows the cohort's form and posts it to the one homework view (refs #253).
- C7.10: one course parser replaces two. `community_base/curriculum/parsers.py` reads the course layout of `FORMAT.md` section 3.8 over the document toolkit and maps it onto `curriculum.source`; `parsers_aisl.py`, `parsers_dtc.py` and the layout sniffing that chose between them are deleted, and the curriculum app now registers exactly one `content_sync` parser, `curriculum_course`. Courses come from the `content.yaml` collections rather than from where a `course.yaml` happens to sit, so a repository of three courses imports three and a root-level `course.yaml` is an ordinary course instead of a file to skip. No manifest carries a `schema_version` any more (section 3.1 puts the one version in `content.yaml`), and a retired key -- `prev_url`, `next_url`, `is_homework`, `is_preview`, `access` -- is reported by the toolkit diagnostic that names the file, the pointer and the rule, not by a second rule in the parser. A cohort's `modules` list becomes `CohortGraph.module_refs`, `archive: true` becomes the empty placement, and its `homework` entries become the new `CohortGraph.homework_bindings` that `C7.11` reads the manifests of. Three parser rulings fill silences in section 3.8: a course with no `cohorts/` directory gets one implicit self-paced cohort, a unit carries `required_level` only when it or a module ancestor declares one, and an instructor reference resolves against a `person` collection of the same repository when there is one. No migration ships here (refs #253).
- C7.16: the Studio shell gains its own quick-jump palette and mobile sidebar scroll affordance, closing the last package blocker `C7.15` scoped for the AISL shell cutover. The `studio_quick_jump` block renders a hidden overlay (`data-studio-quick-jump`, `data-testid="studio-quick-jump"`) over the same `data-studio-search` fetch and render code the sidebar box already used; a second endpoint was never written. The package already claimed Ctrl/Cmd-K to focus the sidebar box, so that binding is now centralised: the chord opens the overlay when it is present and falls back to focusing the sidebar box unchanged when a site empties the block. The overlay traps Tab focus, supports ArrowUp/ArrowDown/Enter over the rendered results and restores focus to the element that had it before Escape, backdrop click or Enter closes it. A restricted destination stays absent from the palette for the same reason it stays absent from the sidebar box: both read the one `studio_global_search` response. The mobile sidebar gains `#studio-sidebar-scroll-affordance`, a gradient hint at the foot of the nav, shown only while the sidebar can scroll further and hidden again at the bottom; it sits inside `<nav>` so the existing `studio_sidebar_footer` hook stays empty by default. `static/community_base/studio.css` is rebuilt from `assets/tailwind.css` for the utilities both surfaces need (`bg-gradient-to-t`, `z-[70]`, `rounded-xl`, `shadow-2xl`, `max-h-[min(60vh,32rem)]`, among others); every class the previous build carried is still present.
- C5.2f: peer review gains a second assessment mode for self-paced cohorts. `Project.uses_pooled_review` derives the mode from `Cohort.mode`, so there is no second field to keep in step. `ProjectSubmission.review_state` (`AWAITING_ASSIGNMENT`, `IN_REVIEW`, `SCORED`) carries the per-submission lifecycle in both modes, and the leaderboard and project statistics now read it instead of inferring completion from `Project.state`, which cannot describe a pool. The new `PeerReviewBatch` is the scoring unit for pooled mode: `pooling.try_form_batch` assigns once `number_of_peers_to_evaluate + 1` submissions are waiting, and `pooling.try_score_batch` scores a batch once every review in it is resolved, idempotently and under a row lock. `assign_peer_reviews_for_project` and `score_project` refuse to run against a pooled project, whose `Project.state` never leaves `COLLECTING_SUBMISSIONS` or `CLOSED`. A data migration backfills `review_state` for existing rows from their project's current state.
- C5.2g: a pooled review window expires instead of stalling. `coursework.expire_pooled_reviews`, scheduled every fifteen minutes, moves an unsubmitted pooled review from `TO_REVIEW` to `EXPIRED` once its batch is past `due_at`, then scores the batch as soon as no `TO_REVIEW` review is left; the reviewee falls back to the existing median of available reviews and the reviewer's own `reviewed_enough_peers` already carries the cost of a missed review. `submit_peer_review` rejects a pooled submission only once its batch is scored (`ReviewWindowClosedError`), not at `due_at`. Four event-driven mail purposes ship in `coursework/notifications.py` (`review_assigned`, `pool_ready`, `review_received`, `review_window_expired`), reusing `mail.send`'s own idempotency key rather than a parallel send mechanism, and `reminders.send_peer_review_deadline_reminders` also scans pooled reviews approaching their batch's `due_at`. Installing the app now registers the handler and its schedule at startup.
- C5.2h: certificates become learner-requested. `certificates.certificate_eligibility(enrollment)` is mode-agnostic and reuses existing fields rather than adding gating logic, and `certificates.request_certificate(enrollment)` checks eligibility, calls the configured generator and issues, re-attaching a fresh artifact when a certificate already exists instead of refusing. The artifact comes from a site callable named by `COURSEWORK_CERTIFICATE_GENERATOR`, following the `EVENT_BANNER_GENERATOR` pattern exactly, and raises `ImproperlyConfigured` when unset; the package never sees an endpoint or a token and the artifact format is the site's choice. A session-authenticated member API route `POST courses/<slug>/cohorts/<slug>/certificate-request` and an eligibility column on the Studio certificates list come with it.
- C5.1g: curriculum unit bodies support structured code annotations. An author marks a fenced code block by placing a standalone HTML comment carrying `structured: true` and `code_annotations` immediately after the closing fence; `community_base.curriculum.code_annotations` owns the authoring contract, and `rendering.render_annotated_markdown` expands each annotated block through the overridable `curriculum/annotated_code_block.html` template. The default markup carries structural hooks and no stylesheet, so each site supplies the styling (D18). The contract is the one specified on AI-Shipping-Labs/website#1589, so a body authored for one site parses identically on the other, with two deliberate differences: no pygments and no new dependency, and token substitution instead of positional index matching, which misaligns when a body contains an indented code block. Both sync parsers and `Unit.save` fail closed on a malformed payload, naming the source file, so an invalid body never overwrites a published unit.
- Events: `EventSeries.visibility` (`public` or `hidden`) removes every occurrence of a hidden series from the package's discovery surfaces, that is public listings, sitemaps and feeds, for every viewer. The series and its events stay reachable by direct URL and keep working for recaps and registration. This is separate from `is_active`, which only affects the series' own public page (community-base#249).
- C7.5: `RevisionedModel`, `RevisionConflict`, `AppendOnlyManager` and `AppendOnlyQuerySet` join the kernel in `community_base/kernel/models.py` as shared optimistic-concurrency and append-only bases (decision D19). Abstract and manager-only, so there is no new app, no table and no migration.
- C7.6: the accounts app gains `AccountSession`, a queryable record over Django's own `django_session` table with an added `account_id` column, plus an opt-in `SessionStore` selected through `SESSION_ENGINE` (decision D20). Installing the app never sets `SESSION_ENGINE`, so a site that does not opt in keeps Django's default session behaviour untouched. `erase_member_sessions` and `purge_expired_sessions` ship as services rather than a management command, so no site scheduler is assumed. The migration is provisional: AI-Shipping-Labs already carries this column in production and owns the donor equivalence check under `C3.7`.
- C7.8: `community_base.content_sync.rendering` is the one renderer and the one sanitiser for synced content (`FORMAT.md` section 4). The dialect is python-markdown with `fenced_code`, `tables` and `sane_lists`, without `attr_list` or `md_in_html`, plus two package fences: `mermaid` renders to `<pre class="mermaid">` with its source escaped, and `embed`, a YAML `{type, id}` mapping with `type` in `youtube` or `loom`, renders to a `div.cb-embed` carrying `data-embed-type` and `data-embed-id` around a plain link, so no iframe is ever stored. `render_document` returns the HTML, the `{level, id, title}` heading list and the search text; `inject_heading_ids` uses DataTalks.Club's algorithm, counting repeats from zero, so three `Setup` headings give `setup`, `setup-1` and `setup-2` and DTC's pinned fragment contracts keep resolving. `COMMUNITY_BASE["MARKDOWN_EXTENSIONS"]` appends site extensions to the package list; a site extends and never replaces, and an extension's output still passes the package sanitiser. `knowledge_base/rendering.py` and `curriculum/rendering.py` become imports of the shared module, so existing import paths keep working, and `content_sync/check.py` drops the private copy of the heading-slug algorithm C7.7 left for this issue. `Unit` gains `body_html_source`, the field C7.4 gave the knowledge base page, so a parser can supply rendered HTML that `save()` sanitises and stores unchanged. Two changes to rendered output, both pinned by tests: every heading now carries an id, and unit bodies are held to the shared allowlist, which keeps `<figure>`, `<details>` and `<del>` that the narrower curriculum allowlist dropped, and drops an `img src` that is neither site-absolute nor an absolute `http(s)` URL.
- C7.7: the content format, version 1, is stated normatively in `community_base/content_sync/FORMAT.md` and enforced by `community_base.content_sync.kinds`, a registry of content kinds with the package kinds `course`, `article`, `person`, `wiki`, `docs` and `data`. A site registers its own kinds from `AppConfig.ready()` with `register_kind(name, spec)`; a kind adds keys and never removes, renames or retypes a core key. A kind declares the kinds it depends on, explicitly or through its reference keys, and `kind_order()` turns those declarations into the sync order sources need. `check_content` validates a repository against the format with no database and no site, as `uv run python -m community_base.content_sync.check <path>` or `uv run python manage.py check_content <path>` over one implementation; every diagnostic names the file, a YAML pointer and the rule. Also records, in `SourceProvenanceMixin` and in `knowledge_base.sync`, that `source_content_id` means the item's own `content_id` and that the knowledge base stores the `ContentSource` primary key there instead (repaired with its migration in C7.9c). No migration, no parser and no renderer ship here (closes #253).
- C7.9a: `community_base.content_sync.documents` turns a checkout plus its `content.yaml` into validated `ParsedDocument` values, so no parser walks files, parses YAML or validates keys again. `read_repository(source)` reads a directory or an `ImmutableCheckout`, applies the `ignore` globs, walks each collection through its kind's layout, reads the two file shapes, checks the core and kind keys, derives `slug`, `sort_order`, `required_level` and the ancestor-chain `path`, enforces `content_id` uniqueness across the whole repository and sibling slug uniqueness, and emits a sha256 checksum over the whole derived record rather than over the file bytes, so a file moved without being edited is a changed record. The `data` kind is keyed by its path below the collection root without the extension, which keeps `graph/graph.json` and `search/search-corpus.json` distinct in one collection. Errors are bounded and named: nothing raises, and one pass reports every violation a collection has. `check_content` is now a consumer of this module and adds only sections 3.6, 3.7 and 4.1 on top of it, so the validator and a parser cannot drift apart. The registry gained `default_value`, `applied_defaults` and `resolve_level`, which put every key default in one place. No rendering, no asset upload, no reference resolution and no migration ship here (refs #253).
- C7.9c: the package parses the `wiki`, `docs` and `person` kinds itself (decision D24), and the knowledge base stops overloading one field with two meanings. `community_base.knowledge_base.content_sync_parsers` registers `knowledge_base_person`, `knowledge_base_docs` and `knowledge_base_wiki` from `AppConfig.ready()`; each is thin over the toolkit, reading `read_repository` and `resolve_repository` and mapping what comes back onto the models, and the three share one read and one resolution per checkout so a repository renders once and uploads its assets once. A page stores the shared renderer's HTML and carries the item's resolved values, the heading list, the resolved references and the referenced assets in `record`; a `docs` collection becomes the tree its directories describe, where a leaf slug may repeat under different parents and the collection root's `index.md` is a root page at the collection root itself. `Person` is the new record the `person` kind fills and the target `authors`, `instructors` and `guests` resolve to, through `knowledge_base.routes.route_resolver`, which answers a cross-source reference from the rows already synced; decision D31 keeps the kind an optional instructor source, so no public route and no template ship with it. `KnowledgeBasePage.source` and `Person.source` are the ownership scope `sync.delete_missing` and `sync.delete_missing_people` use, and `source_content_id` now holds the item's own `content_id` and nothing else, as `FORMAT.md` section 3.4 requires; migration `cb_knowledge_base.0006` moves every stored `ContentSource` primary key into the foreign key, drops a value naming a source that no longer exists, and reverses by putting the moved values back. `upsert_page` gains `status` and `content_id` and `upsert_person` joins it; a site parser that passes neither keeps the behaviour it had, so rows written before this release survive unchanged (refs #253).
- C7.9b: `community_base.content_sync.resolution` is the resolving half of the document toolkit (`FORMAT.md` sections 3.6 and 3.7). `resolve_repository(read_result)` resolves every relative asset and every cross-reference against the repository, uploads the assets a document actually references through `content_sync.media` keyed by the repository path, rewrites both in the rendered HTML and in the stored asset keys, and returns the reference list a record stores as `{kind, target, label, href}`. An unreferenced file is not an asset and is not uploaded; an asset may live outside every collection; a file matched by `ignore` is invisible as an asset too, so referencing it is an unresolved reference. Every asset passes the allowed types, the 16 MiB maximum and the donor's signature and unsafe-SVG checks, now `media.asset_payload_defect`, before upload. The three destination forms of section 3.7 resolve -- a relative file link inside one collection, a typed `kind:slug` or `kind:path`, and an external URL left alone -- for body links and for front-matter references alike, including the fixed-kind keys `authors`, `instructors` and `guests` written without a prefix; `strict_references: false` degrades an unresolved reference to a warning and drops the link while keeping its label. `order_sources` turns the declared `depends_on` graph into the sync order, so no source list is hand-written, and `theme_pairs` emits a `name.dark.ext` sibling as two `<img>` tags carrying `data-theme-figure` and the `cb-theme-figure` classes a site styles. Rewriting happens between the heading ids and the sanitiser, through the new `rendering.render_html` seam, because a relative `img src` does not survive the allowlist; there is still one markdown pass and one allowlist. `check_content` is now a consumer of this module and owns only the markdown dialect of section 4.1, so seven fixtures the validator alone used to reject are rejected by the toolkit too. No migration ships here (refs #253).
- C7.4: the knowledge base page can be identified, routed, rendered and described by the site. Its slug is now unique per `(section, parent)` instead of per section, so a leaf segment may repeat under different parents, and a slug may be a `/`-joined path. `public_path` stores a site-owned URL that `get_absolute_url` returns when set. `body_html_source` lets a site supply already-rendered HTML that `save` sanitizes and preserves instead of re-rendering the markdown body. `record` is one JSON object of site-owned metadata the package never interprets. `sync.upsert_page` carries all of them plus `parent_path`, and `sync.delete_missing` accepts `seen_source_paths`. Backward compatible: a page with no public path, no supplied HTML and no record keeps the behaviour v0.4.7 shipped (unblocks D7.1).
- C7.4: `rendering.sanitize_rendered_html` now passes nh3 the attribute allowlist its `_allowed_attribute` filter was written against. nh3 consults the filter only for attributes its own allowlist already admits, so `class`, `id`, `lang` and `title` were being dropped before the filter was asked -- including the heading ids a site's table of contents links to. Everything the filter rejects is still stripped, and the app's markdown extensions emit none of these attributes, so bodies rendered by the app are unchanged.
- C7.14: the Studio sidebar collapses. Sections collapse with per-viewer persistence, and the section owning the active route is expanded server-side, so a stored collapse cannot hide the current page even with JavaScript disabled. Behaviour is unchanged below `COMMUNITY_BASE["STUDIO_NAV_COLLAPSE_THRESHOLD"]`, default 24, and the package's own registry is 21 destinations across 9 sections. A `Destination` gains optional `icon`, `external_url` and `new_tab`, so a destination may carry an icon and link outside the URLconf. The shell gains an empty `studio_sidebar_footer` block and an opt-in theme-toggle hook, while the version string, back-to-website URL and toggle chrome stay site-owned. Studio search results render grouped under their provider headings, and stay visible when `studio-nav.js` is absent.
- Studio's global search now matches destinations registered inside a `DestinationGroup`, not only flat section destinations. A grouped match carries its section and group in `summary` (joined with ` · `) so the client places it correctly, and the same superuser and feature-flag visibility rules that hide a flat destination hide a grouped one (AI-Shipping-Labs/website#1615).

## 0.4.7 - 2026-09-17

- Import the accounts email-resolution service lazily in the events registration, guest-invitation and anonymous-registration paths, so a site can install the package events app without adopting shared accounts (D4.1).

## 0.4.6 - 2026-09-16

- Move `SourceProvenanceMixin` and `provenance_constraint` to the app-neutral `community_base.content_sync.provenance` (`curriculum.models` re-exports them): the knowledge base no longer imports curriculum models, so a site can install it without the package curriculum or events apps (A7.1).

## 0.4.5 - 2026-09-16

- Import the events `Host` lazily in the curriculum importer so the sync parsers register on sites that install curriculum without the package events app (A7.1).

## 0.4.4 - 2026-09-16

- Curriculum's events-dependent API and Studio surfaces register only when the package events app is installed, so a site can install `community_base.curriculum` for the knowledge base provenance models without owning the package events tables (A7.1).

## 0.4.3 - 2026-09-16

- Restore `config.service.unset`, which a merge resolution dropped after v0.3.9: sites calling it failed startup against v0.4.0 to v0.4.2.

## 0.4.2 - 2026-09-16

- Restore the `requires_restart` declaration metadata that `declare()` accepted at v0.3.9 and a merge resolution dropped: sites declaring restart-affecting keys failed startup against v0.4.0 and v0.4.1.

## 0.4.1 - 2026-09-16

- C7.2: ship the knowledge base fixture repository as regular files instead of a mode-160000 gitlink, so git-dependency installs (uv, pip) resolve the package and fresh clones run the fixture tests.

## 0.4.0 - 2026-09-16

- C4.1e: remove `EventAlias`, `add_alias`, the `event_alias` view and the trailing `<path:alias>/` route (decision D17). An event is addressed only by its canonical URL and a path below `events/` that matches no event returns 404. Breaking for any site that mounted the alias route, created `EventAlias` rows, or resolved superseded paths through them.
- C7.2: add the `knowledge_base` app (`cb_knowledge_base`): wiki and documentation pages with `content_sync` provenance, the donor docs hierarchy resolution, the lifted donor sanitizer allowlist, a search-corpus service, Studio inspection screens and overridable default public routes for `/wiki/` and `/docs/` (community-base#260).

## 0.3.9 - 2026-09-13

- C6.2a: surface the verified email on the double opt-in `RelayVerificationConfirmation` so the adopting site can mirror the confirmation onto its own user (cherry-pick of main 68b3593).

## 0.3.8 - 2026-09-13

- C6.2a: surface the verified email on the double opt-in `RelayVerificationConfirmation` so the adopting site can mirror the confirmation onto its own user.

## 0.3.7 - 2026-09-12

- C6.2: add the Relay contacts, subscriptions and tags clients (`RelayContactsClient`) with FakeRelay contract coverage; contact-level callbacks record transition `sequence` and `occurred_at` and emit `relay_callback_processed` for site `unsubscribed` and `bounce_state` updates.

## 0.3.6 - 2026-09-12

- Studio: add nested destination groups and the `COMMUNITY_BASE["STUDIO_EXTRA_CSS"]` shell stylesheet hook (community-base#220).

## 0.3.5 - 2026-09-12

- A0.2: clear blank optional integer overrides with audited `service.unset`, and expose restart metadata and save feedback.
- A1.2: preserve SES reply-to, configuration sets, plain text, backend key declarations and worker context enrichment from later releases.
- Maintenance release based on `v0.3.0`; excludes later provisional kept-label capabilities.

## 0.3.4 - 2026-09-12

- D2.1: add the `STUDIO_AUTHORIZER` hook so a site can replace the default `is_staff` check on shared Studio views.

## 0.3.3 - 2026-09-11

- A1.2: ses_local's registry declarations, including `SES_FROM_EMAIL`, become `declare_if_absent` with package docs metadata so every contributed key stays documented when the site declares nothing.

## 0.3.2 - 2026-09-11

- A1.2: add `declare_if_absent` so sites that already declare backend operational keys keep their operator metadata; ses_local's AWS keys use it.

## 0.3.1 - 2026-09-11

- A1.2: ses_local gains `reply_to` and `configuration_set` transport options and sends a derived plain-text part next to the HTML part.

## 0.3.0 - 2026-09-05

- C2.1a: Add the shared Studio shell, registry, route checks, assets, search and security controls.
- C2.1b: Integrate configuration, API key, durable jobs and mail operations into Studio.
- C2.2: Add generic Studio user list, detail, export, tags and notes with extension registries.
- C2.3: Add immutable content sync, GitHub webhooks, durable dispatch, S3 media, Studio and API.

## 0.2.0 - 2026-09-05

- C1.1a: Add durable jobs, local backends, signed ingress, schedules, commands and Studio.
- C1.1b: Add Relay task, lease, schedule and health clients with FakeRelay contract coverage.
- C1.2a: Add durable mail, memory delivery, callbacks, recipient links, Studio and scoped API.
- C1.2b: Add Relay mail send, signed callbacks, reconciliation and template catalog clients.
- C1.3: Add the transitional SES-local backend with AISL rendering parity and lifecycle hooks.
- C1.4: Export deterministic jobs, mail, Relay and signed-request testing helpers.

## 0.1.0 - 2026-09-05

- C0.1: Create the package repository skeleton.
- C0.2: Add the model-free kernel settings, hooks, access and service primitives.
- C0.3: Add typed runtime configuration with encrypted storage, audit, Studio and scoped API.
- C0.4: Add scoped API keys, Bearer authentication, route registry, safety and OpenAPI.
