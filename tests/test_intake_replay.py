"""A contact form keeps one inquiry when the same submission is sent again."""

import json
import threading

import pytest
from fastapi.testclient import TestClient

from app import config, db, intake, jobs
from app.main import app

pytestmark = pytest.mark.integration

KEY = "formkey_replay_01"
OTHER = "formkey_replay_02"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "replay.db")
    db.migrate()
    monkeypatch.setattr("app.public.site.jobs.dispatch", lambda *_: None)
    with TestClient(app, client=("192.0.2.71", 50000), raise_server_exceptions=False) as http:
        yield http


def _form(**over):
    data = {
        "name": "Ada",
        "email": "ada@example.test",
        "message": "A shoot in June.",
        "operation_key": KEY,
    }
    data.update(over)
    return data


def _counts():
    return (
        db.one("SELECT COUNT(*) AS n FROM inquiries")["n"],
        db.one("SELECT COUNT(*) AS n FROM intake_receipts")["n"],
        db.one(
            "SELECT COUNT(*) AS n FROM jobs WHERE kind LIKE 'inquiry%' OR kind='notion_sync_inquiry'"
        )["n"],
    )


def test_the_form_carries_a_key_and_a_validation_error_keeps_it(client):
    page = client.get("/contact")
    assert page.status_code == 200
    assert 'name="operation_key"' in page.text
    key = page.text.split('name="operation_key" value="', 1)[1].split('"', 1)[0]
    assert intake.valid_key(key)
    bad = client.post("/contact", data=_form(operation_key=key, email="not-an-email"))
    assert bad.status_code == 400
    assert f'name="operation_key" value="{key}"' in bad.text
    assert db.one("SELECT COUNT(*) AS n FROM inquiries")["n"] == 0


def test_an_exact_replay_returns_the_same_inquiry(client):
    first = client.post("/contact", data=_form())
    second = client.post("/contact", data=_form())
    assert first.status_code == 200 and second.status_code == 200
    assert "Thanks" in second.text
    assert _counts()[0] == 1
    assert _counts()[1] == 1
    receipt = db.one("SELECT operation_key, request_digest, inquiry_id FROM intake_receipts")
    assert receipt["operation_key"] == KEY
    assert len(receipt["request_digest"]) == 64
    stored = db.one("SELECT message FROM inquiries WHERE id=?", (receipt["inquiry_id"],))
    assert "A shoot in June." in stored["message"]
    assert "A shoot" not in receipt["request_digest"]


def test_a_changed_replay_is_a_conflict(client):
    assert client.post("/contact", data=_form()).status_code == 200
    changed = client.post("/contact", data=_form(message="A different shoot."))
    assert changed.status_code == 409
    assert "different details" in changed.text
    assert _counts()[0] == 1
    assert db.one("SELECT message FROM inquiries")["message"] == "A shoot in June."


def test_two_forms_with_the_same_words_stay_distinct(client):
    assert client.post("/contact", data=_form()).status_code == 200
    assert client.post("/contact", data=_form(operation_key=OTHER)).status_code == 200
    assert _counts()[0] == 2
    assert _counts()[1] == 2


def test_a_replay_still_succeeds_after_the_throttle(client):
    for index in range(3):
        assert (
            client.post(
                "/contact", data=_form(operation_key=f"formkey_throttle_{index:02d}")
            ).status_code
            == 200
        )
    blocked = client.post("/contact", data=_form(operation_key="formkey_throttle_99"))
    assert blocked.status_code == 429
    replay = client.post("/contact", data=_form(operation_key="formkey_throttle_00"))
    assert replay.status_code == 200
    assert "Thanks" in replay.text
    assert _counts()[0] == 3


def test_a_failed_stage_leaves_no_receipt(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("disk full")

    with monkeypatch.context() as failing:
        failing.setattr(jobs, "stage", boom)
        assert client.post("/contact", data=_form()).status_code == 500
    assert _counts() == (0, 0, 0)
    assert client.post("/contact", data=_form()).status_code == 200
    assert _counts()[0] == 1
    assert _counts()[1] == 1


def test_two_simultaneous_posts_keep_one_inquiry(client):
    results = []

    def send():
        results.append(client.post("/contact", data=_form()).status_code)

    threads = [threading.Thread(target=send) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [200, 200]
    assert _counts()[0] == 1
    assert _counts()[1] == 1


def test_the_receipt_does_not_store_the_form(client):
    client.post("/contact", data=_form(message="Private note about the venue."))
    row = db.one("SELECT * FROM intake_receipts")
    blob = json.dumps(dict(row))
    assert "Private note" not in blob
    assert "ada@example.test" not in blob


@pytest.mark.unit
def test_the_digest_follows_the_stored_fields_not_their_order():
    left = intake.request_digest({"name": "Ada", "email": "ada@example.test"})
    right = intake.request_digest({"email": "ada@example.test", "name": "Ada"})
    assert left == right
    assert left != intake.request_digest({"name": "Ada", "email": "other@example.test"})
