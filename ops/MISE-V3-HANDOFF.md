# Mise v3 handoff

## Paste into the next coding session

> Continue Mise v3. Read `AGENTS.md`, `ops/MISE-V3.md`, this handoff, then the relevant existing spec. Fetch `origin main`, inspect local changes and check linked PR heads, reviews and merge status. Reuse open branches for fixes. Do not recreate a merged feature or assume that a PR shipped. Pick the first eligible unfinished packet, reproduce the stated failure on scratch data, implement the smallest complete change, and run the gates below. Record evidence, next step and remaining risks in the PR before moving on. No merges, deploys, production tests, customer contact or spending. If a required human decision is pending, work on the next independent packet.

The repo is the handoff. No chat history, model-specific plugin, local absolute path or existing test database should be required. If this file isn't on main yet, read it and `MISE-V3.md` from `cursor/mise-v3-playbook-70de`.

```sh
git fetch origin main cursor/mise-v3-playbook-70de
git show origin/cursor/mise-v3-playbook-70de:ops/MISE-V3-HANDOFF.md
git show origin/cursor/mise-v3-playbook-70de:ops/MISE-V3.md
```

## Checkpoint

This is a dated snapshot, not a merge queue. Refresh against GitHub first. Starting base `e43839d`, 2026-12-18.

| Packet | Start here | Evidence still needed |
| --- | --- | --- |
| F1 | [Reporting and ZIPs](https://github.com/Ayyitskevin/kleephotography/pull/177) | Reconcile receipt sources and time boundaries, measure p95, review before merge. |
| F2 | [Chunked uploads](https://github.com/Ayyitskevin/kleephotography/pull/178) · `6253264` | Server retry, offset, digest and cleanup implemented. Confirm green CodeQL on the guarded path. Browser resume is F3. |
| T1 | [Inquiry conversion](https://github.com/Ayyitskevin/kleephotography/pull/184) · `5e22231` | `app/sales/inquiries.py` owns client/project/draft, receipt and job. Review 409s for ambiguous retries, manual pricing and non-destructive undo. |
| T2 | [Balance display](https://github.com/Ayyitskevin/kleephotography/pull/183) · `4b5f335` | Read-only `app/invoice_balance.py`, Workspace and Home. Review requested vs received deposits. Missing historical receipts are not inferred from status. No change to checkout. |
| T3 | `studio_context._ctx_proofing` and `galleries.dashboard` | Test two different reviewers across two sections. Check reminders separately before changing recipients. |

### Evidence at this checkpoint

- **F2**: `9917b50` passed 508 unit, 1,391 integration, 188 smoke and 69 Node tests. Chromium sent a generated, padded 250 MiB MP4 over loopback in 32 successful PUTs (31 × 8 MiB and 2 MiB); the completed original's SHA-256 matched. Worker dispatch was off. The focused tests simulated disk and dispatch faults. CodeQL flagged the original path on this revision; `6253264` applies `path_within`. Check the PR for the rerun. No live tunnel verification.
- **T1**: 508 unit, 1,388 integration, 188 smoke and 66 Node tests. `tests/test_inquiry_conversion.py` races requests on scratch SQLite, intercepts dispatch and injects staging failures. A first full run hit the test client's shared login limit; isolating the test address resolved it.
- **T2**: 508 unit, 1,387 integration, 188 smoke and 66 Node tests. Checked sent, deposit-paid and settled cards at 390 and 1280 pixels in Chromium using locally rendered TestClient HTML and intercepted static resources. The workspace test DB is isolated so seeded invoices cannot crowd out Home's date-boundary fixture.

The listed local runs passed Ruff lint and format, with no skipped cases. Tests use synthetic data and simulated external services. No production verification, migration, provider activation, live messages or charges. Review each branch separately, then rerun on the combined tree after merging: F1 and T2 both touch admin financial reads.

## Restart order and reproduced gaps

1. **F1, fix the seven-day total on the existing reporting branch.** On `1b0849c`, seed an invoice receipt of $25 and a booking receipt of $50 with the helpers in `tests/test_collected_revenue.py`. Give both a timestamp one hour ago. `home_context._ctx_kpi()['collected_7d_cents']` returned 2500, not 7500. Extend the receipt projection in `app/admin/common.py` to cover this read. Preserve the rolling elapsed-time window. Test an out-of-window row and equal amounts from different sources. Check the digest, reports, exports and p95 before sign-off.
2. **T4 after F1, separate calendar review.** The same two receipts at 10:30 pm EDT on July 31, 2026 appeared in **August**, leaving July empty, with a UTC host and `MISE_TIMEZONE=America/New_York`. The `new_york` fixture changes the process timezone too, hiding the discrepancy. Test a UTC host without changing it to the business zone. `studio._today()` still calls `date.today()`; the monthly and date-range queries still use SQLite `localtime`. Do not claim the calendar problem fixed by the receipt union.
3. **T3 can start on main while finance awaits review.** On `e43839d`, use the setup in `tests/smoke/test_04_gallery_admin.py::test_studio_proofing_waiting`. Create two sections with targets 6 and 4. Visitor A selects all six in the first, B all four in the second. `_proof_status_for_visitor` reports 4 and 6 remaining respectively, but `_ctx_proofing()` returned `[]`. Expect one waiting chapter and four remaining. Only when A also picks the other four should the gallery leave the queue.

   Group by gallery, visitor and section. Include missing chapters as zero, cap at each target and rank reviewers by total capped picks, breaking ties by visitor ID. Keep gallery IDs distinct even when two galleries share a project. Reuse the result for `studio_context._ctx_proofing`, `galleries.dashboard` (`n_proof_pending`) and `gallery_detail` (`section_picks`). Do not overwrite popularity counts or treat favorites as approval. `gallery_reminders._due_proofing` also pools visitors; review delivery policy separately before changing real notification behavior.
4. **F3 after F2.** `static/uploader.js` still creates a queue per drop and retries PUT only. `GET /admin/galleries/{gallery_id}/uploads/{upload_id}` returns `{received,complete,chunk_bytes,sha256}`. The digest covers the whole stored prefix, so query it on recovery, not every chunk. Verify that prefix incrementally before resuming at `received`; use `X-Chunk-SHA256` for new chunks. A completed session needs no new init. A 404 after expiry is not evidence of a failed commit: offer a gallery check before restarting. Persist no file bytes. Add disconnect, reload and lost-response tests before claiming browser resume.

No other v3 packet is assumed complete. Independent options while waiting: C1 history, W1 specialty forms, P1 mobile shoot view or B4 renewal queue. Keep sales S3–S7 separate. Don't start a dependent migration on a speculative parent.

## Local checks

Run commands at the repo root, with Python 3.12+, ffmpeg/ffprobe and Node. Use the lock, not a global Python install. For linked worktrees, activate a shared venv by its absolute path and run `python -m pytest` from the worktree under test.

```sh
git fetch origin main
git status -sb
git log -1 --oneline origin/main
git diff --stat origin/main...HEAD
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
python -m pytest tests/ --ignore=tests/smoke -q -m unit
python -m pytest tests/ --ignore=tests/smoke -q -m integration
MISE_DATA_DIR=$(mktemp -d) MISE_SECRET_KEY=test MISE_ADMIN_PASSWORD=pw \
  python -m pytest tests/ -q -m smoke
ruff check . && ruff format --check .
node --test tests/js/*.test.mjs tests/js/*.test.cjs
git diff --check origin/main...HEAD
```

Leave `MISE_TEST_DATA_DIR` unset. Use the existing `tests/browser` loopback fixture only: `npm ci`, `npx playwright install chromium`, `npm test` in that directory. The fixture expects `.venv` in the repo root. Add the missing journey when the new UI isn't covered. For migrations also run `python scripts/check-migration-numbering.py`. Record skipped, simulated and unrun checks, especially provider and tunnel checks.

## End each session with a resumable record

Use this shape in each PR. Update this index at milestones on the plan branch or after it merges. Preserve prior evidence; link to newer runs rather than overwriting a failure as a pass.

```text
ID / base SHA / branch / PR / tested SHA:
Changed behavior and owning files:
Reproduction before → result after:
Automated gates, counts, mocks and skipped checks:
Browser or operational evidence and outstanding checks:
Human decision, rollback constraints and next eligible ID:
```
