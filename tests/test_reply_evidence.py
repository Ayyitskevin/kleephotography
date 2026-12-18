"""An owner notification is not shown as a personal reply."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "replies.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.51", 50000)) as client:
        login = client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        yield client


def _inquiry(**cols):
    base = {
        "name": "Ada",
        "email": "ada@example.test",
        "message": "Hello",
        "kind": "contact",
    }
    base.update(cols)
    keys = ", ".join(base)
    marks = ", ".join("?" * len(base))
    return db.run(f"INSERT INTO inquiries ({keys}) VALUES ({marks})", tuple(base.values()))


def test_owner_mail_is_not_called_a_reply(admin):
    bare = _inquiry()
    notified = _inquiry(
        name="Bea",
        email="bea@example.test",
        emailed=1,
        owner_email_status="delivered",
        owner_email_delivered_at="2026-12-18 12:00:00",
    )
    home = admin.get("/admin/home")
    assert "No reply recorded" in home.text
    assert "You've replied" not in home.text
    notified_page = admin.get(f"/admin/inbox?sel={notified}")
    assert "Owner notified. No reply recorded." in notified_page.text
    assert "You've replied" not in notified_page.text
    bare_page = admin.get(f"/admin/inbox?sel={bare}")
    assert "No reply recorded" in bare_page.text
    assert "Owner notified" not in bare_page.text


def test_an_outbound_message_is_the_reply(admin):
    iid = _inquiry(name="Cy", email="cy@example.test")
    db.run(
        """INSERT INTO messages (inquiry_id, direction, channel, body)
           VALUES (?, 'out', 'email', 'I can shoot Thursday.')""",
        (iid,),
    )
    page = admin.get(f"/admin/inbox?sel={iid}")
    assert "Reply recorded" in page.text
    assert "No reply recorded" not in page.text


def test_a_draft_conversion_is_not_a_reply(admin):
    cid = db.run("INSERT INTO clients (name) VALUES ('Draft Co')")
    pid = db.run(
        "INSERT INTO projects (client_id, title, status) VALUES (?, 'Draft job', 'inquiry_received')",
        (cid,),
    )
    db.run(
        """INSERT INTO proposals (project_id, slug, title, status)
           VALUES (?, 'draft-prop', 'Draft', 'draft')""",
        (pid,),
    )
    iid = _inquiry(
        name="Dee",
        email="dee@example.test",
        converted_at="2026-12-18 12:00:00",
        converted_project_id=pid,
        converted_client_id=cid,
    )
    page = admin.get(f"/admin/inbox?sel={iid}&tab=archived")
    assert "Converted to a draft. No reply recorded." in page.text
