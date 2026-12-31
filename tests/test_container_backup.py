"""The container backup restores what clients had, and never passes off a bad backup as good."""

import datetime
import hashlib
import importlib.util
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SCRIPT = Path(__file__).resolve().parent.parent / "ops" / "container" / "backup.py"


@pytest.fixture
def backup(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("container_backup", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data, out = tmp_path / "data", tmp_path / "backups"
    (data / "media" / "1").mkdir(parents=True)
    (data / "tmp").mkdir()
    out.mkdir()
    (data / "media" / "1" / "photo.jpg").write_bytes(b"photo")
    (data / "tmp" / "half-upload").write_bytes(b"partial")
    monkeypatch.setattr(module, "DATA", data)
    monkeypatch.setattr(module, "OUT", out)
    return module


@pytest.fixture
def live_db(backup):
    """An open WAL database whose newest rows are not in the main file yet, like the running site."""
    db = sqlite3.connect(backup.DATA / "mise.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    for table in backup.COUNTED:
        db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    db.execute("INSERT INTO galleries VALUES (1), (2)")
    db.commit()
    yield db
    db.close()


def test_restores_the_database_and_client_files(backup, live_db, tmp_path):
    receipt = backup.back_up()
    archive = backup.OUT / receipt["archive_name"]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == receipt["archive_sha256"]
    assert receipt["table_counts"]["galleries"] == 2

    with tarfile.open(archive) as tar:
        tar.extractall(tmp_path / "restored", filter="data")
    restored = tmp_path / "restored" / "data"
    rows = sqlite3.connect(restored / "mise.db").execute("SELECT COUNT(*) FROM galleries")
    assert rows.fetchone()[0] == 2
    assert (restored / "media" / "1" / "photo.jpg").read_bytes() == b"photo"
    assert not (restored / "tmp").exists()


def test_a_failed_backup_leaves_no_archive_or_receipt(backup, live_db, capsys):
    (backup.DATA / "media" / "1" / "link.jpg").symlink_to("/etc/hostname")
    assert backup.main(["--once"]) == 1
    assert list(backup.OUT.iterdir()) == []
    assert "link.jpg" not in capsys.readouterr().out


def test_a_missing_database_fails_instead_of_backing_up_nothing(backup):
    assert backup.main(["--once"]) == 1
    assert not (backup.DATA / "mise.db").exists()
    assert list(backup.OUT.iterdir()) == []


def test_check_fails_when_there_is_no_recent_backup(backup, live_db):
    assert backup.main(["--check"]) == 1
    backup.back_up()
    assert backup.main(["--check"]) == 0

    receipt = next(backup.OUT.glob("mise-*.json"))
    old = json.loads(receipt.read_text())
    captured = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=27)
    receipt.write_text(json.dumps(old | {"captured_utc": captured.isoformat()}))
    assert backup.main(["--check"]) == 1


def test_an_old_backup_is_never_deleted(backup, live_db):
    first = backup.back_up()["archive_name"]
    backup.back_up()
    assert (backup.OUT / first).exists()
    assert len(list(backup.OUT.glob("mise-*.tar"))) == 2


@pytest.mark.parametrize(
    ("now", "hours"),
    [((2026, 12, 24, 1, 30), 1), ((2026, 12, 24, 2, 30), 24), ((2026, 12, 24, 3, 30), 23)],
)
def test_runs_at_half_past_two(backup, now, hours):
    assert backup.seconds_until_next(datetime.datetime(*now)) == hours * 3600
