"""Close and archive are reviewed Studio decisions, even with concurrent bookings."""

import re

import pytest

from app import booking_links, db, project_workflows
from tests.test_project_workflows import save, tasks, visit
from tests.test_project_workflows import studio as studio

pytestmark = pytest.mark.integration


def project(s):
    return f"/admin/studio/projects/{s.a}"


def preview(s, status="project_closed"):
    return s.web.get(project(s) + "/closeout", params={"status": status})


def form(s, status="project_closed"):
    page = preview(s, status)
    assert page.status_code == 200
    key = re.search('name="review_key" value="([^"]+)"', page.text)
    assert key, page.text[-1800:]
    return dict(status=status, review_key=key[1], ack="yes")


def post(s, data):
    return s.web.post(project(s) + "/closeout", data=data)


def state(s):
    return tuple(db.one("SELECT title,status,stage_changed_at FROM projects WHERE id=?", (s.a,)))


@pytest.mark.parametrize("status", ["archived", "project_closed"])
def test_every_path_reviews_and_preserves_edits(studio, status):
    s = studio
    original = state(s)
    url = project(s)
    assert "/closeout" in s.web.get(url).text
    visit(s)
    assert save(s).status_code == 303
    before = [dict(t) for t in tasks(s)]
    move = s.web.post(url + "/status", headers={"HX-Request": "true"}, data=dict(status=status))
    assert move.headers["HX-Redirect"] == url + "/closeout?status=" + status
    for path, fields in [("/status", {}), ("", dict(title=original[0], shoot_date="2099-01-15"))]:
        r = s.web.post(url + path, data=dict(status=status, **fields))
        assert r.status_code == 303 and "/closeout" in r.headers["location"]
    page = preview(s, status)
    assert "confirmed visit" in page.text and "Workflow tasks remaining" in page.text
    assert 'name="review_key"' not in page.text
    assert post(s, dict(status=status, ack="yes", review_key="old")).status_code == 409
    result = s.web.post(url, data=dict(status=status, title="Draft", notes="Keep these edits"))
    assert result.status_code == 409 and "Keep these edits" in result.text
    assert state(s) == original and [dict(t) for t in tasks(s)] == before
    edit_key = re.search('name="edit_key" value="([^"]+)"', result.text)[1]
    assert (
        s.web.post(url, data=dict(title="Draft", status=original[1], edit_key=edit_key)).status_code
        == 303
    )
    assert state(s)[:2] == ("Draft", original[1])


def test_unlinked_checkout_blocks_and_expires(studio):
    s = studio
    db.run("UPDATE clients SET email='agent@example.org' WHERE id=?", (s.cid,))
    prior = form(s)
    token = booking_links.issue(s.a, s.eid).split("/")[-1]
    assert "unused scheduling" in preview(s).text
    bid = visit(s, status="pending_payment")
    db.run("UPDATE bookings SET project_id=NULL,client_id=NULL WHERE id=?", (bid,))
    with db.tx() as con:
        booking_links.claim(con, token, s.eid, "agent@example.org", bid)
    assert "awaiting payment" in preview(s).text
    assert post(s, prior).status_code == 409
    db.run("UPDATE bookings SET status='confirmed' WHERE id=?", (bid,))
    assert "awaiting payment" in preview(s).text
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    assert post(s, prior).status_code == 409
    assert post(s, form(s)).status_code == 303


@pytest.mark.parametrize("status", ["archived", "project_closed"])
def test_resolved_work_pauses_once_and_reopen_is_manual(studio, status):
    s = studio
    assert save(s).status_code == 303
    db.run("UPDATE project_workflows SET started_at='2000-01-01' WHERE project_id=?", (s.a,))
    visit(s, start="2020-01-01 15:00:00")
    assert "Planned" in preview(s, status).text
    project_workflows.sweep()
    prep, edit, followup = tasks(s)
    for item in (prep, edit):
        assert s.web.post(f"/admin/tasks/{item['id']}/toggle").status_code == 303
    assert s.web.post(f"/admin/tasks/{followup['id']}/delete").status_code == 303
    old = form(s, status)
    db.run("INSERT INTO tasks(title,project_id) VALUES ('Manual',?)", (s.a,))
    assert post(s, old).status_code == 409
    data = form(s, status)
    assert post(s, dict(data, ack="")).status_code == 409
    assert (
        post(
            s, dict(data, status="archived" if status == "project_closed" else "project_closed")
        ).status_code
        == 409
    )
    assert post(s, data).status_code == 303
    assert post(s, data).status_code == 409
    assert state(s)[1] == status
    assert tuple(
        db.one("SELECT enabled,revision FROM project_workflows WHERE project_id=?", (s.a,))
    ) == (0, 2)
    assert [
        r[0]
        for r in db.all_(
            "SELECT action FROM audit_log WHERE entity_type='project' AND entity_id=? AND action IN ('stage_move','workflow_auto_paused') ORDER BY id",
            (s.a,),
        )
    ] == ["stage_move", "workflow_auto_paused"]
    s.web.post(project(s) + "/status", data={"status": "session_planning"})
    project_workflows.sweep()
    assert not db.one("SELECT enabled FROM project_workflows WHERE project_id=?", (s.a,))[0]
    assert len(tasks(s)) == 3 and [t["title"] for t in tasks(s) if not t["done"]] == ["Manual"]


def test_conflicts_and_recovery_are_read_only(studio):
    s = studio
    other = db.run("INSERT INTO clients(name) VALUES ('Private Client')")
    visit(s, cid=other)
    assert "Linked records disagree" in preview(s).text
    assert "Private Client" not in preview(s).text
    db.run("UPDATE bookings SET client_id=NULL WHERE project_id=?", (s.a,))
    assert "confirmed visit" in preview(s).text
    db.run("UPDATE projects SET status='project_closed' WHERE id=?", (s.a,))
    assert "withdrawn workflow steps" in s.web.get("/admin/studio").text
    assert state(s)[1] == "project_closed"


def test_replaced_booking_stale_and_unrelated_identity(studio):
    s = studio
    visit(s, pid=s.b)
    first = visit(s, start="2020-01-01 12:00:00")
    old = form(s)
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (first,))
    replacement = visit(s, prior=first)
    assert post(s, old).status_code == 409
    assert "1 confirmed visit" in preview(s).text
    db.run("UPDATE bookings SET reschedule_of=? WHERE id=?", (replacement, first))
    assert "Linked records disagree" in preview(s).text


def test_gallery_reassignment_and_audit_rollback(studio, monkeypatch):
    from app import audit

    s = studio
    gid = db.run(
        "INSERT INTO galleries(slug,title,pin,project_id) VALUES ('closetest','Listing','',?)",
        (s.a,),
    )
    data = form(s)
    db.run("UPDATE projects SET gallery_id=? WHERE id=?", (gid, s.b))
    assert "Linked records disagree" in post(s, data).text
    db.run("UPDATE projects SET gallery_id=NULL WHERE id=?", (s.b,))
    assert save(s).status_code == 303
    assert post(s, data).status_code == 409

    def fail(*args, **kwargs):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(audit, "log", fail)
    with pytest.raises(RuntimeError, match="audit failed"):
        post(s, form(s))
    assert state(s)[1] == "inquiry_received"
    assert db.one("SELECT enabled FROM project_workflows WHERE project_id=?", (s.a,))[0]
