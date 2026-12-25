# Mise v3: one shoot, one continuous record

Start with [the handoff](MISE-V3-HANDOFF.md). This is the implementation contract, not a list of shipped features. Baseline: `main` at `e43839d` (sales workbench S2). Check the current tree before applying any step. A PR, passing CI, a merge and a production check are four different facts.

Read [v3.1 — Studio intelligence](MISE-V3.1.md) before choosing work. Its order, additional packets and revised exits take precedence over the original sequence below.

## What success looks like

1. A buyer sees relevant work, understands the starting price and supplies a brief once. Kevin can open a draft, see the source and correct it without committing to a rate.
2. Each morning Kevin can tell who needs an answer, what's shooting, what's waiting for review, what's owed and which relationship to revisit. Every count opens its underlying records.
3. On location, Kevin can use the brief and mark shots on a phone. In the studio, a named reviewer's submitted set drives edits. Clients can tell selection, approval and file delivery apart.
4. One project's recorded receipts, costs, hours, deadlines and usage rights explain its margin and next opportunity. Missing data never masquerades as a zero.

Keep FastAPI, SQLite/WAL, Jinja, HTMX and vanilla JS in one deployment. Use [ARCHITECTURE.md](ARCHITECTURE.md) for boundaries and [SALES-WORKBENCH-SPEC.md](SALES-WORKBENCH-SPEC.md) for S3–S7. The v2 plan on [PR 177](https://github.com/Ayyitskevin/kleephotography/pull/177) is prior work. The IDs below supersede its sequencing, not its evidence. Do not build parallel versions of the same feature.

## Delivery rules

- One independently reversible change per PR. Dependencies below mean merged code, not a branch with a green badge. Where a row contains multiple steps, ship the read-only step first and split schema, behavior and rollout. Never merge or deploy as part of this plan.
- **R** means human-reviewed under [AGENTS.md](../AGENTS.md): money, migrations, contracts, access/session policy, deploy/restore, or uncertain scope. **G** means no such change. G still needs review for changed interactions. No production writes, real messages, charges, provider activation, or customer data in fixtures.
- Add a module when it owns a shared decision. Route modules parse/authorize/render; `rules.py` holds pure decisions; `queries.py` reads bounded projections; `commands.py` owns a write transaction. Follow `app/sales/`. Do not create empty packages, a second task table, a general event bus, or a second ORM.
- Write commands reload the entity inside `db.tx()`, verify eligibility, version and retry identity, perform writes and audit together, stage durable jobs with `jobs.stage`, dispatch after commit. A repeated request must return the recorded outcome or a clear conflict, never repeat the effect. External delivery is [at least once](AT-LEAST-ONCE.md); don't promise exactly-once email.
- Money uses integer cents, not formatted strings. Store timestamps in UTC, calendar dates as dates. Keep `studio._today()` as the patchable entry for financial dates. Use the two local midnights converted separately to UTC for half-open ranges. Never add 24 hours to infer the next local midnight.
- Schema steps: allocate the next number on fresh main per [MIGRATIONS.md](MIGRATIONS.md). One migration PR at a time. Prove fresh install, upgrade with existing rows, retry and old-app compatibility on throwaway data. Prefer additive nullable shapes with explicit unknowns. Never edit an applied file or roll back by deleting real history.
- Keep both CSS modes and existing HTML hooks. Use the Screening Room tokens, icons and shared controls. Confirm keyboard, touch, narrow viewport, reduced motion, loading, empty, error and expired states. Do not loosen access checks to shorten a flow.

## Ordered work packets

Each packet names its starting code, change and falsifiable exit test. Read top to bottom; when a dependency is pending, choose the first independent packet whose files are free. The letter is the minimum review level.

### 0. Finish the foundations

**F1 · R · Reporting and ZIPs · [177](https://github.com/Ayyitskevin/kleephotography/pull/177).** Review `app/admin/common.py`, `financials.py`, `reports.py`, `home_context.py`, `app/digest.py` and `app/public/downloads.py`. Include both invoice and reservation receipts in collected totals and the rolling seven-day comparison. Reconcile total, count, monthly export and itemized paid rows, including offline payments. Keep client-only figures labeled if a reservation lacks a client. A cached ZIP must download under disk pressure; a missing one returns 507 without a job. Compare 50 local requests per page against main on the same synthetic 5,000 invoice and 1,000 reservation payments; investigate p95 over 1.2× baseline before sign-off.

**F2 · G · Uploader · [178](https://github.com/Ayyitskevin/kleephotography/pull/178).** `app/admin/uploads.py`, `static/uploader.js`, `templates/admin/gallery.html`, scheduler. Preserve `/upload`. Treat `(gallery, upload_id)` as one file. Serialize append, completion and stale cleanup per upload. Cap actual streamed bytes, compare replay bytes, reject gaps, recheck section ownership, avoid a second full-size copy on the same filesystem. A lost completion response must not duplicate an asset, job or revision. Keep a bounded recovery window. Verify with concurrent PUT and complete, rollback, low disk, deleted section and expired staging.

**F3 · G · Browser recovery · after F2.** On reload offer resume after reselecting the same file. Persist only a short-lived, gallery/section-scoped resume reference and fingerprint, not file contents. Match the bytes, not just name/size. Query the authoritative offset, handle a missing session explicitly, retry only failed files. Use streaming or per-chunk digests for integrity, never buffer a whole film. One queue across drops, at most three active files, no reload over an active transfer. Verify a generated 250 MiB video, a ten-second disconnect, refresh, same-name changed file, a lost final response and a byte-identical stored original. Record request sizes and rate against a 90 MiB legacy upload on the same connection. The real tunnel check requires separate authorization.

### 1. Trust the handoffs

**T1 · R · Inquiry conversion · independent.** `app/admin/studio.py` → one command under `app/sales/` for client and quote conversion. Preserve matching, booking date, editable draft intro, existing redirects and explicit unconvert. Claim an unconverted, active inquiry once. If already converted, return the recorded destination or a conflict; never guess which later proposal was the original. Stage the Notion sync in the same transaction. Simultaneous clicks create one intended project and draft. A failure staging the job commits nothing. Undo preserves edited records.

**T2 · R · Amounts clients see · independent.** `app/public/workspace.py`, `templates/public/workspace.html`, `app/admin/home_context.py`. Use the existing payment decision for the next charge. Label invoice total, received, outstanding and next payment distinctly. An unpaid $2,000 invoice requesting a $500 deposit has $2,000 outstanding, not $500. After that deposit the next balance is $1,500. Check paid, offline, no-deposit, exact-cent, zero and partially paid cases. Never change checkout or a payment state in a display patch.

**T3 · G · Proof progress · independent.** Trace `_proof_status_for_visitor`, `studio_context._ctx_proofing`, gallery cards, detail counts and `activity.favorites_export`. One reviewer must meet all targets on one gallery; distinct picks across visitors cannot be pooled. Cap progress by section, choose one best reviewer deterministically, and keep aggregate popularity separate. Six plus four picks by different visitors do not satisfy ten. Neither do two people each completing a different chapter. Preserve zero-target and expiry behavior.

**T4 · R · Studio calendar · after F1.** Make `config.TIMEZONE` authoritative even on a UTC host. Start with the financial reads and `studio._today()`; inventory remaining SQLite `localtime`, `date('now')`, date-only fields and host-clock calls. Use indexed UTC bounds for filtered reads, consistent zone-aware month grouping, and the same date for ledger display and export. Preserve the single-owner regression test by testing the actual owner. Run with host UTC, business New York, both DST transitions, month/year rollover, prior period and a second business zone. Validate operational timezone assumptions before rollout.

### 2. Client and editing workflow

**D1 · G · Reviewer's export · after T3.** Keep `favorites.txt` compatible. Add a clearly labeled visitor filter, extension-free comma-separated copy and fallback selectable text in `templates/admin/activity.html`. Preserve selection order, case and embedded periods. Warn on duplicate stems or commas instead of silently losing frames. Test mixed HEIC/JPEG, same basename from two cameras, empty and unrelated visitor. Verify the actual filter in Lightroom and Capture One before claiming compatibility.

**D2 · R · Explicit selections · after T3.** First add immutable submission headers `(gallery, reviewer, revision, submitted_at, operation_key, digest)` and ordered lines `(submission, asset, filename_snapshot, section)` with scoped uniqueness. Define retention when an asset or visitor goes away before migrating. Do not backfill approvals from favorites. Then add a review page, submit command with current target/asset validation, receipt and separate operator decisions. `In progress → submitted → changes requested → new revision` or `submitted → approved → delivered`. Only an explicit submit freezes a set. A favorite edit cannot change a submitted set; delivery is independent of reaching a target. Show who, when, revision and differences. Verify two reviewers, stale tabs, retried submission, expired gallery, deleted frame and a later correction. Export from the chosen revision, not current hearts.

**D3 · G · Large galleries · after T3.** `static/lightbox.js`, `app/public/gallery.py`, `templates/public/gallery.html`. First add favorites-only and keyboard/touch zoom, pan, reset on change, accessible comparison of two stills. Keep video controls, timecoded notes and deep links. Then page tiles by a stable section/position/id cursor and replace wholesale `_takes_oob` rewrites with deltas plus a resync path. Preserve pick order across unloaded pages. Probe 500 assets with 300 picks on mobile: first page ≤80 tiles, no lost/duplicated frames, no full-list response on ordinary toggles. Measure bytes and time before/after. Add bulk drag reorder separately with keyboard alternative and atomic section membership checks.

**D4 · R · Delivery policy · after F2, T2, D2.** Separate review access, approved originals, web/print variants, expiry, limits and optional paid gate. Legacy defaults must preserve existing delivery. Use one decision for gallery UI, direct files, variants, cached and fresh ZIPs, status and worker outputs. Recheck eligibility at retrieval, not only queue time. Define the linked invoice explicitly; a missing or ambiguous invoice cannot unlock a gated gallery. Verify each variant before/after settlement, revocation, expiry and gallery changes. Do not enable without approved licensing and refund rules.

**D5 · R · Client path · after T2.** Extend `workspace.next_step` to offer the next sent document after proposal acceptance or agreement signature. Keep client choices explicit; never sign or pay from navigation. Handle multiple documents and draft-only projects. Review gallery access separately before any PIN change. Add branded HTML with plain-text fallback and accessible PDFs for invoices, receipts and signed agreements as separate reviewed changes. Verify unchanged signed text/hash, same document permissions, expired links and offline mail captures. No real sends.

### 3. Daily operations

**C1 · G · History · independent.** Implement sales S3 exactly as in [the detailed contract](SALES-WORKBENCH-SPEC.md#b-one-readable-prospect-history). Share a bounded `app/sales/queries.py` projection and one partial between prospect detail and guided review. Show actual contact, task and handoff records once, with occurred and recorded dates. Exercise ties, backdates, second page, bad filter, holds and zero GET writes. S4 internal notes are a separate optional R migration, not contact.

**C2 · G · Home · after C1, T2, T3.** Reuse `_ctx_on_deck`, Today, S5 eligibility, license expiry and delivery checks. Rank overdue commitments, inbound replies, shoots, editing/delivery blockers and eligible follow-ups. Keep the eight-card limit with visible full counts and filtered destinations. A card carries a stable key, reason, due date, entity and action. Deduplicate before truncation, apply holds and snoozes first. Compare every counter with its linked list. Test a full queue, tomorrow rollover, expired license and a failed encode. No automated contact.

**C3 · G · Project summary · after C2.** Give `project_detail` one read-only summary of the brief, next obligation, shoot, documents, selection revision, delivery and license. Link to existing editors. Reuse `_delivery_check` and existing timeline, not a second activity store. Test a project with no gallery, a retainer with multiple shoots, a partial payment and a stalled job. A phone user must reach the blocker in one action.

### 4. Website to brief

**W1 · G · Specialty paths · independent.** Preserve the three Screening Room doors. Use `site_catalog.SERVICES`, `specialty.html`, `work_detail.html`, `/contact` and `/book`. Real estate: address/size, add-ons, availability. Portraits: session, team size, style and prep. Food: setups, deliverables and usage. Commercial: channels, territory, term and consultation. Retainers: monthly cadence and deliverables. Start commercial/retainer as inquiry paths, not unsupported bookable products. Carry a validated stable package key and source work into the form; edits/errors keep them. Show relevant proof, starting rate and one primary next action. Check both themes, seeded and empty content, mobile, no JS and analytics without personal data.

**W2 · R · Persistent brief · after W1, T1.** Add a versioned structured brief linked to the inquiry and resulting project. Capture service/package IDs, source, target date, scope value/unit, usage and budget as optional validated fields. Keep `dish_count` compatibility and existing plain-text intake for downstream consumers. Unknown historical values stay unknown. Preserve the submitted snapshot and explicit operator corrections separately. Never turn a starting rate into a binding quote. Test website → inquiry → draft → project, changed catalog, retry, invalid option and old rows.

**W3 · R · Catalog consistency · after W2.** Share stable package identifiers and numeric starter prices between the public catalog and proposal presets. Preserve named exceptions, manual edits and existing signed/sent snapshots. Test changing a starter rate on new drafts only. Review external catalog synchronization separately.

### 5. Production

**P1 · G · Shoot-day view · independent read-only first.** Extend `app/admin/shotlist.py`, Today and the project page. Pull existing schedule, venue, parking, contacts, style references, brief, shots and deadline into a phone layout with large tap targets, progress, print fallback and a return link. Label absent fields; never infer a confirmed booking from an inquiry. Test two shoots at one venue, no booking, mobile landscape and keyboard.

**P2 · R · Production checklist · after P1, W2.** Only add missing equipment, deliverable, deadline and revision fields. Keep one shot list. Store explicit check/uncheck commands, not blind toggles. Verify two devices editing the same shot with an expected version; conflict offers reload/reapply. No automatic stage changes.

**P3 · R · Offline mode · after P2.** Require explicit device opt-in and privacy review before caching. Limit to the selected shoot and minimum data. Queue operation IDs and expected versions, display unsynced count and conflicts, reauthorize before replay. Expire/clear local data on logout and cutoff. Never cache PINs, financial docs or originals. Verify airplane mode, app restart, reconnect twice, stale edits and account change. Keep paper fallback.

### 6. Economics and rights

**B1 · G · Attribution · after C1, W2.** Implement S6 outbound outcomes separately from inbound conversion. Show counts and denominators with drill-downs by source, service and cohort. Distinct won projects, not invoice rows; don't count a handoff as a booking. Define unknowns, duplicate referrals and zero denominators. Show delivery turnaround only between evidenced timestamps and repeat rate only for identified clients.

**B2 · R · Cash adjustments · after T4.** Before net reporting, design append-only adjustments for both receipt sources. Reconcile partial/cumulative refunds, disputes, reversals and fees by provider object and event identity, including out-of-order/repeated events. Review status transitions, offline receipts and reporting period policy separately. Test with synthetic fixtures and provider test mode only. No charge creation or replay on production.

**B3 · R · Profitability · after B1, B2.** Link direct costs and logged work minutes to projects; preserve expense records and mark incomplete allocation. Cash contribution = attributed receipts less net adjustments, fees and direct costs, with no double subtraction. Show contribution per logged hour only with positive, complete time. Split contracted receivables from speculative pipeline forecasts. Reconcile individual projects, unallocated bookings, repeat clients, specialty totals and exports before enabling S7. Tax, discounts and installments need their own approved business rules and migration, including cent rounding and historical totals.

**B4 · G · License renewal queue · independent.** Reuse `licenses.expiry_cue`, `effective_coverage` and Studio's existing expiring list. Include usage, holder, covered brands, end date and linked project. Offer an internal task or reviewed draft only. Test perpetual, lapsed, descendant coverage, holds and duplicate tasks. No assumed renewal or automatic send.

### 7. Maintenance and operations

**M1 · G · Continuous.** Move only touched decisions to shared owners as above. Add characterization tests first, migrate consumers, then remove the superseded helper. Track query counts on Home and gallery pages; fail on per-tile SQL growth. Introduce type checks incrementally on extracted modules. Keep legacy CSS until both-mode visual evidence and explicit retirement approval. No file-size-driven rewrites.

**M2 · R · Conditional.** Profile gallery latency while transcoding real local fixtures. Only split the worker if measured contention warrants it. Specify leases, retries, recovery, resource limits and one scheduler owner. Rehearse restart mid-job and verify a scratch restore per [DR.md](DR.md). Host configuration, deployment and lockout storage are separate reviews. A local backup is not evidence of off-host recovery.

### 8. Optional assistance

**A1 · R · after W2, P1 and a demonstrated operator need.** Start with deterministic brief and shot-list suggestions, then evaluate optional model drafts against the same synthetic examples. Proposed uses: pre-meeting history, follow-up copy, package comparison, renewal suggestions and portfolio shortlist. Show source facts and unknowns; allow edit/reject. No model access to write commands, secrets, unapproved media or providers. No automatic outreach, signing, pricing, payment, rights changes or publication. Test invented prices, withheld consent, stale input, model failure and disabled-provider parity. Record time saved and incorrect suggestions before expanding.

## Review evidence

For each packet record the starting SHA, branch/PR, files, failing-before scenario, passing checks with counts/skips and mocks, manual checks, remaining risk and next eligible ID in the handoff or PR. Run the [four gates](../AGENTS.md) on the exact head before pushing. Run Node and relevant Playwright journeys for browser changes. Compare performance on identical fixture data and report inconclusive results. Never equate a synthetic check with live verification. For a rollback, revert the app change on a reviewed branch, preserve data and any applied migrations, and test the previous reader against the new data first.
