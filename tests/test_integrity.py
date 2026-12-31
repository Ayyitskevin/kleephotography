"""The record check lists disagreements and does not repair them."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "integrity.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.48", 50000)) as client:
        login = client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        yield client


def _client(name="Client"):
    return db.run("INSERT INTO clients (name) VALUES (?)", (name,))


def _project(cid, title="Job", status="inquiry_received", gallery_id=None):
    return db.run(
        "INSERT INTO projects (client_id, title, status, gallery_id) VALUES (?,?,?,?)",
        (cid, title, status, gallery_id),
    )


def _gallery(title, project_id=None, client_id=None, published=1):
    return db.run(
        """INSERT INTO galleries (slug, title, pin, published, project_id, client_id)
           VALUES (?,?, '1234', ?, ?, ?)""",
        (f"g-{title}", title, published, project_id, client_id),
    )


def test_a_consistent_project_is_absent_and_the_page_writes_nothing(admin):
    cid = _client()
    gid = _gallery("Ready", client_id=cid)
    pid = _project(cid, gallery_id=gid)
    db.run("UPDATE galleries SET project_id=? WHERE id=?", (pid, gid))
    db.run(
        """INSERT INTO assets (gallery_id, kind, filename, stored, status)
           VALUES (?, 'photo', 'a.jpg', 'a.jpg', 'ready')""",
        (gid,),
    )
    before = db.one("SELECT gallery_id FROM projects WHERE id=?", (pid,))["gallery_id"]
    page = admin.get("/admin/integrity")
    assert page.status_code == 200
    assert page.context["total"] == 0
    assert "No disagreements" in page.text
    assert db.one("SELECT gallery_id FROM projects WHERE id=?", (pid,))["gallery_id"] == before


def test_each_disagreement_keeps_its_own_link(admin):
    owner = _client("Owner")
    other = _client("Other")
    primary = _gallery("Primary", client_id=owner)
    pid = _project(owner, gallery_id=primary)
    db.run("UPDATE galleries SET project_id=? WHERE id=?", (pid, primary))
    extra = _gallery("Extra", project_id=pid, client_id=other)
    missing = _project(owner, title="Unlinked")
    _gallery("Loose", project_id=missing, client_id=owner)
    empty = _gallery("Empty", published=1)
    sid = db.run(
        "INSERT INTO sections (gallery_id, name, proof_target) VALUES (?, 'Hero', 4)",
        (empty,),
    )
    db.run(
        """INSERT INTO assets (gallery_id, section_id, kind, filename, stored, status)
           VALUES (?, ?, 'photo', 'bad.jpg', 'bad.jpg', 'failed')""",
        (empty, sid),
    )
    archived = _project(owner, title="Old", status="archived")
    iid = db.run(
        """INSERT INTO invoices (project_id, slug, title, total_cents, status)
           VALUES (?, 'old-inv', 'Old invoice', 1000, 'sent')""",
        (archived,),
    )
    db.run("INSERT INTO tasks (title, project_id) VALUES ('Call back', ?)", (archived,))
    eid = db.run("INSERT INTO event_types (slug, name, duration_min) VALUES ('chk', 'Call', 30)")
    bid = db.run(
        """INSERT INTO bookings
           (token, event_type_id, name, email, start_utc, end_utc, status)
           VALUES ('loose-book', ?, 'Walker', 'walker@example.test',
                   '2026-12-18 15:00:00', '2026-12-18 15:30:00', 'confirmed')""",
        (eid,),
    )
    db.run(
        "INSERT INTO booking_payments (booking_id, amount_cents) VALUES (?, 5000)",
        (bid,),
    )
    reasons = {row["reason"]: row for row in admin.get("/admin/integrity").context["rows"]}
    assert reasons["Additional gallery"]["href"] == f"/admin/galleries/{extra}"
    assert "primary link is unchanged" in reasons["Additional gallery"]["detail"]
    assert reasons["No primary gallery"]["href"] == f"/admin/studio/projects/{missing}"
    assert reasons["Client mismatch"]["href"] == f"/admin/galleries/{extra}"
    assert reasons["Unallocated booking receipt"]["detail"].startswith("$50.00")
    assert reasons["Published without ready files"]["href"] == f"/admin/galleries/{empty}"
    assert reasons["Failed processing"]["href"] == f"/admin/galleries/{empty}"
    assert "asks for 4 from 1" in reasons["Target cannot be met"]["detail"]
    assert reasons["Target cannot be met"]["href"] == f"/admin/galleries/{empty}"
    assert reasons["Open invoice on archived project"]["href"] == f"/admin/studio/invoices/{iid}"
    assert reasons["Open task on archived project"]["href"] == "/admin/tasks"
    assert sid


def test_the_second_page_does_not_repeat_the_first(admin):
    cid = _client()
    for n in range(51):
        pid = _project(cid, title=f"P{n}")
        _gallery(f"G{n}", project_id=pid, client_id=cid, published=0)
    first = admin.get("/admin/integrity")
    assert first.context["total"] == 51
    assert len(first.context["rows"]) == 50
    second = admin.get("/admin/integrity?offset=50")
    assert len(second.context["rows"]) == 1
    assert first.context["rows"][0]["detail"] != second.context["rows"][0]["detail"]
