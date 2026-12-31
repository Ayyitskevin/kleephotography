# Run Mise in one container

For a host with Docker and no systemd access, such as a NAS. Production runs this way since
2026-12-24. Update it with the steps in [`DEPLOY.md`](../DEPLOY.md#container-deploy-production).

| File | Use |
|---|---|
| `Dockerfile` | Python 3.12, ffmpeg, the hash-locked packages and `cloudflared` |
| `start.sh` | Starts the site, waits until it is healthy, then starts the tunnel |
| `backup.py` | Nightly checked backup of the database and client files into `backups/` |
| `compose.test.yaml` | Private trial: made-up settings, copied data, no tunnel |
| `compose.yaml` | The live site and its backup. No open ports; public only through the tunnel |

## Rules that keep clients safe

- **One live copy.** The same tunnel running on two hosts splits visitors between two databases. Stop
  **and disable** the old host's `mise` and tunnel units before `MISE_TUNNEL=on` anywhere else.
- **Site and tunnel stay in one container.** `client_ip()` trusts `CF-Connecting-IP` only from
  `127.0.0.1`. If the tunnel connects from another address, all visitors share one PIN lockout.
- **`data/` sits on the host's own disk.** Never on a network share: SQLite in WAL mode can be damaged there.
- **A trial never gets `mise.env`.** The scheduler sends reminders by itself once the keys are present.
- **Starting the site applies pending migrations.** Take a verified snapshot before running a newer commit.

## Build

The image holds code only: no settings, no client data. To package a commit older than this folder,
export that commit and copy this folder into it.

```sh
commit=<commit>
build=$(mktemp -d)
git archive "$commit" | tar -x -C "$build"
mkdir -p "$build/ops/container" && cp -p ops/container/* "$build/ops/container/"
docker build -f "$build/ops/container/Dockerfile" -t "mise:$commit" "$build"
docker save "mise:$commit" | gzip > "mise-$commit.tar.gz"   # docker load on the host
```

## Trial

Next to `compose.test.yaml`: a restored backup in `test-data/`, and an `.env` with `MISE_COMMIT`,
`MISE_TEST_URL`, `MISE_TEST_SECRET` and `MISE_TEST_PASSWORD`. All made up. If the folder's owner is not
`1000:1000`, also set `MISE_UID` and `MISE_GID`.

```sh
docker compose -f compose.test.yaml up -d
```

The trial holds real client data, so keep port 8401 on the home network and delete it afterwards.

## Live

Next to `compose.yaml`:

- `data/`: the final copy of the production data, hashes checked
- `mise.env`: the production settings, mode 600, owned by the container's user
- `tunnel/config.yml` and the tunnel's credential file. In `config.yml`, `credentials-file` must be a
  path under `/run/tunnel/`, and the site's `service` is `http://127.0.0.1:8400`.

```sh
docker compose up -d                 # site only, private
docker compose exec mise python -c \
  "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8400/healthz').read())"
# after the old host is stopped and disabled, set MISE_TUNNEL=on in .env, then:
docker compose up -d
```

With `MISE_TUNNEL=on` the container refuses to start if the database or tunnel config is missing.

## Backups

`backup` writes `mise-<stamp>.tar` and then `mise-<stamp>.json`, its receipt. An archive without a receipt
is unfinished. It turns unhealthy when the newest backup is over 26 hours old. It never deletes a backup.

```sh
docker compose exec backup python /usr/local/lib/mise-backup.py --once   # back up now
```

Create `backups/` before the first start, owned by the container's user. It sits on the same disk as the
site, so **another machine must copy it every night**. An off-site copy is not included.

To restore, check the archive's SHA-256 against its receipt, unpack it into an empty folder, and use the
`data/` inside. Start it as a trial first.
