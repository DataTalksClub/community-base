# Email sequences and cohort module announcements

## Trigger model

The course platform supplies enrollment and progress events and owns course
identity and content. For individual email, `community-base` owns the durable
sequence enrollment and step ledger. Relay handles mail delivery. A sequence
enrollment is unique by member and sequence key. A repeat preserves the
original start and message definitions.

| Trigger | Authority | Result |
| --- | --- | --- |
| New course enrollment | The site's course enrollment transaction | Create the learner's sequence once, anchored to their own enrollment time |
| Enrollment day | Scheduled time on an individual sequence step | Queue the due email through `cb_mail.deliver` |
| Progress in a stage | Course platform | Move that learner's next stall check |
| Stage completion | Course platform | Queue that stage's milestone in the event transaction and advance the learner |
| Recorded nudge reply | Monitored mailbox operator or Orin mail flow | Record engagement and pause the nudge chain until another stall |
| Unit start in a cohort | The course platform's unit start timestamp | Release the bound module-start announcement |
| Deadline reminder | The course platform's homework or action deadline | Release the bound reminder with channel-specific targeting |

## AI Hero

AI Shipping Labs starts the sequence on a newly created enrollment in the
`aihero` course. A learner with an existing ASL account can enroll through
the same path. An ordinary ASL signup does not trigger it. During the
single-recipient pilot, the live allowlist is configured on the platform and
the authorized staff pilot endpoint can start an email run on the existing
test learner's active course enrollment without reopening or changing it.
There is no enrollment backfill.

Day 1 is due at the sequence start. Days 2–8 are due at successive 24-hour
offsets. The ASL minute job calls `sequences.dispatch_due(key)`. If
confirmation or downtime delays a step, the engine keeps the remaining
messages in order and spaces queued steps by at least 24 hours. Original
due times and the next dispatch time are available separately in the
schedule readback. Day 8 is the final standalone Buildcamp advertisement.

Use the approved AI Hero subjects and bodies in
`bots-management/context/research/ai-hero-mailchimp-updated-2026-12-18.md`
(19 December 2026, `f03ed81a`). ASL's implementation uses the approved
Markdown equivalents from campaign drafts 39, 40 and 41 where they fit,
with direct course lesson links. The existing Relay Markdown template
generates the inbox snippet from the rendered body.

## Self-paced stage progress

A stage is a stable platform identifier for a course unit of progress, such
as a module. A self-paced enrollment uses an ordered set of stage keys and
one milestone message per stage. The first stage starts at the buyer's own
start time. An accepted completion starts the next stage at the event time
and the final completion leaves no active stage. The platform decides what
constitutes meaningful progress or completion.

| State or event | Behavior |
| --- | --- |
| Current stage unfinished and no progress or reply for seven days | The daily evaluation queues nudge 1 |
| Seven days after nudge 1 with no progress or recorded reply | The next evaluation queues nudge 2 and hard-suppresses pace nudges |
| Progress or reply before escalation | Reset the inactivity window from the latest activity and start a fresh nudge chain at the next stall |
| Progress or reply during hard suppression | Record the signal and preserve suppression |
| Current stage completes | Clear suppression, invalidate queued nudges for that stage, and queue its milestone immediately |
| Final stage completes | Queue its milestone and end stall evaluation |

The week is measured from the buyer's own stage start or latest progress or
reply. A module each week is the recommended pace. The daily evaluator can
run at any time and does not convert personal pacing into a common weekday.

Use `sequence_activity.enroll_paced` to snapshot stages, milestones and the
two nudge definitions. The platform supplies `record_progress` and
`complete_stage` with the enrollment, stage key and aware event timestamp.
The platform schedules `cb_mail.evaluate_sequence_stalls` daily per paced
sequence key. Stage completion queues the milestone as part of the current
event transaction when eligible. A milestone recorded before the address was
confirmed remains pending and can be dispatched after confirmation.

Both nudge definitions supply a Reply-To address for the monitored
Buildcamp reply mailbox when the site is wired. The v1 mail flow
calls `record_reply` with the enrollment, stage and received timestamp.
The engine stores the signal and feeds it to the same evaluator as progress.
Mailbox access, inbound parsing, reply-to-thread correlation and the Orin
adapter live outside the engine.

Buildcamp's content inputs are Mira's `buildcamp-selfpaced-sequence-plan.md`
and `buildcamp-selfpaced-sequence-texts.md`. These inputs remain on Mira's
side. Buildcamp still needs its stage mapping, checkout and progress event
adapters, templates, daily job registration and Orin reply recording wired at
the site. The shared implementation does not enroll or send to Buildcamp
buyers on its own.

## Consent, suppression and idempotency

The site eligibility hook requires an active enrollment or equivalent policy
eligibility, a confirmed current address and applicable consent before any
delivery is queued. The worker rechecks the account, address and eligibility
before handing off to Relay. Waiting for confirmation is independent of
inactivity suppression. Site unsubscribe handling must call `sequences.stop`
immediately. A stopped run cannot send remaining steps, including queued
steps that the mail worker has yet to start. Relay also applies its scoped
category preferences and suppression rules. A provider request already in
flight cannot be recalled.

Enrollment, state transitions and mail intents use the same database
transaction. The shared step ledger tracks scheduled, pending and linked
`EmailDelivery` state. One day step is unique per enrollment and day. A
milestone is unique per enrollment and stage. Nudge keys include the stage,
the nudge number and the activity revision. Duplicate or stale course and
reply events cannot repeat a milestone or extend a stall from an old stage.
A queued nudge is obsolete when a newer progress or reply revision
supersedes it. The durable mail key is reused by worker retries and Relay.
Provider acceptance and recipient-server delivery are separate states.

## Studio unit-start announcements

The shared capability is one Studio interface, installed by both the
DataTalks.Club and AI Shipping Labs platforms. An operator pastes the finished
message, selects a cohort and a timed unit, previews the configured
destinations and arms the binding. A unit can be a module or any other
platform entity with an authoritative start timestamp. The platform linked to
the course owns the course, unit, start, message and destination records.
DTC is the source for DTC courses, including the Data Engineering Zoomcamp
2027 pilot. The same Studio capability resolves platform-owned ASL courses
through their site adapter. There is no separate calendar or required plan
document.

The platform stores one finished text body per binding. Studio presents one
body editor and accepts optional per-channel formatting variants when the
content team supplies them. The dispatcher sends the saved body to each
configured destination at the bound time, using a saved channel variant
where supplied. Relay receives the finished email copy as a body.
Slack posts to the configured course channel in its workspace. Telegram posts
to the configured group or announcement channel. An absent destination is
silently skipped. A configured destination that rejects a send reports its
own outcome without blocking successful independent channels.

| Announcement type | Timing source | Relay email | Telegram and Slack |
| --- | --- | --- | --- |
| Module-start announcement | The selected unit's start | Everyone subscribed to that exact cohort audience, subject to Relay consent and suppression | Post once to the whole configured group or channel |
| Deadline reminder | The deadline of the linked homework or other required action, with the reminder time derived from that deadline | Only subscribed members of that cohort who have yet to submit the exact homework or complete the exact action | Post once to the whole configured group or channel, regardless of submission or completion |

The deadline reminder reads the platform's latest submission or completion
state per learner and target action at dispatch. The email adapter takes the
cohort audience intersection and excludes learners with a recorded
submission or completion. It submits that filtered recipient snapshot
through Relay with normal consent enforcement. If the platform cannot resolve
the action or determine its submission state, the email channel records a
blocking error and never expands to the full cohort. Telegram and Slack
continue independently.

### Trigger and delivery

The platform creates one revision-fenced durable dispatch at the unit's
offset-aware `starts_at` or at the deadline-relative reminder time. Starts
are never inferred from homework deadlines or a global weekday. Editing a
pending start or deadline updates the same binding
and invalidates the old job. At execution the dispatcher verifies the unit,
cohort, approved copy revision and current routing. The shared
`community-base` component owns the Studio form and durable binding and
dispatch contracts. Site adapters resolve available units and cohort
audiences and call the existing delivery transports. The unit's scheduled
platform job is the start signal. A new external event bus is unnecessary.

Use one logical key per platform, cohort, target, type and binding, plus one
delivery key per configured destination. Replayed jobs, rescheduling and
temporary failures must not resend a confirmed destination. Preserve the
external receipt and track ambiguous outcomes for reconciliation. Display
the start, copy revision and per-channel state in the same Studio view
on both sites.

### Current capabilities and build gaps

| Element | Verified in current source | Build and owner | Rough effort |
| --- | --- | --- | --- |
| Studio binding on both sites | DTC Studio already has course destinations, cohort-wide fan-out compose, preview, approval and scheduling. Its template flow can attach a row to a module. ASL Studio already authors and publishes cohort announcements, with an email-on-first-publish job. | Shared Studio adds a timed-unit picker and a binding editor for finished text and optional channel variants, with preview, arm, edit, cancel and readback. DTC adapts its existing launch workflow. ASL adapts its cohort and course announcement UI. | 2–3 days |
| Unit-start trigger | DTC timing entities own `starts_at`, and the existing job is durably scheduled and revision-fenced. DTC's generic fan-out composer currently targets the cohort, while its template flow proposes dates for module-bound rows. ASL has cohort dates and curriculum drip offsets, but no announcement trigger for a timed unit. | DTC exposes supported timing owners to the shared binding. ASL exposes existing authoritative starts and adds a timestamp on cohort-specific unit placements where only offsets or dates exist. Both rearm the same binding on a start change. | 1–2 days |
| Relay cohort audience email | The shared package has durable Relay send and batch mail primitives. DTC submits a Relay course campaign using site enrollments. ASL's existing worker also derives recipients from cohort enrollments. | Each platform maps a cohort to its specific Relay audience and delivers to that audience's subscribed and eligible members. Neither existing application path proves that exact cohort-subscription targeting. | 1–2 days |
| Deadline-reminder email targeting | Both platforms store homework submissions by learner and homework. ASL already resolves submitters for announcements aimed at people who submitted. | Add the shared reminder type and action selector. The platform supplies an authoritative per-learner completion query; email subtracts completed learners from the subscribed cohort audience at send time. Telegram and Slack always use the whole destination. | 1–2 days |
| Slack | Shared Slack code handles membership, without a channel-post sender. DTC fan-out already calls Dapier `slack.post`. ASL has a Slack announcement sender for its workspace, separate from course announcement dispatch. | Reuse the two Slack adapters behind the shared binding. Route by the course's workspace connection and channel ID. Remove DTC's current requirement that a fan-out has Slack configured. | 0.5–1 day |
| Telegram | DTC course transport calls the Telegram Bot API and records its acknowledgement. Shared mail code and ASL course announcements have no Telegram sender. | Adapt the existing course transport for both sites. Store the destination reference on the course; keep bot credentials in the platform's credential configuration. | 0.5–1 day |
| Platform course configuration | DTC `AnnouncementAssignment` has one Slack channel ID and an optional Telegram destination key. Its email selection is implicit. ASL cohort announcement configuration does not own the combined routing. | Add shared course-level routing fields for Slack workspace and channel and Telegram destination, plus the platform's cohort-to-Relay-audience association. Store the finished body and supplied variants on the binding beside the platform unit or reminder action. | 1 day |
| Telegram-to-Slack duplication | The live Dapier `telegram-crosspost` workflow was verified enabled and includes a Data Engineering Zoomcamp chat-to-Slack branch. The workflow can be turned off as a whole, which would disable other courses too. Its route branches are matched by chat ID. | At pilot cutover, inspect the live routing and disable or exclude only the matching Telegram-to-Slack route before enabling direct Slack for that course. If manual Telegram posts must keep forwarding, exclude only unified posts using a durable Telegram message-ID or origin marker contract and test the race before enabling both paths. | 0.5 day for a course-specific cutover, 1–2 days for selective forwarding |

Estimates are overlapping engineering slices, excluding content preparation,
credentials, provider approvals and rollout. The content work resolves all
placeholders before the copy reaches Studio, so the build covers editing,
storing and dispatching finished text. A channel can be configured
for one course and absent on another. Missing optional routing must not
block authoring or publishing. Existing DTC course transport defaults to
simulation, so live bot and audience configuration is a rollout check.

Mira supplies the finished announcement and reminder copy and any channel
variants. Her detailed template with placeholders is a scaffold for preparing
that copy on the content side. Platform operators paste the finished text,
choose the cohort, timed unit or reminder action and channel destinations,
and verify the start or deadline, audience membership and sending permissions.

Data Engineering Zoomcamp 2027 remains the candidate pilot, followed by
other Zoomcamps and cohort Buildcamps. This assessment does not enable any
channel or authorize the pilot build.

Sources include DTC's [course launch announcement runbook](https://github.com/DataTalksClub/website/blob/0435de64e/_docs/runbooks/course-launch-announcements.md),
[announcement model](https://github.com/DataTalksClub/website/blob/0435de64e/courses/models/announcements.py),
[timing service](https://github.com/DataTalksClub/website/blob/0435de64e/courses/services/launch_timing.py),
[fan-out](https://github.com/DataTalksClub/website/blob/0435de64e/courses/services/launch_fanout.py),
ASL's [Studio composer](https://github.com/AI-Shipping-Labs/website/blob/64b253b2e/studio/views/course_announcements.py)
and [announcement worker](https://github.com/AI-Shipping-Labs/website/blob/64b253b2e/content/services/course_announcements.py).
The Telegram-to-Slack routing was read through the Dapier workflow API.
No automation configuration was changed.
