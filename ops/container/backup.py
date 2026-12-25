"""Nightly backup for the container install: a checked database snapshot plus every client file.

Writes mise-<stamp>.tar and a receipt (mise-<stamp>.json) to /backups. The receipt appears last, so
an archive without one is unfinished. Same archive and receipt format as the systemd host's export,
so the same restore steps work. Nothing is ever deleted here: old backups are pruned by a human.

    python backup.py          run every night at 02:30 local time; retry hourly after a failure
    python backup.py --once   back up now
    python backup.py --check  exit 0 if the newest finished backup is under 26 hours old
"""

import datetime
import hashlib
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import time
from pathlib import Path

DATA = Path(os.environ.get("MISE_DATA_DIR", "/opt/mise/data"))
OUT = Path(os.environ.get("MISE_BACKUP_DIR", "/backups"))
SKIP_DIRS = {"backups", "tmp"}  # old local snapshots, unfinished uploads
SKIP_FILES = {"mise.db", "mise.db-wal", "mise.db-shm", "mise.db-journal"}  # snapshotted instead
COUNTED = ("schema_migrations", "galleries", "assets", "jobs")
MAX_AGE_HOURS = 26


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _snapshot(target: Path) -> dict[str, int]:
    source = sqlite3.connect((DATA / "mise.db").as_uri() + "?mode=ro", uri=True, timeout=30)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
        result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError("database snapshot failed its integrity check")
        return {t: copy.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in COUNTED}
    finally:
        copy.close()
        source.close()


def _client_files():
    def stop(error: OSError):
        raise error  # an unreadable folder must fail the backup, not vanish from it

    for base, dirs, files in os.walk(DATA, onerror=stop):
        if Path(base) == DATA:
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in sorted(files):
            path = Path(base) / name
            if path.parent == DATA and name in SKIP_FILES:
                continue
            if path.is_symlink() or not path.is_file():
                raise RuntimeError("found something that is not a regular file")
            yield path


def back_up() -> dict:
    os.umask(0o077)
    now = datetime.datetime.now(datetime.UTC)
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    archive = OUT / f"mise-{stamp}.tar"
    pending = OUT / f".pending-{stamp}.tar"
    manifest: dict[str, dict] = {}

    def add(tar: tarfile.TarFile, path: Path, name: str) -> None:
        before = path.stat()
        digest = _sha256(path)
        tar.add(path, arcname=name, recursive=False)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError("a file changed while it was being backed up")
        manifest[name] = {"bytes": before.st_size, "sha256": digest}

    try:
        with tempfile.TemporaryDirectory(prefix=".work-", dir=OUT) as work:
            snapshot = Path(work) / "mise.db"
            counts = _snapshot(snapshot)
            with tarfile.open(pending, "x") as tar:
                add(tar, snapshot, "data/mise.db")
                for path in _client_files():
                    add(tar, path, "data/" + path.relative_to(DATA).as_posix())
                listing = Path(work) / "private-manifest.json"
                listing.write_text(json.dumps(manifest, sort_keys=True))
                tar.add(listing, arcname="private-manifest.json")
        with pending.open("rb") as handle:
            os.fsync(handle.fileno())
        receipt = {
            "captured_utc": now.isoformat(),
            "archive_name": archive.name,
            "archive_sha256": _sha256(pending),
            "archive_bytes": pending.stat().st_size,
            "files": len(manifest),
            "database_sha256": manifest["data/mise.db"]["sha256"],
            "table_counts": counts,
            "integrity": "ok",
            "pruning": False,
        }
        pending.rename(archive)
    finally:
        pending.unlink(missing_ok=True)
    draft = OUT / f".pending-{stamp}.json"
    with draft.open("x") as handle:
        handle.write(json.dumps(receipt, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    draft.rename(OUT / f"mise-{stamp}.json")
    return receipt


def newest_age_hours() -> float | None:
    receipts = sorted(OUT.glob("mise-*.json"))
    if not receipts:
        return None
    captured = datetime.datetime.fromisoformat(json.loads(receipts[-1].read_text())["captured_utc"])
    return (datetime.datetime.now(datetime.UTC) - captured).total_seconds() / 3600


def seconds_until_next(now: datetime.datetime) -> float:
    due = now.replace(hour=2, minute=30, second=0, microsecond=0)
    if due <= now:
        due += datetime.timedelta(days=1)
    return (due - now).total_seconds()


def attempt() -> bool:
    try:
        receipt = back_up()
    except Exception as error:  # the message may name a client file, so log only the type
        print(f"BACKUP FAILED: {type(error).__name__}", flush=True)
        return False
    print(f"backup ok: {receipt['archive_name']} files={receipt['files']}", flush=True)
    return True


def main(args: list[str]) -> int:
    if args == ["--once"]:
        return 0 if attempt() else 1
    if args == ["--check"]:
        age = newest_age_hours()
        return 0 if age is not None and age < MAX_AGE_HOURS else 1
    if args:
        print(__doc__, file=sys.stderr)
        return 64
    age = newest_age_hours()
    ok = attempt() if age is None or age > 24 else True
    while True:
        time.sleep(seconds_until_next(datetime.datetime.now()) if ok else 3600)
        ok = attempt()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
