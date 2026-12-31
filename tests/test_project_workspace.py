"""The admin workspace uses explicit project relationships and confirmed bookings."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin import studio
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "workspace.db")
    monkeypatch.setattr(config, "TIMEZONE", "America/New_York")
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2026, 12, 30))
    db.migrate()
    cid = db.run("INSERT INTO clients(name,email) VALUES ('Agent','agent@example.test')")
    pid = db.run(
        "INSERT INTO projects(client_id,title,shoot_date) VALUES (?,'Oak Street','2031-07-01')",
        (cid,),
    )
    et = db.run("INSERT INTO event_types(slug,name) VALUES ('re-workspace','Listing stills')")
    client = TestClient(app, client=("192.0.2.54", 50000))
    url = f"/admin/studio/projects/{pid}"
    assert client.get(url, follow_redirects=False).status_code in (302, 303, 401, 403)
    assert (
        client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        ).status_code
        == 303
    )
    yield client, url, cid, pid, et
    client.close()


def _booking(cid, pid, et, address, day, status="confirmed"):
    return db.run(
        """INSERT INTO bookings
         (client_id,project_id,event_type_id,venue_address,status,start_utc,end_utc,token,name,email,
          dish_count,parking_notes,onsite_contact,style_refs,notes)
         VALUES (?,?,?,?,?,?,?,lower(hex(randomblob(16))),'Agent','agent@example.test',
         '3 bedrooms','Side gate','Ask Sam','<b>Reference</b>','Exterior first')""",
        (cid, pid, et, address, status, day + " 13:00:00", day + " 15:00:00"),
    )


def test_workspace_separates_project_date_from_confirmed_booking(job):
    client, url, cid, pid, et = job
    other = db.run("INSERT INTO clients(name) VALUES ('Other agent')")
    _booking(cid, pid, et, "Cancelled house", "2099-06-01", "cancelled")
    _booking(cid, pid, et, "Pending house", "2099-06-02", "pending_payment")
    _booking(other, pid, et, "Other client house", "2099-06-03")
    _booking(cid, None, et, "Unlinked house", "2099-06-04")
    page = client.get(url)
    assert page.status_code == 200
    assert "Project date" in page.text and "2031-07-01" in page.text
    assert "No upcoming confirmed booking" in page.text
    assert not page.context["workspace"]["visits"]
    assert all(
        a not in page.text
        for a in ("Cancelled house", "Pending house", "Other client house", "Unlinked house")
    )


def test_visit_order_local_display_and_intake(job):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "Later house", "2099-09-03")
    first = _booking(cid, pid, et, "First house", "2099-07-01")
    _booking(None, pid, et, "Previous house", "2020-01-01")
    page = client.get(url)
    assert [v["venue_address"] for v in page.context["workspace"]["visits"]] == [
        "First house",
        "Later house",
    ]
    assert "Previous house" in page.text and "Last booking" in page.text
    assert "9:00 AM EDT" in page.text
    assert "Size &amp; rooms" in page.text and "3 bedrooms" in page.text
    assert "Side gate" in page.text and "Ask Sam" in page.text and "Exterior first" in page.text
    assert "&lt;b&gt;Reference&lt;/b&gt;" in page.text and "<b>Reference</b>" not in page.text
    assert db.one("SELECT token FROM bookings WHERE id=?", (first,))["token"] not in page.text
    assert page.context["workspace"]["action"]["url"] == "#project-shots"


def test_exact_conversation_and_task_links_without_side_effects(job):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "The house", "2099-07-01")
    iid = db.run(
        """INSERT INTO inquiries(name,email,message,converted_at,converted_client_id,converted_project_id)
        VALUES ('Agent','agent@example.test','Listing brief',datetime('now'),?,?)""",
        (cid, pid),
    )
    db.run("""INSERT INTO inquiries(name,email,message)
            VALUES ('Agent','agent@example.test','Private other job')""")
    db.run(
        """INSERT INTO messages(inquiry_id,direction,channel,body) VALUES (?,'in','sms','New access window')""",
        (iid,),
    )
    for title, due, done in [
        ("Later", None, 0),
        ("Done", "2026-01-01", 1),
        ("Check access", "2026-12-29", 0),
    ]:
        tid = db.run(
            "INSERT INTO tasks(project_id,title,due_date,done) VALUES (?,?,?,?)",
            (pid, title, due, done),
        )
    before = db.one("SELECT COUNT(*) FROM audit_log")[0]
    for _ in range(2):
        page = client.get(url)
        ws = page.context["workspace"]
        assert ws["task"]["total"] == 2 and ws["task"]["id"] == tid
        assert ws["action"]["url"] == f"/admin/tasks#task-{tid}"
        assert "Overdue" in page.text and "Check access" in page.text
        assert "Listing brief" in page.text and "New access window" in page.text
        assert "Private other job" not in page.text
        assert f"/admin/inbox?tab=archived&amp;sel={iid}" in page.text
    assert f'id="task-{tid}"' in client.get("/admin/tasks").text
    assert client.get(f"/admin/inbox?tab=archived&sel={iid}").context["active"]["id"] == iid
    assert db.one("SELECT COUNT(*) FROM audit_log")[0] == before
    assert db.one("SELECT COUNT(*) FROM messages")[0] == 1
    assert db.one("SELECT done FROM tasks WHERE id=?", (tid,))[0] == 0
    db.run("UPDATE inquiries SET converted_project_id=NULL WHERE id=?", (iid,))
    assert "Listing brief" not in client.get(url).text


def test_gallery_failures_take_priority_and_read_only_links_work_in_both_themes(job, monkeypatch):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "Listing", "2099-09-01")
    gallery = db.run(
        """INSERT INTO galleries(slug,title,pin,client_id)
        VALUES ('workspace-example','Review gallery','',?)""",
        (cid,),
    )
    db.run("UPDATE projects SET gallery_id=? WHERE id=?", (gallery, pid))
    db.run(
        """INSERT INTO assets(gallery_id,kind,filename,stored,status)
           VALUES (?,'photo','kitchen.jpg','kitchen.jpg','failed')""",
        (gallery,),
    )
    for enabled in (True, False):
        monkeypatch.setattr(config, "SCREENING_ROOM", enabled)
        page = client.get(url)
        assert page.context["workspace"]["action"] == {
            "label": "Review failed files",
            "url": f"/admin/galleries/{gallery}",
        }
        assert "Review failed files" in page.text
    assert db.one("SELECT status FROM assets WHERE gallery_id=?", (gallery,))[0] == "failed"
