# Mise v3.1 — Studio intelligence

This amends [v3](MISE-V3.md), not the database. Keep all 28 packets, their review
boundaries and tests. This file changes priority, adds T5–T7, C4 and W4–W6,
and tightens the exit criteria for D3, D5, B3 and M1–M2. For **what actually
exists** and where to restart, use the [handoff](MISE-V3-HANDOFF.md).

## Order of work

1. Repair the dev audit independently. Review open branches on their own merits.
   Verify operational recovery before a production rollout, not after a worker split.
2. Trust: T7 intake, T5 reporting, T6 relationships, T4 calendar (after F1).
   T5a, T6a and T7 are independent of each other. Keep financial, migration,
   delivery policy and access changes in separate reviews.
3. Media: F3 after F2; D3 after T3. D3's isolated response-size work can
   start before reviewer changes merge because it must not change target semantics.
4. Studio: C1 → C2 → C3, adding C4's response evidence before making promises
   actionable. C1 is independent. W4 and W5 can start alongside it.
5. Acquisition: W1–W3 plus W4–W6. Delivery: D1, D2, D4, D5. Production: P1–P3.
   Economics: B1–B4; start a data-coverage inventory before B3. A1 last.

Respect [v3's dependency and review rules](MISE-V3.md#delivery-rules) unless
explicitly amended here. A packet with a pending parent is not ready to ship.
Move to the next independent read instead. Test against synthetic SQLite and
local media only. Do not use live customer data, send messages, enable providers,
change production, merge, or deploy. R = separate human review; G = independent
non-sensitive work. Each suffix below is a separate reviewable step.

## Trust

### T5 · R · Report what happened

**T5a, truthful labels and counts.** Start with `app/admin/reports.py`,
`templates/admin/reports.html` and `app/admin/common.py:gallery_card`. On
`e43839d`, closing one project with two sent invoices, no bookings, leads,
galleries or receipts reported two bookings, 100% lead → paid and one delivery.
An empty published gallery also said Delivered. Reproduce before changing code.
Label issued invoices and average invoice value as such. Count confirmed
scheduling rows separately, never checkout holds or invoices. Name the date
basis. Label stage counts as current snapshots, not proof of a journey. Closed
is not paid, archived is not necessarily lost, and published is not delivered.
Avoid changing existing downloads or ability to review. Check zero, partial
payment, cancelled booking, reopened project and expired gallery.

**T5b, evidence and drill-downs** (after T4, T1 and T6). Define a metric's
source, record identity, clock, exclusions, window and link before showing it.
For each range count, its filtered, stable, paged list must reconcile to the
same total, not just the visible page. Keep identified confirmed shoots separate
from consultations and unclassified event types. Keep signed contractual value
separate from invoiced, outstanding and received money. Reuse F1/T2; never
add a deposit twice or assume a requested deposit was received.

For qualified inquiry cohorts, record qualification explicitly or leave it
unknown. Use inquiry creation date, not the payment date, for cohort membership.
Show the number with evidenced first receipts by the observation cutoff over
eligible inquiries, plus unlinked/ambiguous cases and pending outcomes. Do not
attribute one payment to several leads; use explicit links, no name guessing.
Show `—` for an empty denominator. For repeats count distinct client identities
with at least two distinct qualifying engagements, not two invoices. Validate
against late receipts, multiple invoices, linked reservations, holds, absent
links and a zero-size cohort. No claims about ad performance from a click.

### T6 · G then R · Reconcile before fixing relationships

**T6a, read only.** `projects.gallery_id` is the primary pointer read by
`studio._delivery_check` and `public/workspace.py`. `galleries.project_id`
groups galleries for `studio_context._ctx_proofing`. A gallery linked only
the second way can appear in Studio but not the project delivery summary.
Expose discrepancies in an authenticated, bounded operator view with counts,
reasons and links to existing editors. Distinguish valid sibling galleries from
missing or conflicting primary links, and flag conflicting clients. Check
unallocated booking receipts, published galleries without ready assets,
impossible targets and unfinished obligations on archived projects. Show missing
data as needing review, not an instruction to overwrite it. No GET writes,
auto-repair, contact, cross-client links in client views or new access grants.
Test two siblings, conflicting ownership, no media, failed processing,
zero-target sections, archived work, pagination and a healthy control.

**T6b, R.** Review the meaning of primary vs additional galleries with Kevin.
Propose a single explicit link command with transactional ownership checks,
expected prior links, audit and a conflict preview. Do not infer ownership
from names or auto-backfill legacy rows. Inventory affected links and prove
that a correction cannot expose another client's documents or media before
changing any writer or workspace query.

### T7 · R · Reliable intake

**T7a, public contact.** The current `/contact` insert commits before the
notification job. Injecting a `jobs.stage` failure gave HTTP 500, one inquiry
and no jobs. Retrying created two inquiries. Put validated intake plus durable
owner notification and Notion intent in one `db.tx()`, dispatch after commit.
Give each form a submission identity, bind it to the normalized request,
and keep it on validation errors. Return the original success on exact replay
and an explicit conflict on changed data. Two distinct forms may intentionally
contain the same words. Preserve old clients, throttling, bot handling, accessible
errors and non-JS submission; never log private form data or operation keys.
No raw content in the retry receipt. Keep external delivery at least once per
[the existing policy](AT-LEAST-ONCE.md); do not promise exactly-once SMTP.
Separate an additive migration, if required, from activation. Use the existing
job failure/retry surfaces; never retry uncertain sends silently.

Race two submissions, lose a response, inject failure at each staging step,
disable workers and mail and retry with a changed payload. Expect one business
record and one set of durable intents per accepted identity, no writes on
rollback, and no repeat acknowledgement on replay. Confirm a failed owner
notification is visible and recoverable. **T7b**: inventory custom forms,
print and reactivation handlers; apply the same guarantees in separate steps
without changing each path's consent, access, downstream format or recipients.

## Work and acquisition

### C4 · G then R · Client commitments

`home_context._ctx_reply_queue` measures time since intake, not time without a
personal response. Contact advertises a reply; Services advertises a quote.
Keep those promises separate. **C4a**: inventory persisted reply, send, delivery
and pending-task evidence in Inbox, Home and the project timeline. Display
“no reply recorded” rather than claiming no contact. An automated thank-you,
owner notification, draft or client conversion is never a personal reply.
Show recorded reply, new inbound after reply, no evidence and missing channel
as different cases. Verify manual and failed messages; no send from a GET.

**C4b** after C1/T4: agree on business hours, weekends, holidays, time zone
and cutoff rules before claiming “overdue.” Use existing tasks with a linked
promise type, due instant, owner, completion evidence and blocker. Separate
any missing fields into a reviewed migration. Integrate with C2, respecting
holds, deduplication and the eight-card cap. Test Friday evening, DST,
holidays, rescheduling, reopen, cancellation and ten simultaneous obligations.
Every full count must open its eligible list. No inferred completion or auto-send.

### W4 · G · Preserve specialty through the quote

Use `specialties.py` and catalog service keys to choose a matching public
photograph, relevant work and scope on `/contact` and validation errors.
Never substitute a different specialty as evidence if a matching frame is
absent. Preserve typed input and generic contact. First test all three
package links against one public frame per specialty: on main all three
showed the same food image. Check no media, ambiguous service, changed
package and JS disabled. W1 extends the form, W2 preserves the brief, W3
owns rate changes. Do not duplicate their schemas here.

### W5 · G then R · Referral versus support

In `templates/public/gallery.html` both “Reserve a shoot” and “Message Kevin”
currently prefill a delivery question. **W5a**: separate new-work and delivery
intents through `site._contact_prefill`, including accessible, editable no-JS
defaults. Keep private gallery details out of referral URLs and analytics.
No implicit customer or account association. Check both rendering modes,
unknown intent, special characters and that existing print requests still work.
**W5b**: separate print/format expansion, licensing requests and support from
new leads using W2's explicit source. Test referral → project → attributed
receipt once, unrelated buyer, declined request, repeated submit and no link.
Rights changes always require a separate review.

### W6 · G then R · Measure without identifying visitors

Use existing optional `static/site.js` Plausible hooks. Allowlist only fixed
page group, specialty, package key and action. No free text, customer identity,
gallery titles, slugs, tokens or query strings. Analytics off must make no
external requests. Distinguish tier click, first form interaction and a
committed inquiry (not validation, bot success or reload). Test in a local
browser with a captured callback and no provider. Treat traffic events as
anonymous counts; never join them to identities. T5b/B1 own the separate
first-party outcomes: qualified inquiries, acceptance, paid and repeats.
Record coverage and denominators. Test one hypothesis at a time (e.g.
specialty evidence vs generic copy); use task completion and interviews
when observations cannot support a conversion claim.

## Revised exits for existing packets

- **D3:** local baseline on `e43839d`, 10 warm TestClient GETs, one chapter,
  synthetic stills. At 50/500/1,000 frames and 30/300/600 picks, HTML measured
  57,037/499,205/991,015 bytes and median 6.86/24.23/43.74 ms. `_takes_oob`
  produced 31/301/601 replacements. These are not network or phone timings.
  First remove full renumbering on ordinary additions; preserve removals,
  order, resync and existing OOB hooks. Then ship the ≤80 tile initial page,
  favorites-only, deep links, comparison/zoom and optional return position.
  Recheck all three fixtures and mobile browser behavior including stale tabs,
  deleted media and video. No private file data cached for convenience.
- **D5:** evolve the existing workspace into the client production room, not
  a new login. Show stage, next action, upcoming milestone, money and files
  from separately evidenced facts. Only expose client-safe brief and schedule
  details. Never promote a draft, internal task, note or approval inferred
  from hearts. Test two galleries, unsigned agreement, partial payment,
  selection awaiting approval, expired access, missing deadlines and no files.
- **B3:** start a read-only coverage inventory now. Separate capture of prep,
  travel, shooting, editing, revisions and outsourcing from final computation.
  Track mileage, expenses, fees, usage income and elapsed minutes once per
  project. Review allocation, taxes, corrections and history before migrations.
  $450 less $45 over 3 h = $135/h; $1,800 less $300 over 18 h ≈ $83.33/h.
  These are illustrative contribution rates, not profit. Unknown time or costs
  cannot produce a confident rate. Report complete vs incomplete projects,
  repeat relationships and renewable licenses by specialty and quarter.
- **M1:** measure critical journeys at 390 and 1280 px in both themes.
  At 390, Home/gallery editor/Reports overflowed before these changes.
  Require no document overflow or clipped actions; allow deliberate scrolling
  within labeled tables. Track SQL count, bytes and interaction time on stable
  small and large fixtures. Investigate regressions over 20% on paired runs.
- **M2:** separately verify [monitoring](MONITORING.md), independent encrypted
  backup and [scratch recovery](DR.md) before relying on them. Record the last
  verified restore, elapsed time and sample media checks. No production probe,
  restore or provider setup without permission. Worker separation still requires
  measured contention; no stack replacement based on HTML size.

## Scorecard and stop conditions

Release checks: zero duplicate keyed submissions, unexplained reconciliation
differences, lost selections or private data in analytics. Existing relationship
exceptions need a visible list, not silent correction. Test one complete path
per specialty without brief re-entry, a second reviewer and a returning client.
Operational targets: reply within the advertised business day and no missed
commitments. Record observed coverage before reporting either. Establish actual
inquiry-to-paid and repeat revenue baselines before setting improvement goals.
Record test scope, evidence, unresolved decisions and next eligible packet using
the [handoff format](MISE-V3-HANDOFF.md#end-each-session-with-a-resumable-record).
