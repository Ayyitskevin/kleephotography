"""Repeat-client forms carry one identity and create at most one new job."""

import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import audit, db
from tests.test_project_workflows import studio as studio

pytestmark = pytest.mark.integration


def url(s):
    return f"/admin/studio/clients/{s.cid}/projects/new"


def form(s):
    page = s.web.get(url(s))
    assert page.status_code == 200
    return {
        "title": "  Oak Street  ",
        "submission_id": re.search('name="submission_id" value="([^"]+)"', page.text)[1],
    }


def test_new_listing_isolated_from_old_job_and_retries(studio):
    s = studio
    db.run(
        "UPDATE projects SET notes='gate code',status='project_closed',notion_page_id='old-site' WHERE id=?",
        (s.a,),
    )
    db.run("INSERT INTO tasks(title,project_id) VALUES ('Take twilight shots',?)", (s.a,))
    db.run(
        "INSERT INTO galleries(title,pin,slug,project_id) VALUES ('Daylight set','5555','daylight-only',?)",
        (s.a,),
    )
    db.run(
        "UPDATE projects SET gallery_id=(SELECT id FROM galleries WHERE project_id=?) WHERE id=?",
        (s.a, s.a),
    )
    old = dict(db.one("SELECT * FROM projects WHERE id=?", (s.a,)))
    assert url(s) in s.web.get(f"/admin/studio/projects/{s.a}").text
    client = s.web.get(f"/admin/studio/clients/{s.cid}").text
    assert url(s) in client and 'name="submission_id"' in client
    page = s.web.get(url(s)).text
    assert "Morgan" in page and "River House" in page and "Hill House" not in page
    assert "gate code" not in page and "Daylight set" not in page
    d = form(s)
    assert not db.one("SELECT 1 FROM project_submissions")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: s.web.post(url(s), data=d), range(2)))
    assert [r.status_code for r in results] == [303, 303]
    assert results[0].headers["location"] == results[1].headers["location"]
    assert len(db.all_("SELECT id FROM projects WHERE client_id=?", (s.cid,))) == 3
    job = db.one("SELECT * FROM projects WHERE title='Oak Street'")
    pid = job["id"]
    assert job["client_id"] == s.cid and job["status"] == "inquiry_received"
    assert not any(
        job[k]
        for k in ["notes", "gallery_id", "shoot_date", "notion_page_id", "workspace_published"]
    )
    page = s.web.get(results[0].headers["location"]).text
    assert f"/admin/scheduling/projects/{pid}/schedule" in page
    assert f"/admin/workflows/{pid}" in page and "Preview workflow" in page
    assert not db.one("SELECT 1 FROM project_booking_invites")
    assert not db.one("SELECT 1 FROM project_workflows")
    assert not db.one("SELECT 1 FROM emails_log")
    assert not db.one("SELECT 1 FROM tasks WHERE project_id=?", (pid,))
    assert not db.one("SELECT 1 FROM galleries WHERE project_id=?", (pid,))
    assert dict(db.one("SELECT * FROM projects WHERE id=?", (s.a,))) == old
    assert db.one("SELECT COUNT(*) FROM audit_log WHERE action='create_project'")[0] == 1
    assert s.web.post(url(s), data=dict(d, title="Changed")).status_code == 409
    assert s.web.post(url(s), data=form(s)).status_code == 303
    assert len(db.all_("SELECT id FROM projects WHERE title='Oak Street'")) == 2


def test_blank_stale_wrong_client_and_deleted_job(studio):
    s = studio
    d = form(s)
    assert s.web.post(url(s), data=dict(d, title="  ")).status_code == 422
    assert s.web.post(url(s), data={"title": "Oak"}).status_code == 422
    other = db.run("INSERT INTO clients(name) VALUES ('Morgan')")
    assert s.web.post(f"/admin/studio/clients/{other}/projects/new", data=d).status_code == 409
    db.run("UPDATE clients SET name='Changed' WHERE id=?", (s.cid,))
    assert s.web.post(url(s), data=d).status_code == 409
    assert not db.one("SELECT 1 FROM project_submissions")
    d = form(s)
    assert s.web.post(url(s), data=d).status_code == 303
    db.run("DELETE FROM projects WHERE title='Oak Street'")
    assert s.web.post(url(s), data=d).status_code == 409
    assert not db.one("SELECT 1 FROM projects WHERE title='Oak Street'")


def test_job_receipt_and_audit_are_atomic(studio, monkeypatch):
    s = studio
    d = form(s)

    def fail(*args, **kwargs):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(audit, "log", fail)
    with pytest.raises(RuntimeError, match="audit failed"):
        s.web.post(url(s), data=d)
    assert not db.one("SELECT 1 FROM projects WHERE title='Oak Street'")
    assert not db.one("SELECT 1 FROM project_submissions")
