"""Headline labels must name the records they count."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin import common
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "metrics.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.47", 50000)) as client:
        login = client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        yield client


def _project():
    cid = db.run("INSERT INTO clients (name) VALUES ('Metric Co')")
    return db.run(
        "INSERT INTO projects (client_id, title, status) VALUES (?, 'Job', 'project_closed')",
        (cid,),
    )


def test_two_invoices_are_not_two_bookings(admin):
    pid = _project()
    for n in (1, 2):
        db.run(
            """INSERT INTO invoices (project_id, slug, title, total_cents, status)
               VALUES (?, ?, 'Example', 25000, 'sent')""",
            (pid, f"metric-{n}"),
        )
    page = admin.get("/admin/reports?range=ytd")
    labels = {k["label"]: k["value"] for k in page.context["kpis"]}
    assert labels["Confirmed bookings"] == "0"
    assert labels["Avg invoice"] == "$250"
    assert "2 bookings" not in page.text
    assert "currently closed" in page.text
    assert "lead → paid" not in page.text
    assert "Closed projects" in page.text
    assert "Delivered projects" not in page.text
    assert "Archived / lost" not in page.text
    assert page.context["issued"]["n"] == 2


def test_only_confirmed_bookings_count(admin):
    eid = db.run("INSERT INTO event_types (slug, name, duration_min) VALUES ('metric', 'Call', 30)")
    start, end = "2026-12-18 15:00:00", "2026-12-18 15:30:00"
    db.run(
        """INSERT INTO bookings (token, event_type_id, name, email, start_utc, end_utc, status)
           VALUES ('held', ?, 'Hold', 'hold@example.test', ?, ?, 'pending_payment')""",
        (eid, start, end),
    )
    db.run(
        """INSERT INTO bookings (token, event_type_id, name, email, start_utc, end_utc, status)
           VALUES ('kept', ?, 'Kept', 'kept@example.test', ?, ?, 'confirmed')""",
        (eid, start, end),
    )
    db.run(
        """INSERT INTO bookings (token, event_type_id, name, email, start_utc, end_utc, status)
           VALUES ('dropped', ?, 'Dropped', 'dropped@example.test', ?, ?, 'cancelled')""",
        (eid, start, end),
    )
    labels = {k["label"]: k["value"] for k in admin.get("/admin/reports?range=ytd").context["kpis"]}
    assert labels["Confirmed bookings"] == "1"


def _card(**over):
    row = {
        "id": 1,
        "title": "Empty",
        "client_name": None,
        "cover_asset_id": None,
        "pin": "1234",
        "published": True,
        "expires_at": None,
        "n_proof": 0,
        "n_proof_pending": 0,
        "n_assets": 0,
        "n_fav": 0,
        "created_at": "2026-06-18 12:00:00",
    }
    row.update(over)
    return common.gallery_card(row, "2026-06-20", "2026-06-27")


def test_an_empty_published_gallery_is_not_delivered():
    card = _card()
    assert card["status"] == "Published"
    assert card["status_lc"] == "published"
    assert _card(published=False)["status"] == "Draft"
    assert _card(expires_at="2026-06-01")["status"] == "Expiring"
