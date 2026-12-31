# From final gallery to the next booking

**Proposed CRM changes · 31 December 2026 · For review**

**First decision** — Sending a gallery should leave the project’s stage unchanged, even on a one-visit job. Offer **Review closeout** afterward. Only **Close project** should mark the work complete. This adds one decision on simple jobs and protects every remaining visit on larger ones.

This proposal builds on the [project workspace](https://github.com/Ayyitskevin/kleephotography/pull/205), [booking continuity](https://github.com/Ayyitskevin/kleephotography/pull/206) and [workflow tasks](https://github.com/Ayyitskevin/kleephotography/pull/207). It covers the photographer’s admin experience. It changes no application behavior, client records, mail settings or deployment.

## The job this should make easier

An agent hires Kevin for daylight and twilight photos of Ridge Road. The MLS photos are due before the twilight shoot. Kevin sends the finished daylight set from his phone. He needs to see the next visit and keep the prep, editing and follow-up tasks. Later, the same agent requests Oak Street.

| Moment | What Kevin sees | Primary action |
| --- | --- | --- |
| Daylight gallery sent | “Final email sent. Ridge Road stays open. Twilight shoot tomorrow at 6 PM.” | Review shoot |
| Both visits finished | “1 workflow task left. Check whether the agent needs revisions.” | Review task |
| Work resolved | “No visits or workflow tasks outstanding. 1 manual reminder will stay open.” | Review closeout |
| Close confirmed | “Ridge Road closed. Workflow paused.” Show the pause only if it happened. | New project for this client |
| Oak Street requested | Same client, blank project title, other active jobs visible | Create project |

A second visit at Ridge Road belongs on the existing project. A different listing gets a separate project. The photographer chooses which applies. Never decide from a shared email address, property name or shoot date.

## Why this comes first

On [main at 451fffb](https://github.com/Ayyitskevin/kleephotography/commit/451fffbc3025914d41220cd3bde68c14fbd282bb), [gallery email](../app/admin/galleries.py) advances a linked active project to `project_closed` after a successful `final` send. The [smoke suite](../tests/smoke/test_02_studio_docs.py) deliberately checks that behavior in `test_final_email_auto_advances_project`. The newer [workflow sync](../app/project_workflows.py) treats closed and archived projects as finished, withdraws open generated tasks and disables the workflow. [Private booking links](../app/booking_links.py) also require an active project.

### Reproduced on a disposable database

Use the studio fixture in [test_project_workflows.py](../tests/test_project_workflows.py), a published gallery linked both ways and a `session_planning` project. Set up two confirmed visits, one past and one future, with the listing workflow started before both. Sync to create six tasks. Complete prep and editing for the first visit, leave its follow-up open and add one manual task. Issue an unused private scheduling link. Submit the gallery form with a stubbed mailer. This experiment used synthetic data and made no production requests.

| Observed step | Project stage | Workflow | Open generated | Done | Manual open | Second visit |
| --- | --- | --- | ---: | ---: | ---: | --- |
| Proofing email, then sync | Session planning | On | 4 | 2 | 1 | Confirmed |
| Final email, before sync | Closed | On | 4 | 2 | 1 | Confirmed |
| Next sync | Closed | Off | 0 | 2 | 1 | Confirmed |

The unused scheduling link stopped working immediately after the final email. All four open task rows disappeared at sync. Their workflow steps were marked withdrawn. The booking survived. Separate runs reproduced the same effects by archiving from the board and closing from project settings, with zero mail calls. A standard delivery email left the project, tasks and link intact.

**Target after the email sequence** — the first row stays unchanged through two more syncs, including the four original task IDs and due dates. The unused link remains valid until claimed, revoked or expired.

## Build sequence

| PR | Priority | Deliverable | Dependency |
| --- | --- | --- | --- |
| 1 | Immediate | Stop gallery mail from changing stage. Add the regression above and a link back to the project. | Can ship independently |
| 2 | High | Review the consequences of close and archive on every admin path. Include a read-only check for existing conflicts. | 1 |
| 3 | Next | Show gallery readiness and reliable send history separately in the workspace. | 1, reuse the review from 2 |
| 4 | Next | Start the next listing for the same client without copying the old job. | Existing project and scheduling paths, independent of 3 |

Keep the first two changes free of migrations. Any new tables for send history or duplicate prevention require human review. No release depends on another open proposal.

### 1. Separate sending from completion

Keep the existing published-gallery checks, recipient validation, mail call, log entry and redirect. Remove the stage update from `email_gallery` for all six active stages. Delivery, proofing, final and resend must all leave `status`, `stage_changed_at`, booking links and workflows alone. A failed send shows the existing error and offers no success message.

For a safely linked project, offer **View project** after the send. Upgrade this to the most useful action in PR 2. For an unlinked gallery, stay on the gallery. Never display another client’s project details. Keep all existing manual stage controls in this first PR. Identify their remaining risk in the release notes.

Change the existing smoke assertion deliberately. Retain coverage for archived and closed projects, unlinked galleries and the other email kinds. Add a single-visit case, a two-visit case with repeated syncs, a failed send and an explicit resend. Assert one mail call per successful submit and zero from review or sync.

### 2. Make close and archive deliberate

Add a read-only review to the [project workspace](../app/admin/project_context.py). Use a shared decision function that accepts the current database connection, project, destination and clock. Return all reasons, counts and safe action links, with the first applicable row below driving the primary action. The normal workspace keeps its existing task priorities outside closeout.

| Condition, in order | Rule | Way forward |
| --- | --- | --- |
| Conflicting client IDs, broken booking lineage or disputed gallery ownership | Block both actions. Show a neutral warning without details from the other record. | Review the affected link |
| Claimed invitation with `pending_payment` or confirmation still awaiting project linkage | Block both, even before the booking has a project ID. | Review booking and wait for resolution |
| Confirmed visit in progress or in the future | Block both. Show the next local time and remaining count. | Review shoot |
| Unclaimed, unrevoked, unexpired project invitation | Block both. Closing would invalidate the link. | Revoke deliberately or wait for expiry |
| Open workflow tasks or tasks the next sync would create | Block both. List by visit and due date. | Sync if needed, then complete or explicitly skip each task |
| Manual reminders, missing send history, incomplete gallery processing or no gallery | Warn. Show what remains and require explicit acknowledgement. | Review details or confirm with warnings |
| No unresolved work | Show the destination and workflow effect. | Close project or Archive project |

**Booking rules.** Check both `bookings.project_id` and `project_booking_invites.booking_id`. Include a project-linked legacy booking with no client stamp. Keep an unrelated, unlinked public booking in Bookings for identity review. Follow `reschedule_of` to the stable visit, using the current confirmed replacement for time and status. Ignore cancelled predecessors. Compare `end_utc > now` in UTC and display in the studio timezone. A date typed into `projects.shoot_date` alone never establishes a confirmed visit. Use the scheduling system’s hold resolution, with no payment changes or new expiry clock.

**Task rules.** Reuse the [workflow plan and step history](../app/project_workflows.py) for the saved start time and revision. A missing task on an explicitly skipped step stays skipped. A withdrawn step only counts as planned when eligible again. Manual tasks remain accessible from Tasks after close. The review never completes, deletes, pauses or recreates work. Closing a job must not require sending an email through Mise. An offline handoff is valid.

**Write rules.** Route the full project form and board drag or quick move through the same server-side check in [studio.py](../app/admin/studio.py). A move into either terminal stage opens the review. Keep unsaved edits visible and require saving field changes separately before confirming. A direct POST cannot bypass the review.

1. Bind the preview to project and client IDs, current and requested stage, stage timestamp, current booking IDs and times, invite states, workflow revision, task states, gallery links and warning facts. Count the full set even if the display is paginated.
2. On confirmation, re-read and recompute under one `db.tx()` writer lock. On stale state, blockers or missing acknowledgement, return a fresh review with HTTP 409 and no writes. Restore the board card to the actual column. Keep the existing retainer gate for other moves.
3. On success, update stage and timestamp once, record the existing stage audit, and pause an enabled workflow with its revision and audit in the same transaction. Never withdraw tasks as a side effect of the close action. A repeated confirmation creates no second transition. Reopening leaves workflow activation to the photographer.

**Recovery.** Surface closed or archived projects with future confirmed visits or unresolved linked holds for review. Show withdrawn step counts as context. Do not infer why a project closed from the email subject or reopen jobs in bulk. Let Kevin inspect the booking, reopen if appropriate, then preview the workflow before enabling it. Preserve completed work and operator skips.

### 3. Distinguish files, mail and client activity

Extend [the existing delivery check](../app/admin/studio.py) with one row per verified gallery. Label the primary gallery and list additional galleries linked to the same project. Never infer which visit produced a gallery. A conflicting reverse link or client ID suppresses the affected details and send shortcut. Keep processing, failed assets, publication and email history separate.

Today all three templates write `doc_kind='other'` to `emails_log`. A historical subject line cannot reliably identify a final send. Show **Send type unknown** where attribution is certain but type is missing. Otherwise show **No verified history**. Never backfill or infer approval, download, payment or client receipt from an email.

For new sends, propose one attempt record per explicit submission with a unique submission ID, gallery and project IDs at send time, validated template kind, timestamps, outcome and optional email-log reference. Record the attempt before calling the mailer. Keep network I/O outside the transaction. On return, save the outcome and corresponding successful log entry together. Distinguish accepted by mail server, known failure and unknown outcome. An interrupted attempt stays uncertain. Duplicate submits must not send again. A deliberate resend needs a new confirmation. Store no message bodies, PINs or private links in the new record.

#### Reading gallery attempts in project activity

Project Activity shows the recorded outcome for every verified gallery
attempt, including a rejected message or an uncertain send. **View attempt**
opens the matching entry in Gallery delivery history. The entry there shows
the start time. Activity uses the finish time when known, otherwise the start.
Uncertain outcomes require checking sent mail before any manual retry.

An accepted attempt replaces its matching generic email entry in Activity
only when the receipt and gallery IDs agree. The original log stays in Email
activity. A subject line is never evidence of which template was used. Server
acceptance alone establishes neither receipt nor client approval.

### 4. Give repeat clients a clean start

Offer **New project for this client** from the completed project and the client page. Prefill only the verified client ID, show the client name and active projects, and require a fresh nonblank title. Reuse `create_project`. Save a unique form submission ID and resulting project ID with the new project in one transaction. An exact retry opens that project. Reject reuse with changed inputs. Two deliberate submissions can share a title. Cancel leaves no draft.

Open the new workspace and offer separate choices to create a fresh private scheduling link and preview a workflow preset. Nothing sends or enables automatically. Carry over no property notes, address, site contact, files, access links, invoices, pricing, task history or signed documents. Leave client-level communication preferences untouched.

### Review the schedule before starting a new job

**Client → Sessions** and **New project for this client** show the next confirmed
visit in studio time, whether it has started, and how many more are confirmed.
The new-project screen puts active jobs with the nearest shoots first. A project
date by itself does not confirm a shoot. Cancelled, past and pending visits stay
out of these counts. A booking needs an explicit project link and no conflicting
client ID.

For twilight photos at Ridge Road, choose the existing listing to review its
schedule and additional visits. For Oak Street, choose **Start a separate
project**. The title stays blank and the previous job remains unchanged.

### Find the right listing from a client

**Client → Activity** shows up to 40 recent document, payment and email
events across sessions, including archived jobs. Times use the studio time zone.
Follow the project number and current title to open its activity. Use the number
to tell two projects apart when both have the same title. The project shows
additional context such as handoffs, stage changes and gallery attempts.

## Verification and rollout

| Exercise | Acceptance criterion |
| --- | --- |
| Repeat the reproduction, then reschedule twilight | Zero tasks lost to sending. Only open steps for the rescheduled visit move. Completed and skipped steps stay unchanged. |
| Review, then issue and claim a link, add a task or link a booking in another tab | Every stale confirmation fails without a stage change, partial edit or audit write. Test both form and board routes. |
| Try to close while payment is pending, then let the hold expire | The invitation blocks closure before project linkage. Once scheduling resolves the hold, a fresh review reflects the new state. |
| Finish all work and double-submit close | One stage transition, one pause if enabled, no mail, payment action or new client record. The manual reminder survives. |
| Interrupt mail logging after SMTP acceptance | The attempt stays uncertain. Refresh and retry of the same submission produce no second send. |
| Create Oak Street for the Ridge Road agent twice with the same submission | Exactly one new job, same client, no inherited job data. Booking the new job leaves Ridge Road untouched. |

Use a throwaway SQLite database and fake mail and payment boundaries. Check keyboard navigation, mobile width at 390 px, return focus after a conflict, and the non-JavaScript form. Run repository gates for each PR. Before any rollout, review a one-visit job, a multi-visit listing and an offline delivery with Kevin. If the review UI fails, keep the send fix and server checks, disable the affected shortcut and repair forward. Never replay mail or reverse a migration to recover a screen.

**Reporting impact** — [Reports](../app/admin/reports.py) currently count closed projects as delivered. [Anniversary reminders](../app/anniversary_nudges.py) use the latest closed project’s stage timestamp. Both will reflect the photographer’s close date, which may be later than the final email. Verify this timing and explain it in release notes.

Leave reporting definitions, payment state, cancellation notices, client approvals and Home ranking to their own work. Coordinate with [the v3 proposal](https://github.com/Ayyitskevin/kleephotography/pull/186) and [record integrity review](https://github.com/Ayyitskevin/kleephotography/pull/189) without assuming either is merged.

## Design references

- HoneyBook documents [project-relative task dates](https://help.honeybook.com/en/articles/11239416-assign-tasks-in-a-project) and the [consequences of archiving](https://help.honeybook.com/en/articles/2209125-hide-archive-or-unarchive-a-project-in-honeybook). In Mise, keep deadlines tied to individual visits and preview what closing or archiving will interrupt.
- Pixieset [groups client work in projects](https://help.pixieset.com/hc/en-us/articles/24724197072397-Using-projects-to-organize-your-client-work) and distinguishes [collection email history](https://help.pixieset.com/hc/en-us/articles/115003005052-Reviewing-a-Collection-s-Email-History) from [download activity](https://help.pixieset.com/hc/en-us/articles/360000930212-Reviewing-Collection-Download-Activity). Apply that distinction to gallery evidence while keeping the photographer in control of completion.
