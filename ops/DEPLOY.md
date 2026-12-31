# Deploy Mise to production

**Production runs in the container install** ([`container/README.md`](container/README.md)) since
2026-12-24, on a host whose name and address stay in the operator's private notes. The systemd install
under `/opt/mise` still works, but its old hosts are stopped copies: starting one beside the live
container splits clients between two databases.

Working clones (laptops, CI, agent workspaces) are **not** production. Never
scratch-edit production files outside a deliberate deploy.

## Container deploy (production)

Pushing to `main` changes nothing live. A human approves each deploy, and it runs in this order:

1. The commit is on `main`, newer than the live one, and its GitHub checks passed.
2. No migration that already exists was edited or deleted (`git diff --name-status <live> <new> --
   'migrations/*.sql'` shows only `A`). `db.migrate()` skips an edited file without saying so.
3. Build `mise:<commit>` as described in [`container/README.md`](container/README.md#build).
4. Start it with no network, made-up settings and a copy of the newest backup. It must start, serve its
   pages, pass `PRAGMA integrity_check`, and keep every table and row.
5. Back up: `docker compose exec backup python /usr/local/lib/mise-backup.py --once`, then copy that
   backup to another machine.
6. `docker load` the image on the host, update `compose.yaml`, set `MISE_COMMIT` in `.env`, then
   `docker compose up -d`. **Starting it applies the pending migrations.**
7. Wait for both containers to be healthy, then run the spot checks below.

To go back when the update added **no** migration, set the previous `MISE_COMMIT` and run
`docker compose up -d`. If it added one, restore the backup from step 5 instead: older code on a newer
database is not supported.

## Full-site deploy (systemd install, not production now)

After `main` has the commit you want:

1. Make sure the remote the prod tree pulls from is current — either the operator's
   bare mirror (the prod tree's `origin`), **or** add/use a `github` remote on the
   prod tree if you prefer fetching GitHub directly.
2. Pull + restart on the prod host:

```sh
ssh <prod-host> 'set -euo pipefail
  cd /opt/mise
  git fetch origin
  git merge --ff-only origin/main
  sudo -u <venv-owner> .venv/bin/pip install --require-hashes -r requirements.lock
  want=$(grep -oE "^(pillow|certifi)==[^ ]+" requirements.lock)
  have=$(sudo -u <venv-owner> .venv/bin/pip freeze | grep -E "^(pillow|certifi)==")
  printf "lock:\n%s\nvenv:\n%s\n" "$want" "$have"
  test "$want" = "$have"
  sudo systemctl restart mise
  systemctl is-active mise
'
```

If `/opt/mise` has a `github` remote instead (or in addition), prefer:

```sh
ssh <prod-host> 'set -euo pipefail
  cd /opt/mise
  git fetch github
  git merge --ff-only github/main
  sudo -u <venv-owner> .venv/bin/pip install --require-hashes -r requirements.lock
  want=$(grep -oE "^(pillow|certifi)==[^ ]+" requirements.lock)
  have=$(sudo -u <venv-owner> .venv/bin/pip freeze | grep -E "^(pillow|certifi)==")
  printf "lock:\n%s\nvenv:\n%s\n" "$want" "$have"
  test "$want" = "$have"
  sudo systemctl restart mise
  systemctl is-active mise
'
```

`mise` runs as systemd unit `mise.service` (user `mise`, binds loopback — see
[`../mise.service`](../mise.service)). The SSH user needs sudo for both
`sudo systemctl restart mise` and `sudo -u <venv-owner>` (a sudoers rule to run
commands as that user); if the SSH user owns the venv itself, drop the
`sudo -u <venv-owner>` prefix.

The `requirements.lock` step is what upgrades production: CI audits the lock, but
the prod venv only gets the lock's versions when this install runs. It runs on
every deploy, not only when the lock changed: it is a no-op when the venv already
matches, and a gate keyed on the last merge would skip it on a retry after a
failed install. `<venv-owner>` is whoever owns `/opt/mise/.venv` — this repo
doesn't record it, so check with `stat -c %U /opt/mise/.venv` and substitute.
The `want`/`have` lines compare two of the lock's pins (pillow, certifi) with what
`pip freeze` reports in the venv and stop the deploy **before** the restart if
they differ, so the last line's `active` is the restart's own result.

### Post-deploy spot checks

- `curl -fsS https://kleephotography.com/healthz` → `{"ok":true}`. For the
  detail (disk, backup age, queue depth) add
  `-H "Authorization: Bearer $MISE_HEALTHZ_TOKEN"` — see
  [`MONITORING.md`](MONITORING.md).
- Home, one specialty spoke, `/portfolio`, `/admin` → login
- One gallery PIN page; browser console clear of CSP `Refused to execute…`
- For a production rollback, follow the container instructions above and check
  the mobile layouts on `/` and `/real-estate`. Changing `MISE_SCREENING_ROOM`
  alone can leave those pages too wide for a phone.

Data rollback is the nightly backup chain: [`container/README.md`](container/README.md#backups), or
[`BACKUP.md`](BACKUP.md) for the systemd install.

## Specialty slice script (not full deploy)

[`scripts/deploy-flow.sh`](../scripts/deploy-flow.sh) is a **legacy-named** rsync
slice (Plutus/Argus/Platekit modules, one admin gallery template, `mise.css`). It
takes its SSH target from `MISE_FLOW_HOST` — set that explicitly before running it,
there is no default, so a typo cannot ship to the wrong box. Use it only for that
surgical patch on a systemd install. It cannot reach the container, so it does **not** update production.

It **refuses to run** from a dirty tree, or from a HEAD not yet merged into
`origin/main`: rsync overwrites live files with whatever is in your clone, so a stale
branch or a forgotten local edit would otherwise reach production with no review and
no record. `MISE_FLOW_ALLOW_UNMERGED=yes` overrides it, loudly, for an incident.

**It no longer ships `migrations/`, and must not be made to.** The restart runs
`db.migrate()`, so any `.sql` landing there is applied to the live database
immediately and irreversibly. The staleness guard above does not make that safe,
because the danger is not only staleness: this script ships three Python files, so a
migration sent this way moves the **schema without the code that expects it** — 071
renames `admin_sessions.token`, which would break admin login on the spot. Schema
changes reach production through git pull + restart, where code and schema move
together. See [`MIGRATIONS.md`](MIGRATIONS.md).

It also never installs `requirements.lock`, so a lock bump must go through the git
pull path above, which runs the install.

Touching `scripts/deploy-flow.sh`, `mise.service`, host hardening, or the backup chain
is **red-light** per [`AGENTS.md`](../AGENTS.md) (PR + human merge).

## Open design question

[`DB-CONNECTIONS.md`](DB-CONNECTIONS.md) measures what `db.one`/`all_`/`run`
cost by opening a connection per statement (~150 ms of a 60-photo gallery load,
growing with every migration) and lays out the options. Nothing is implemented —
it is a decision waiting on a measurement from the prod host.

## Migrations on deploy

`db.migrate()` runs on app startup. Migrations are forward-only against the live
DB. Schema changes are red-light; never renumber already-applied migration files.
See [`MIGRATIONS.md`](MIGRATIONS.md).
