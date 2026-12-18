# Mise v3 handoff

## Paste into the next coding session

> Continue Mise v3. Read `AGENTS.md`, `ops/MISE-V3.md`, this handoff, then the relevant existing spec. Fetch `origin main`, inspect local changes and check linked PR heads, reviews and merge status. Reuse open branches for fixes. Do not recreate a merged feature or assume that a PR shipped. Pick the first eligible unfinished packet, reproduce the stated failure on scratch data, implement the smallest complete change, and run the gates below. Record evidence, next step and remaining risks in the PR before moving on. No merges, deploys, production tests, customer contact or spending. If a required human decision is pending, work on the next independent packet.

The repo is the handoff. No chat history, model-specific plugin, local absolute path or existing test database should be required. If this file isn't on main yet, read it and `MISE-V3.md` from `cursor/mise-v3-playbook-70de`.

## Checkpoint

This is a dated snapshot, not a merge queue. Refresh against GitHub first. Starting base `e43839d`, 2026-12-18.

| Packet | Start here | Evidence still needed |
| --- | --- | --- |
| F1 | [Reporting and ZIPs](https://github.com/Ayyitskevin/kleephotography/pull/177) | Reconcile receipt sources and time boundaries, measure p95, review before merge. |
| F2 | [Chunked uploads](https://github.com/Ayyitskevin/kleephotography/pull/178) | Test simultaneous requests, interrupted completion and recovery. F3 follows. |
| T1 | `app/admin/studio.py` inquiry conversion | Retry and rollback tests, human review. |
| T2 | `workspace.next_step` and Home's overdue card | Test deposit, balance and original total as separate labels. |
| T3 | `studio_context._ctx_proofing` and `galleries.dashboard` | Test two different reviewers across two sections. Check reminders separately before changing recipients. |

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
