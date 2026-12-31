# Mise v3 handoff

## Grok continuation prompt — paste into the next coding session

> Continue Mise v3.1. Read `AGENTS.md`, `ops/MISE-V3.md`, `ops/MISE-V3.1.md`, this handoff, then the relevant existing spec. Fetch `origin main`, inspect local changes and check linked PR heads, reviews and merge status. Reuse open branches for fixes. Do not recreate a merged feature or assume that a PR shipped. Pick the first eligible unfinished packet in v3.1 order, reproduce the stated failure on scratch data, implement the smallest complete change, and run the gates below. Record evidence, next step and remaining risks in the PR before moving on. No merges, deploys, production tests, customer contact or spending. If a required human decision is pending, work on the next independent packet.

The repo is the handoff. No chat history, model-specific plugin, local absolute path or existing test database should be required. If this file isn't on main yet, read it and `MISE-V3.md` from `cursor/mise-v3-playbook-70de`.

```sh
git fetch origin main cursor/mise-v3-playbook-70de
git show origin/cursor/mise-v3-playbook-70de:ops/MISE-V3-HANDOFF.md
git show origin/cursor/mise-v3-playbook-70de:ops/MISE-V3.md
git show origin/cursor/mise-v3-playbook-70de:ops/MISE-V3.1.md
```

## Checkpoint

This is a dated snapshot, not a merge queue. Refresh against GitHub first. `main` is `ca5b78c` as of 2026-12-22. [#185](https://github.com/Ayyitskevin/kleephotography/pull/185) and [#178](https://github.com/Ayyitskevin/kleephotography/pull/178) are merged. Main now saves a public inquiry and its jobs together in `app/intake.py`, and gallery uploads can arrive in 8 MiB chunks. Do not copy the old lockfile into a feature branch. Refresh a branch by merging `main`.

| Packet | Start here | Evidence still needed |
| --- | --- | --- |
| F1 | [Reporting and ZIPs](https://github.com/Ayyitskevin/kleephotography/pull/177) · `fb9bb8a` | Merged with `main`. Receipt sources reconciled. Review the accounting output and host timezone assumption. T4 remains separate. |
| F2 | [Chunked uploads](https://github.com/Ayyitskevin/kleephotography/pull/178) · merged `ca5b78c` | Kevin merged this. Browser resume is F3. |
| T1 | [Inquiry conversion](https://github.com/Ayyitskevin/kleephotography/pull/184) · `5e22231` | `app/sales/inquiries.py` owns client/project/draft, receipt and job. Review 409s for ambiguous retries, manual pricing and non-destructive undo. |
| T2 | [Balance display](https://github.com/Ayyitskevin/kleephotography/pull/183) · `4b5f335` | Read-only `app/invoice_balance.py`, Workspace and Home. Review requested vs received deposits. Missing historical receipts are not inferred from status. No change to checkout. |
| T3 | [Reviewer progress](https://github.com/Ayyitskevin/kleephotography/commit/d4e69b504d900dac7451c7ace799fb3a66e2dcaa) · `cursor/proof-reviewer-70de` | Studio queue, gallery cards and section counts use one reviewer. Keep reminder policy separate. |

### Evidence at this checkpoint

- **F1**: On `1b0849c`, a $25 invoice and $50 booking one hour ago gave $25 on Home. The fix displays $75. `tests/test_collected_revenue.py` covers identical offline and booking receipts, out-of-window cash, prior period, exports and both DST transitions. Reports initially exceeded the 20% p95 budget; converting the two bounds instead of every row brought it back within budget. See the PR for measurements.
- **F2**: `6253264` passed 508 unit, 1,391 integration, 188 smoke and 69 Node tests. Chromium sent a generated, padded 250 MiB MP4 over loopback in 32 successful PUTs (31 × 8 MiB and 2 MiB); the completed original's SHA-256 matched. Worker dispatch was off. The focused tests simulated disk and dispatch faults. CodeQL flagged the original path on `9917b50`; `6253264` applies `path_within`. No live tunnel verification.
- **T1**: 508 unit, 1,388 integration, 188 smoke and 66 Node tests. `tests/test_inquiry_conversion.py` races requests on scratch SQLite, intercepts dispatch and injects staging failures. A first full run hit the test client's shared login limit; isolating the test address resolved it.
- **T2**: 508 unit, 1,387 integration, 188 smoke and 66 Node tests. Checked sent, deposit-paid and settled cards at 390 and 1280 pixels in Chromium using locally rendered TestClient HTML and intercepted static resources. The workspace test DB is isolated so seeded invoices cannot crowd out Home's date-boundary fixture.
- **T3**: Previously, visitors selecting six and four frames in separate chapters made the gallery disappear from the waiting list. `tests/test_proof_reviewers.py` now expects four picks remaining. `app/admin/proofing.py` ranks capped totals, breaks ties by visitor ID and preserves sibling gallery links. Counts and `favorites.txt` still include everyone's favorites. `gallery_reminders._due_proofing` still pools visitors; changing which clients receive messages requires separate review.

The listed local runs passed Ruff lint and format, with no skipped cases. Tests use synthetic data and simulated external services. No production verification, migration, provider activation, live messages or charges. Review each branch separately, then rerun on the combined tree after merging: F1 and T2 both touch admin financial reads.

## v3.1 packets opened 2026-12-18

These branches started from `e43839d`. None are merged. #185 is on main. Branches that have not merged `main` still carry the old lockfile until they do. Local gates are the evidence. Do not copy the lockfile into these branches.

| Packet | PR | Tested SHA | What landed |
| --- | --- | --- | --- |
| T5a | [#188](https://github.com/Ayyitskevin/kleephotography/pull/188) | `bedbf41` | Confirmed bookings are scheduling rows. Issued invoices are labeled as invoices. An empty published gallery is Published. Revenue SQL is unchanged. Full local gates, then two extra assertions in `tests/test_metric_labels.py`. |
| T6a | [#189](https://github.com/Ayyitskevin/kleephotography/pull/189) | `1b4852e` | Read-only `/admin/integrity`. No repair. Full local gates. |
| W4 + W5a | [#190](https://github.com/Ayyitskevin/kleephotography/pull/190) | `31b2f87` | Specialty frame, or none. Reserve-a-shoot omits the gallery title. Delivery questions pass the public slug. Full local gates. Goldens were not regenerated. |
| D3 first slice | [#191](https://github.com/Ayyitskevin/kleephotography/pull/191) | `f1aadb9` | Adding a take does not resend earlier numbers. Removal still renumbers later takes. Full local gates. Gallery paging is not done. |
| C4a | [#192](https://github.com/Ayyitskevin/kleephotography/pull/192) | `5c6be34` | Only an outbound message is a reply. Owner mail, a draft, and a conversion say no reply recorded. Integration failed once on the Home column pin, then that test passed. Unit, smoke, Node, and the rest of that integration run passed. |
| T7 table | [#193](https://github.com/Ayyitskevin/kleephotography/pull/193) | `4ea4cef` | Merged with `main`. `migrations/089_intake_receipts.sql` only. Contact does not write it. Full local gates. |
| T7 activation | [#195](https://github.com/Ayyitskevin/kleephotography/pull/195) | `55bada8` | Stacked on #193. Contact writes the receipt. Exact replay returns the stored success. A changed payload is a conflict. A post with no key still creates one inquiry. Full local gates. |

The six commits apply together on `e43839d` with no conflicts. That uncommitted tree passed ruff, 508 unit, 1,391 integration, 188 smoke, and 66 Node tests. It was not committed.

## Restart order and reproduced gaps

1. **T7 activation is in review on #195.** Merge #193 first. Custom forms, prints, and reactivation are still T7b.
2. **T4 after F1, separate calendar review.** Do not start it on main. Two receipts at 10:30 pm EDT on July 31, 2026 appeared in **August**, leaving July empty, with a UTC host and `MISE_TIMEZONE=America/New_York`. The `new_york` fixture changes the process timezone too, hiding the discrepancy. Test a UTC host without changing it to the business zone. `studio._today()` and `common.utc_bounds()` still use the host zone; monthly grouping and ledger display use SQLite `localtime`. Change all four together, and include F1's bound conversion so this does not redo that work. Keep the 168-hour metric in UTC.
3. **T5b after T4, T1, and T6.** Drill-downs and cohorts. Do not start them on the T5a branch.
4. **T6b is a human decision** on primary versus additional galleries before any writer changes.
5. **C4b needs a business-hours decision** before any "overdue" label.
6. **D3 paging** can follow #191. Cap a gallery page at 80 tiles only after measuring the three sizes again.
7. **F3 is now eligible.** F2 is on `main`. `static/uploader.js` still creates a queue per drop and retries PUT only. `GET /admin/galleries/{gallery_id}/uploads/{upload_id}` returns `{received,complete,chunk_bytes,sha256}`. The digest covers the whole stored prefix, so query it on recovery, not every chunk. Verify that prefix incrementally before resuming at `received`; use `X-Chunk-SHA256` for new chunks. A completed session needs no new init. A 404 after expiry is not evidence of a failed commit: offer a gallery check before restarting. Persist no file bytes. Add disconnect, reload and lost-response tests before claiming browser resume.
8. **D1 after T3.** Preserve the aggregate text export in `app/admin/activity.py` and add an explicit reviewer choice. Do not infer approval from progress.
9. **C1 is independent.** If the parents above are still in review, start with [sales S3](SALES-WORKBENCH-SPEC.md#b-one-readable-prospect-history). Pin a backdated contact, task audit and handoff with the same recorded timestamp. Check ordering, deduplication and read-only pagination before sharing a partial between the two pages.

C1 history remains independent and is specified in the sales workbench. W5b, W6, D1, and the rest of v3 stay behind the parents named in `ops/MISE-V3.1.md`. Don't start a dependent migration on a speculative parent.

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
