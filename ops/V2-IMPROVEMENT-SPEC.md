# Mise v2 improvement spec

This file is the canonical plan for the v2 improvement work on Mise. It turns the 13 slices of the codebase review taken at `main` `e43839d` into 12 PRs in 4 waves. Each PR is one change with its own evidence. Check a box only when its evidence exists.

When this file and the review disagree, this file wins. [Departures from the review](#departures-from-the-review) lists each difference. When this file and `AGENTS.md` disagree, `AGENTS.md` wins, and you stop and ask Kevin.

## What changes

- Wave 1 makes money and delivery honest. PR-1 gives the studio one clock, one revenue read, and one ZIP disk floor. PR-2 lets uploads pass the 100 MB Cloudflare body limit. PR-3 locks originals until the invoice is paid. PR-4 puts refunds, disputes, and Stripe fees in the ledger.
- Wave 2 joins the client's path. PR-5 runs proposal, contract, and deposit as one flow and opens the gallery from the workspace with no second PIN. PR-6 speeds up curation. PR-7 adds branded email and PDF documents. PR-8 gives the gallery viewer zoom, a favorites filter, and paged tiles.
- Wave 3 retires the legacy stylesheet stack (PR-9).
- Wave 4 adds sales tax and installments (PR-10), splits the largest modules (PR-11), and moves media jobs out of the web process (PR-12).

A wave is a priority group, not a gate. A PR starts when every PR it waits for has merged, whatever its wave.

## Status key

- `planned` means no branch exists yet.
- `in-pr` means a PR is open for review.
- `merged` means the change is on `main` and its live box is checked.

## PRs in landing order

| PR | Slice | Change | Lane | Wave | Waits for | Status |
| --- | --- | --- | --- | --- | --- | --- |
| PR-1 | S0.1, S0.2 | One studio clock, one revenue read, one ZIP disk floor | green | 1 | nothing | `in-pr` |
| PR-2 | S1.1 | Chunked, resumable gallery uploads | green | 1 | nothing | `in-pr` |
| PR-3 | S1.2 | Per-gallery download rules and paid-invoice originals | red | 1 | PR-1, PR-2 | `planned` |
| PR-4 | S3.1 | Refunds, disputes, and Stripe fees in the ledger | red | 1 | PR-1 | `planned` |
| PR-5 | S2.2 | Proposal to deposit in one flow, workspace opens the gallery | red | 2 | nothing | `planned` |
| PR-6 | S1.3 | Drag reorder and Lightroom filename copy | green | 2 | PR-3 | `planned` |
| PR-7 | S2.1 | HTML email and PDF invoices, receipts, and contracts | red | 2 | PR-4, PR-5 | `planned` |
| PR-8 | S2.3 | Viewer zoom, favorites filter, and paged tiles | green | 2 | PR-6 | `planned` |
| PR-9 | S4.1 | Retire the legacy CSS stack | green | 3 | PR-8 | `planned` |
| PR-10 | S3.2 | Sales tax, discounts, and installment schedules | red | 4 | PR-7 | `planned` |
| PR-11 | S4.2 | Domain packages and Pyright in CI | red | 4 | PR-8, PR-10 | `planned` |
| PR-12 | S4.3 | Standalone media worker and keyed lockout table | red | 4 | PR-5, PR-11 | `planned` |

## Dependency graph

```mermaid
graph LR
	PR1[PR-1 S0.1 S0.2] --> PR3[PR-3 S1.2]
	PR2[PR-2 S1.1] --> PR3
	PR1 --> PR4[PR-4 S3.1]
	PR3 --> PR6[PR-6 S1.3]
	PR4 --> PR7[PR-7 S2.1]
	PR5[PR-5 S2.2] --> PR7
	PR6 --> PR8[PR-8 S2.3]
	PR8 --> PR9[PR-9 S4.1]
	PR7 --> PR10[PR-10 S3.2]
	PR8 --> PR11[PR-11 S4.2]
	PR10 --> PR11
	PR5 --> PR12[PR-12 S4.3]
	PR11 --> PR12
```

An edge means the later PR edits a file that the earlier PR edits, or reads a contract that the earlier PR adds. The later PR branches from `main` after the earlier PR merges. Two PRs that edit the same file never run at the same time.

PR-1, PR-2, and PR-5 branch from `main` today. PR-4 branches as soon as PR-1 merges.

These files carry the edges. Each pair of PRs on one row has a path between them in the graph.

| File | PRs, in order |
| --- | --- |
| `app/admin/galleries.py` | PR-1, PR-3, PR-6, PR-11 |
| `templates/admin/gallery.html` | PR-2, PR-3, PR-6 |
| `app/public/downloads.py` | PR-1, PR-3 |
| `app/public/gallery.py` | PR-1, PR-6, PR-8, PR-11 |
| `templates/public/gallery.html` | PR-3, PR-6, PR-8 |
| `static/screening-admin.css` | PR-2, PR-6, PR-9 |
| `static/screening.css` | PR-8, PR-9 |
| `app/admin/common.py` | PR-1, PR-4, PR-11 |
| `app/admin/financials.py` | PR-1, PR-4, PR-10 |
| `app/admin/reports.py` | PR-1, PR-4 |
| `app/public/pay.py` | PR-4, PR-7, PR-10 |
| `app/public/docs.py` | PR-5, PR-7 |
| `app/public/workspace.py` | PR-5, PR-12 |
| `migrations/` | PR-3, PR-4, PR-10, PR-12, ordered by the [migration rule](#migration-rule) |

## Gates for every PR

Every PR passes the four `AGENTS.md` gates before merge.

```sh
source .venv/bin/activate
python -m pytest tests/ --ignore=tests/smoke -q -m unit
python -m pytest tests/ --ignore=tests/smoke -q -m integration
MISE_DATA_DIR=$(mktemp -d) MISE_SECRET_KEY=test MISE_ADMIN_PASSWORD=pw \
 python -m pytest tests/ -q -m smoke
ruff check . && ruff format --check .
```

The lane comes from `AGENTS.md`.

- A green PR changes nothing on the red-light list. It may merge on green gates, unless it is review-gated.
- A red PR touches the money path, a migration, deploy, security, or a document a client signs. Open it on its own branch with the risk in the PR body. Kevin merges it. No agent merges a red PR.
- A review-gated PR changes what a client or Kevin does on screen. It waits for Kevin's review before merge, whatever its lane. The review-gated PRs are PR-2, PR-3, PR-5, PR-6, PR-7, PR-8, and PR-9.

Tests alone do not verify a PR. A PR is verified when its unit, live, and perf boxes are all checked. Measure each perf baseline on `main` before you write the change.

## Migration rule

Only PR-3, PR-4, PR-10, and PR-12 add migrations. This file reserves no migration number, so it names each file `migrations/NNN_<name>.sql`.

1. When you cut the branch, take the next free prefix on current `main`. Today that is `089`, because `088_prospect_outreach_preferences.sql` is the latest file.
2. Before merge, rebase on `main`. If another migration merged first, rename your file to the next free prefix.
3. Run `python scripts/check-migration-numbering.py` after every rename.
4. Merge one migration PR at a time. The next migration PR rebases and renumbers before its own merge.

A rename is safe only while the file has never run on production. `ops/MIGRATIONS.md` rule 2 forbids a rename after production records the file.

## PR-1 · One studio clock, one revenue read, one disk floor

Slices S0.1 and S0.2. Lane green. Wave 1. Status `in-pr`. Branch `cursor/v2-phase0-truth-and-integrity-70de`.

PR-1 reads money and writes none, so it is in the green lane. It still goes through review, because the Collected figure and `income.csv` change for the accountant.

- [x] Depends on nothing.
- [x] Edits `app/admin/common.py`, `app/admin/financials.py`, `app/admin/reports.py`, `app/admin/galleries.py`, `app/public/gallery.py`, `app/public/downloads.py`, `app/gallery_reminders.py`, `app/review_requests.py`, `app/service_api.py`, `templates/admin/financials.html`, `tests/test_studio_clock.py`, `tests/test_collected_revenue.py`, `tests/test_public_security.py`, and this file.
- [x] Builds one owner for each of three decisions.
	- `studio._today()` replaces `dt.date.today()` in `public/gallery.is_expired`, `gallery_reminders.sweep`, `review_requests.sweep`, `admin/galleries.transfers`, `admin/galleries.create_transfer`, `service_api.galleries_expiring`, and `service_api.press_recent`. `press_recent` also binds its upper bound to that date instead of SQLite's `date('now', 'localtime')`.
	- `common.collected_by_month()` and the new `common.collected_in_range(start, end)` read one `payments UNION ALL booking_payments` source and decide the day with `'localtime'`. The Financials card, ledger, and `income.csv`, and the Reports Revenue KPI, prior period, chart, and `revenue.csv` read only these two. The Reports booked and leads counts use the same `'localtime'` bounds. A booking payment prints in the ledger as `BK-0042` with no invoice link.
	- `downloads._require_zip_headroom()` returns 507 when free space is below `MIN_FREE_GB`. `download_favorites`, `download_section`, and `download_zip` call it before they build or queue a missing archive.
- [ ] The result you see. A payment at 22:30 on 31 July in New York shows in July on Financials, Reports, `revenue.csv`, and `income.csv`. A reservation fee paid at booking shows in the Collected card, the ledger, and Reports revenue. On a full disk, all three ZIP routes refuse a new archive and still serve one already built.

Verification:

- [x] **Unit.** `tests/test_collected_revenue.py`, `tests/test_studio_clock.py`, and the archive tests in `tests/test_public_security.py` pass in the unit and integration gates. Each new test failed on `main` before the fix, except two groups that pin behavior that already worked. Those are the favorites low-disk case and the cached-archive cases.
- [ ] **Live.** After deploy, open `/admin/financials?range=ytd`, `/admin/reports?range=ytd`, `/admin/financials/income.csv?range=ytd`, and `/admin/reports/revenue.csv` on production. These are read-only pages. Pass when the Collected card, the sum of `Paid` rows in `income.csv`, and the sum of this year's rows in `revenue.csv` match to the cent, and the Reports Revenue KPI matches them to the dollar. Then run a local instance with `MISE_MIN_FREE_GB=100000` and request an uncached section ZIP. Pass when it returns 507 and the count of `zip_build` and `zip_subset` rows in `jobs` does not change.
- [ ] **Perf.** The metric is p95 server time of `GET /admin/financials?range=ytd` and `GET /admin/reports?range=ytd`. The probe is 50 sequential `TestClient` requests per page against a scratch database with 5,000 `payments` rows and 1,000 `booking_payments` rows. Measure the baseline first, on `main` at `e43839d`. The box fails when either p95 rises more than 20% over its baseline.

PR-1 leaves these gaps on purpose.

- Home's 7-day collected delta at `app/admin/home_context.py:127` sums `payments` alone. PR-4 moves it onto the read owner, because PR-4 changes what collected means for every reader.
- Client P&L at `/admin/financials/clients` and the Reports top-clients table rank invoice payments only. `bookings.client_id` is nullable, so a booking payment has no reliable client. PR-4 reworks Client P&L and decides how to attribute booking payments.
- `app/admin/contracts.py:104` still calls `date.today()`. The file is red-light, so PR-5 moves it to `studio._today()`.
- The prior-period queries in `reports()` use the same expressions as the current period. No test pins them directly.
- A ZIP route on a low disk refuses even when a job for the same archive is already queued. The queued job still runs, and the next request after it finishes serves the file.

## PR-2 · Chunked, resumable gallery uploads

Slice S1.1. Lane green. Wave 1. Status `in-pr`. Branch `cursor/v2-chunked-uploads-70de`. Review-gated, because it changes the upload screen.

- [x] Depends on nothing. Branched from `main`.
- [x] Edits `app/admin/uploads.py`, `templates/admin/gallery.html`, `static/uploader.js` (new), `static/screening.css`, `static/screening-admin.css`, `app/scheduler.py`, `tests/test_upload_chunks.py` (new), and `tests/js/uploader.test.mjs` (new).
- [x] Builds three upload routes under `/admin/galleries/{id}/uploads`.
	- `POST /admin/galleries/{id}/uploads/init` checks the gallery, section, extension, and `MIN_FREE_GB`. It returns an `upload_id` and stages the file under `DATA_DIR/tmp_uploads/{id}`.
	- `PUT /admin/galleries/{id}/uploads/{upload_id}?offset=N` appends one chunk of at most 8 MB. It returns 409 when `N` is not the staged size, and a replay at the exact offset changes nothing.
	- `POST /admin/galleries/{id}/uploads/{upload_id}/complete` checks the size, moves the file into `original/`, inserts the asset, queues its derivative job, and bumps `content_rev` in one `db.tx()`.
	- The recurring sweep in `app/scheduler.py` deletes staged files older than 24 hours.
	- The page gets a drop zone, 3 files in flight, a progress bar per file, and a retry on a 5xx or network error. The legacy upload route stays for scripts and smoke tests.
- [ ] The result you see. A 250 MB video uploads through the Cloudflare tunnel, which rejects any body over 100 MB today. A dropped connection resumes from the last chunk.

Verification:

- [x] **Unit.** `tests/test_upload_chunks.py` sends `init`, 3 chunks, and `complete` for a 20 MB file. One `assets` row exists and the bytes in `original/` match the source. A replayed chunk returns 200 and changes nothing. A chunk at a wrong offset returns 409 and leaves `original/` and `assets` untouched. `node --test tests/js/uploader.test.mjs` covers the retry and the 3-file cap.
- [ ] **Live.** Through the tunnel at `kleephotography.com`, upload a 250 MB MP4 to a draft gallery. Pass when no request body in the browser network panel exceeds 10 MB and the asset reaches `ready`. Cut the network for 10 seconds mid-file. Pass when only the failed chunk is sent again. Delete the draft gallery after.
- [ ] **Perf.** The metric is upload throughput in MB per second. The probe is the live upload above, timed from drop to `ready`. Measure the baseline first, with the legacy uploader on `main` and a 90 MB file, the largest that passes the tunnel. The box fails when chunked throughput is below 80% of the baseline.

## PR-3 · Per-gallery download rules and paid-invoice originals

Slice S1.2. Lane red, because it adds a migration and gates delivery on invoice state. Wave 1. Status `planned`. Review-gated.

- [ ] Depends on PR-1 for `app/public/downloads.py` and `app/admin/galleries.py`, and on PR-2 for `templates/admin/gallery.html`.
- [ ] Edits `migrations/NNN_gallery_download_controls.sql` (new), `app/admin/galleries.py`, `app/public/downloads.py`, `app/public/media.py`, `templates/admin/gallery.html`, `templates/public/gallery.html`, and `tests/test_download_controls.py` (new).
- [ ] Builds per-gallery download rules.
	- New `galleries` columns are `download_mode` (`originals`, `web_only`, or `disabled`, default `originals`), `download_limit`, `download_pin`, and `require_paid_invoice` (default 0).
	- One helper, `downloads.can_download(gallery, visitor, variant)`, decides for every `/g/{slug}/download/*` route and for `/media/{slug}/original/*`.
	- With `require_paid_invoice` set and a linked project, the helper reads the balance through `pay.next_payment`. It does not edit `app/public/pay.py`.
	- While a balance is open, the client can browse, favorite, and proof, and sees a link to `/i/{invoice_slug}`. Originals unlock when the Stripe webhook marks the invoice paid, with no manual step.
- [ ] The result you see. A proofing gallery set to `disabled` shows no download buttons. A paid-gated gallery serves originals as soon as the invoice is paid.

Verification:

- [ ] **Unit.** With `disabled`, every `/download/*` route and the original route return 403. A gated gallery returns 403 on `/download/zip` and the original route until the test pays the invoice through the webhook handler, then returns 200. The column defaults leave every existing gallery unchanged.
- [ ] **Live.** On a local instance in Stripe test mode, link a gallery to a project with an open invoice and set `require_paid_invoice`. Pass when the client sees the pay link and `/g/{slug}/download/zip` returns 403, then returns 200 on the first request after the test checkout completes.
- [ ] **Perf.** The metric is p95 server time of `GET /media/{slug}/original/{id}`. The probe is 200 sequential `TestClient` requests on a 500-asset gallery. Measure the baseline first, on `main`. The box fails when p95 rises more than 2 ms over the baseline.

## PR-4 · Refunds, disputes, and Stripe fees in the ledger

Slice S3.1. Lane red, because it changes the Stripe webhook and adds a migration. Wave 1. Status `planned`.

- [ ] Depends on PR-1 for `app/admin/common.py`, `app/admin/financials.py`, and `app/admin/reports.py`.
- [ ] Edits `migrations/NNN_payment_adjustments.sql` (new), `app/public/pay.py`, `app/admin/common.py`, `app/admin/financials.py`, `app/admin/reports.py`, `app/admin/home_context.py`, and `tests/test_pay_integration.py`.
- [ ] Builds net collected cash.
	- A `payment_adjustments` table holds refunds and disputes, with `stripe_event_id UNIQUE`, `kind` (`refund`, `dispute`, or `dispute_won`), `amount_cents`, and `created_at`. It keys both payment tables, because PR-1 counts booking payments as collected cash.
	- `payments` and `booking_payments` gain `stripe_fee_cents`.
	- The webhook handles `charge.refunded` (full or partial) and `charge.dispute.created` once per event. It writes `audit_log` and sends a Telegram alert. An invoice whose net paid reaches 0 becomes `refunded`.
	- The read owner in `app/admin/common.py` subtracts adjustments, so every surface PR-1 unified shows net cash. Home's 7-day delta and Client P&L move onto the read owner. Client P&L shows gross, Stripe fee, and net.
- [ ] The result you see. A $100 refund on a $500 payment shows $400 collected on Financials, Reports, Home, and both CSV files.

Verification:

- [ ] **Unit.** A $100 partial refund on a $500 payment makes `collected_in_range` return 40000 cents and leaves the `payments` row unchanged. A repeated `charge.refunded` event returns `{"ok": true, "duplicate": true}` and deducts nothing a second time. A refund on a booking payment lowers the same totals.
- [ ] **Live.** In Stripe test mode, pay a $500 test invoice, then refund $100 from the Stripe dashboard. Pass when `/admin/financials` shows $400 collected and the ledger shows the refund on the studio-clock date.
- [ ] **Perf.** The metric is p95 server time of `GET /admin/financials?range=ytd`. The probe is the PR-1 probe with 500 adjustment rows added. Measure the baseline first, on `main` after PR-1 merges. The box fails when p95 rises more than 20%.

## PR-5 · Proposal to deposit in one flow, and the workspace opens the gallery

Slice S2.2. Lane red, because it changes what a client signs and sets a client session cookie. Wave 2. Status `planned`. Review-gated.

- [ ] Depends on nothing. Branch from `main` today.
- [ ] Edits `app/public/docs.py`, `app/public/workspace.py`, `app/admin/contracts.py`, `templates/public/proposal.html`, `templates/public/contract.html`, and `tests/test_client_flow.py` (new). PR-5 uses the visitor-cookie helpers that `app/security.py` already has and does not edit that file.
- [ ] Builds one client path.
	- After a client accepts a proposal, the page offers "Continue to agreement" when the project has a sent or viewed contract. When only an unpaid invoice exists, it offers "Continue to deposit". Contract sign leads to the deposit invoice the same way.
	- `POST /w/{slug}/open-gallery` checks the workspace cookie and a linked, published gallery. It sets the gallery visitor cookie and redirects 303 to `/g/{gallery_slug}` with no second PIN.
	- The standalone `/p`, `/c`, `/i`, and `/g` routes and their PIN gates do not change.
	- `app/admin/contracts.py:104` reads `studio._today()` instead of `date.today()`, so the date on a generated contract follows the studio clock. PR-1 left this line because the file is red-light.
- [ ] The result you see. A client goes from proposal accept to Stripe Checkout in 3 clicks. An unlocked workspace opens its gallery with no PIN prompt.

Verification:

- [ ] **Unit.** A test pins `studio._today` and asserts the generated contract carries that date. `open-gallery` returns 404 for an unlinked or unpublished gallery. A request with no workspace cookie returns 403 and sets no cookie.
- [ ] **Live.** Run a Playwright journey from `tests/browser/` against a local instance in Stripe test mode. Pass when proposal accept reaches the Checkout redirect in 3 clicks with no dead end, and the workspace gallery link opens the gallery with no PIN page.
- [ ] **Perf.** The metric is p95 server time of the proposal accept POST. The probe is 50 `TestClient` requests. Measure the baseline first, on `main`. The box fails when p95 rises more than 10 ms, since accept now looks up the next document.

## PR-6 · Drag reorder and Lightroom filename copy

Slice S1.3. Lane green. Wave 2. Status `planned`. Review-gated.

- [ ] Depends on PR-3 for `app/admin/galleries.py`, `templates/admin/gallery.html`, and `templates/public/gallery.html`.
- [ ] Edits `app/admin/galleries.py`, `app/admin/activity.py`, `app/public/gallery.py`, `templates/admin/gallery.html`, `templates/admin/activity.html`, `templates/public/gallery.html`, `static/behaviors.js`, `static/screening-admin.css`, and `tests/test_bench_order.py` (new).
- [ ] Builds faster curation.
	- `POST /admin/galleries/{id}/sections/{section_id}/order` takes the ordered asset ids as a JSON array. It writes every position in one `db.tx()`, with no page reload.
	- The proofing rail and the Activity page get "Copy Lightroom stems" beside the existing `favorites.txt`. It copies names such as `KLEE_0142, KLEE_0188`, with extensions stripped, comma separated, and optionally filtered to one visitor.
	- When a client meets every section `proof_target`, a "Submit selections" button writes an audit event, emails Kevin the stems, and shows the client a receipt.
- [ ] The result you see. Dragging frame 12 to slot 1 is one request and survives a reload. Kevin pastes one string into the Lightroom filter.

Verification:

- [ ] **Unit.** The order route with a reversed id list stores reversed positions in one request. An id from another gallery returns 400 and changes nothing. The stems for `KLEE_0142.jpg` and `KLEE_0188.HEIC` are `KLEE_0142, KLEE_0188`.
- [ ] **Live.** On a local instance with a 200-photo gallery, drag frame 12 to slot 1. Pass when the network panel shows one request and the order survives a reload. Paste the copied stems into the Lightroom Classic library filter. Pass when it selects the favorited frames and no others.
- [ ] **Perf.** The metric is p95 server time of the order POST for a 500-asset section. The probe is 20 `TestClient` requests. Measure the baseline first, on `main`, as the p95 of one single-slot move. The box fails when the full reorder p95 is more than 3 times the baseline.

## PR-7 · HTML email and PDF invoices, receipts, and contracts

Slice S2.1. Lane red, because it edits `app/public/pay.py` and renders signed contracts. Wave 2. Status `planned`. Review-gated.

- [ ] Depends on PR-4 for `app/public/pay.py` and on PR-5 for `app/public/docs.py`.
- [ ] Edits `app/mailer.py`, `app/pdf.py` (new), `templates/emails/` (new), `app/public/docs.py`, `app/public/pay.py`, `requirements.txt`, `requirements.lock`, `tests/test_mailer_html.py` (new), and `tests/test_doc_pdfs.py` (new).
- [ ] Builds branded client documents.
	- `mailer.send()` takes an optional `html_body` and `attachments`. Plain text stays the fallback part.
	- The gallery delivery email shows the cover, title, expiry date, PIN, and one button.
	- `GET /i/{slug}/pdf`, `GET /i/{slug}/receipt.pdf`, and `GET /c/{slug}/pdf` sit behind the same gates as their HTML pages.
	- A signed contract PDF prints the body, signer name, IP, timestamp, countersignature, and `body_sha256`.
- [ ] The result you see. A commercial client forwards a PDF invoice to their accounts payable team.

Verification:

- [ ] **Unit.** A sent message parses as `multipart/alternative` with a `text/plain` part and a `text/html` part. A PDF request that fails the document's gate returns the same status as its HTML page. The contract PDF text contains the stored `body_sha256`.
- [ ] **Live.** From a local instance, send a delivery email to a Gmail inbox and an Outlook inbox. Pass when both show the cover and the button, and the plain-text view still has the link. Open the three PDFs. Pass when each opens and the contract hash matches the stored value.
- [ ] **Perf.** The metric is p95 server time of `GET /i/{slug}/pdf` for a 20-line invoice. The probe is 50 `TestClient` requests. Measure the baseline first, as the p95 of the HTML invoice page on `main`. The box fails when the PDF p95 exceeds 1 second.

## PR-8 · Viewer zoom, favorites filter, and paged tiles

Slice S2.3. Lane green. Wave 2. Status `planned`. Review-gated.

- [ ] Depends on PR-6 for `app/public/gallery.py`, `templates/public/gallery.html`, and `static/behaviors.js`.
- [ ] Edits `static/lightbox.js`, `static/behaviors.js`, `app/public/gallery.py`, `templates/public/gallery.html`, `static/screening.css`, and `tests/js/lightbox-zoom.test.mjs` (new).
- [ ] Builds a viewer for large shoots.
	- The lightbox zooms from 1x to 2x on click, with drag to pan on desktop and pinch to zoom on touch.
	- On phones, the notes drawer is a bottom sheet instead of the fixed 340 px sidebar.
	- The client toolbar gets "All" and "Favorites only (N)". The filter reads data attributes already on the tiles and runs no new query.
	- A favorite toggle returns the ordered favorite ids in a small JSON payload instead of the `_takes_oob()` HTML list. `static/lightbox.js` renumbers the circled takes locally.
	- A gallery with more than 100 assets loads 80 tiles at a time with `hx-trigger="revealed"`.
- [ ] The result you see. A client zooms into a plate on a phone. A 500-frame gallery opens with 80 tiles and loads more as the client scrolls.

Verification:

- [ ] **Unit.** Node tests in `tests/js/` cover zoom state, the favorites filter, and renumbering from the id list. A Python test asserts the toggle response is under 1 KB with 5 favorites and with 300.
- [ ] **Live.** Open a 300-photo gallery on a local instance in iOS Safari and in desktop Chrome. Pass when pinch zoom works, the filter shows only favorites, and favoriting frame 200 renumbers the takes with no full reload.
- [ ] **Perf.** The metric is the byte size of the favorite toggle response with 300 favorites. The probe is one `TestClient` toggle. Measure the baseline first, on `main`, where the response grows with each favorite. The box fails at 1 KB or more.

## PR-9 · Retire the legacy CSS stack

Slice S4.1. Lane green. Wave 3. Status `planned`. Review-gated, because it removes the `MISE_SCREENING_ROOM=false` kill switch that `AGENTS.md` and `ops/CSS-DUAL-STACK.md` describe. Both files change in this PR, and Kevin approves the removal.

- [ ] Depends on PR-8 for `static/screening.css`, and through PR-8 on every earlier PR that edits a template.
- [ ] Edits `static/mise.css`, `static/mise-site.css`, `static/mise-admin.css`, `static/screening.css`, `static/screening-admin.css`, `static/screening-room-tokens.css`, `templates/base.html`, `ops/CSS-DUAL-STACK.md`, and `AGENTS.md`. Deletes `scripts/css_split_build.py`, `scripts/css_split_lib.py`, and `scripts/css_split_measure.py`.
- [ ] Builds three sheets for tokens, public pages, and admin pages, loaded by plain `<link>` tags with no `@import` chain. `.cream-theme` stays as a token override for money documents and print.
- [ ] The result you see. Public pages load one less render-blocking stylesheet and look the same.

Verification:

- [ ] **Unit.** Every markup hook that tests pin (`client-pay-btn`, `lb-*`, `play-badge`, `sp-door`, `cream-theme`, and nav `is-active`) still matches a rule in the new sheets. The full smoke gate passes.
- [ ] **Live.** Run `scripts/ui-shots.sh` on `main` and on the branch. Pass when the screenshot diff across public, client, and admin pages shows no change that Kevin did not approve.
- [ ] **Perf.** The metric is CSS bytes and render-blocking CSS requests on `/`, with the cache disabled. The probe is the browser network panel. Measure the baseline first, on `main`. The box fails when CSS bytes drop less than 35% or any `@import` remains.

## PR-10 · Sales tax, discounts, and installment schedules

Slice S3.2. Lane red, because it changes invoice math and adds a migration. Wave 4. Status `planned`.

- [ ] Depends on PR-7 for `app/public/pay.py`, and through PR-7 on PR-4 for `app/admin/financials.py`.
- [ ] Edits `migrations/NNN_invoice_tax_and_schedules.sql` (new), `app/admin/invoices.py`, `app/public/pay.py`, `app/admin/financials.py`, `templates/admin/invoice.html`, `templates/public/invoice.html`, and `tests/test_invoice_tax.py` (new).
- [ ] Builds real invoice totals.
	- Invoices gain `subtotal_cents`, `discount_cents`, `tax_rate_bps`, and `tax_cents`. A `tax_rate_bps` of 700 means 7.00%.
	- `total_cents` is `subtotal_cents - discount_cents + tax_cents` in integer cents, with half-up rounding.
	- An optional `invoice_installments` table holds `invoice_id`, `seq`, `label`, `amount_cents`, `due_date`, and `paid_at`. An invoice with no installment rows keeps today's deposit and balance split, so no stored invoice is rewritten.
	- `income.csv` fills `sales_tax_usd` from the stored `tax_cents`.
- [ ] The result you see. A taxable invoice shows its tax line, charges the exact total in Checkout, and appears in `income.csv` with its tax.

Verification:

- [ ] **Unit.** An invoice with `tax_rate_bps=0` renders and pays as it does on `main`. A taxable invoice's Checkout `unit_amount` equals its stored `total_cents`. A tax of half a cent rounds up.
- [ ] **Live.** In Stripe test mode, send a taxable invoice with 3 installments and pay the first one. Pass when the Checkout amount equals the first installment and `income.csv` shows the invoice's tax.
- [ ] **Perf.** The metric is p95 server time of `GET /i/{slug}` and of the Checkout create POST. The probe is 50 `TestClient` requests each. Measure the baseline first, on `main`. The box fails when either p95 rises more than 20%.

## PR-11 · Domain packages and Pyright in CI

Slice S4.2. Lane red, because it moves invoice and revenue math and derives proposal presets from the service catalog. Wave 4. Status `planned`.

- [ ] Depends on PR-8 for `app/public/gallery.py` and on PR-10 for the invoice math. Through them, it depends on every earlier PR that edits a module it splits.
- [ ] Edits `app/delivery/` (new), `app/billing/` (new), `app/admin/galleries.py`, `app/admin/studio.py`, `app/admin/common.py`, `app/admin/invoices.py`, `app/admin/proposals.py`, `app/public/gallery.py`, `app/public/site_catalog.py`, `pyproject.toml`, `pyrightconfig.json` (new), `requirements-dev.txt`, `requirements-dev.lock`, and `.github/workflows/ci.yml`.
- [ ] Builds domain packages.
	- Pure rules and transactional commands move out of `app/admin/galleries.py` and `app/admin/studio.py`, at 1,037 lines each, into `app/delivery/` and `app/billing/`. The layout follows `app/sales/rules.py` and `app/sales/commands.py`.
	- Proposal presets in `app/admin/proposals.py` read the one service catalog in `app/public/site_catalog.py`.
	- Pyright runs in CI. It is strict on `app/sales/`, `app/billing/`, and `app/delivery/`, and basic elsewhere. The step reports without failing until `main` has zero errors, then it blocks.
- [ ] The result you see. No route file in `app/admin/` or `app/public/` is over 600 lines. A price change on `/services` changes the matching proposal preset.

Verification:

- [ ] **Unit.** The full suite passes, and the only test edits are import paths. Proposal presets read the catalog object, so no test has to mirror prices between two files.
- [ ] **Live.** On a local instance, walk the gallery, studio, invoice, and proposal pages. Pass when every page renders and `wc -l` reports under 600 lines for each route file in `app/admin/` and `app/public/`.
- [ ] **Perf.** The metric is app import time and p95 server time of `GET /admin`. The probes are `python -X importtime -c "import app.main"` and 50 `TestClient` requests. Measure the baseline first, on `main`. The box fails when either rises more than 10%.

## PR-12 · Standalone media worker and keyed lockout table

Slice S4.3. Lane red, because it edits `app/security.py`, adds a migration, and adds a systemd unit. Wave 4. Status `planned`.

- [ ] Depends on PR-5 for `app/public/workspace.py` and on PR-11 for the module moves.
- [ ] Edits `app/worker.py` (new), `ops/mise-worker.service` (new), `app/jobs.py`, `app/main.py`, `migrations/NNN_auth_attempts_scope.sql` (new), `app/security.py`, `app/public/portal.py`, `app/public/workspace.py`, and `ops/DEPLOY.md`.
- [ ] Builds a separate worker and an explicit lockout key.
	- `MISE_EMBEDDED_WORKER=false` stops the web process from running jobs. `mise-worker.service` runs the same `app/jobs.py` executor under systemd `Nice=` and `CPUQuota=` limits.
	- A `leased_at` heartbeat returns a crashed worker's running jobs to the queue after a timeout.
	- Lockout attempts key on `(scope, target_id)`. This replaces the magic `gallery_id` values in `pin_attempts`, which are -2 to -4 for inquiry buckets in `app/security.py`, `PIN_OFFSET = -1_000_000` in `app/public/portal.py`, and `PIN_OFFSET = 2_000_000` in `app/public/workspace.py`.
- [ ] The result you see. A 4K transcode batch no longer slows client galleries.

Verification:

- [ ] **Unit.** A job leased by a dead worker returns to `queued` after the timeout and runs once. The PIN, inquiry, portal, and workspace lockout tests pass on the new key. `rg -n "PIN_OFFSET|INQUIRY_BUCKET_" app` finds no match.
- [ ] **Live.** On a staging host, run the worker unit beside the web process and queue a 4K transcode batch. Pass when gallery pages respond while the batch runs and every job finishes.
- [ ] **Perf.** The metric is p95 time to first byte of a client gallery page during a 4K transcode batch. The probe is 200 requests with `curl -w '%{time_starttransfer}'` while the batch runs. Measure the baseline first, on `main` with the embedded worker. The box fails when p95 is over 50 ms or is not lower than the baseline.

## Departures from the review

The review proposed these points. This file changes them for the reason given.

- The review adds `app/clock.py`. This file keeps `studio._today()` as the one clock, because `AGENTS.md` already names it as the one financial clock and every existing test pins it there. A second module would be a second name for one clock.
- The review lists `app/digest.py` under S0.1. The digest already sums `payments` and `booking_payments` over local week bounds converted to UTC, so PR-1 leaves it alone.
- The review lists `app/admin/contracts.py:104` under S0.1. The file is red-light under `AGENTS.md`, so its `date.today()` moves in PR-5.
- The review marks S2.1 green. It edits `app/public/pay.py` and renders signed contracts, so PR-7 is red.
- The review marks S4.2 green. It moves invoice math and derives proposal presets, so PR-11 is red.
- The review numbers migrations `089` to `092`. This file reserves no number. See the [migration rule](#migration-rule).
- The review puts the S0.2 tests in `tests/test_zip_cache.py`. They live in `tests/test_public_security.py`, beside the existing favorites disk-floor test.
- The review keys `payment_adjustments` on `payment_id` alone. PR-4 keys both payment tables, because PR-1 counts booking payments as collected cash.
- The review names `/admin/financials/export.csv` for S3.2. The route is `/admin/financials/income.csv`.
- The review lists `app/public/gallery.py` under S2.2. The workspace route sets the cookie from `app/public/workspace.py`, so PR-5 stays off the gallery chain and branches from `main` today.
- The review lists a magic `gallery_id` value of 0 for S4.3. The code has no such value. The values are the three listed under PR-12.
- PR-2 also edits `static/screening.css`. The split test requires the admin sheet's tail to be the end of that file, so the drop-zone rules are repeated in both.
