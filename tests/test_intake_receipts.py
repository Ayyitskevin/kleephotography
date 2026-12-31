"""The intake receipt stores an identity and a digest. A contact post with no key writes none."""

import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "receipts.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.52", 50000)) as http:
        yield http


def test_the_receipt_rejects_a_body_and_a_short_key(client):
    recorded = db.one("SELECT name FROM schema_migrations WHERE name='089_intake_receipts.sql'")
    assert recorded
    columns = {row["name"] for row in db.all_("PRAGMA table_info(intake_receipts)")}
    assert columns == {"operation_key", "request_digest", "inquiry_id", "created_at"}
    iid = db.run(
        "INSERT INTO inquiries (name, email, message) VALUES ('Ada', 'ada@example.test', 'Hello')"
    )
    digest = hashlib.sha256(b"normalized").hexdigest()
    db.run(
        "INSERT INTO intake_receipts (operation_key, request_digest, inquiry_id) VALUES (?,?,?)",
        ("a" * 16, digest, iid),
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.run(
            "INSERT INTO intake_receipts (operation_key, request_digest, inquiry_id) VALUES (?,?,?)",
            ("short", digest, iid),
        )


def test_contact_without_a_key_does_not_write_a_receipt(client, monkeypatch):
    monkeypatch.setattr("app.public.site.jobs.dispatch", lambda *_: None)
    page = client.post(
        "/contact",
        data={"name": "Ada", "email": "ada@example.test", "message": "A shoot in June."},
    )
    assert page.status_code == 200
    assert db.one("SELECT COUNT(*) AS n FROM inquiries")["n"] == 1
    assert db.one("SELECT COUNT(*) AS n FROM intake_receipts")["n"] == 0
