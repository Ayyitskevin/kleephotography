"""Repeat-client forms carry one identity and create at most one new job."""

import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import audit, db
from tests.test_project_workflows import studio as studio
from tests.test_project_workflows import visit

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


def test_repeat_job_shows_only_linked_confirmed_visits_on_both_screens(studio):
    s = studio
    # Two local evenings on the same job. A legacy project-only link is valid.
    visit(s, start="2099-04-05 02:00:00")
    legacy = visit(s, start="2099-04-02 02:00:00")
    db.run("UPDATE bookings SET client_id=NULL WHERE id=?", (legacy,))
    visit(s, start="2000-01-01 12:00:00")
    visit(s, start="2099-02-01 11:00:00", status="cancelled")
    visit(s, start="2099-02-01 12:00:00", status="pending_payment")
    other = db.run("INSERT INTO clients(name) VALUES ('Morgan')")
    visit(s, cid=other, start="2099-01-01 09:00:00")
    db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Separate owner')", (other,))
    db.run(
        "INSERT INTO projects(client_id,title,status) VALUES (?, 'Old listing','archived')",
        (s.cid,),
    )
    for path, key in [(url(s), "active"), (f"/admin/studio/clients/{s.cid}", "projects")]:
        page = s.web.get(path)
        jobs = {row["id"]: row for row in page.context[key]}
        assert jobs[s.a]["visit_count"] == 2 and jobs[s.b]["visit_count"] == 0
        assert "Apr 1, 2099 · 10:00 PM EDT" in page.text
        assert "1 more confirmed" in page.text
        assert "No upcoming confirmed booking · Project date 2099-01-15" in page.text
        assert "Separate owner" not in page.text
        if key == "active":
            assert "Old listing" not in page.text
            assert list(jobs) == [s.a, s.b]
            assert f"/projects/{s.a}#job-heading" in page.text
        else:
            assert "Old listing" in page.text
    assert not db.one("SELECT 1 FROM project_submissions")
    assert not db.one("SELECT 1 FROM project_booking_invites")


def test_visit_in_progress_then_rescheduled_and_cancelled(studio):
    s = studio
    original = visit(s)
    db.run(
        """UPDATE bookings SET start_utc=datetime('now','-30 minutes'),
              end_utc=datetime('now','+30 minutes') WHERE id=?""",
        (original,),
    )
    assert "In progress" in s.web.get(url(s)).text
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (original,))
    replacement = visit(s, prior=original, start="2099-06-01 21:00:00")
    visit(s, pid=s.b, start="2099-05-01 19:00:00")
    page = s.web.get(url(s))
    assert [row["id"] for row in page.context["active"]] == [s.b, s.a]
    assert "Jun 1, 2099 · 5:00 PM EDT" in page.text and "In progress" not in page.text
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (replacement,))
    assert "Jun 1, 2099" not in s.web.get(url(s)).text


def test_client_activity_links_each_event_to_its_job_even_for_matching_names(studio):
    s = studio
    other = db.run("INSERT INTO clients(name) VALUES ('Morgan')")
    foreign = db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Same title')", (other,))
    db.run("UPDATE projects SET title='Ridge <West>',status='archived' WHERE client_id=?", (s.cid,))
    for project, hour in ((s.a, "05"), (s.b, "06"), (foreign, "07")):
        db.run(
            """INSERT INTO emails_log(project_id,doc_kind,to_email,subject,created_at)
               VALUES (?,'other','agent@example.test','Planning',?)""",
            (project, f"2030-11-03 {hour}:30:00"),
        )
    page = s.web.get(f"/admin/studio/clients/{s.cid}")
    activity = page.text.split('id="activity"', 1)[1].split('id="licenses"', 1)[0]
    assert activity.count("Planning") == 2
    assert activity.count("Ridge &lt;West&gt;") == 2
    assert "1:30 AM EDT" in activity and "1:30 AM EST" in activity
    links = re.findall(r'href="/admin/studio/projects/(\d+)#project-activity"', activity)
    assert links == [str(s.b), str(s.a)]
    assert f"#{s.b} " in activity and f"#{s.a} " in activity
    assert not db.one("SELECT 1 FROM audit_log")


def test_client_activity_groups_documents_by_job_and_payment_by_invoice(studio):
    s = studio
    db.run("INSERT INTO proposals(project_id,slug,title) VALUES (?,'prop-1','Session')", (s.a,))
    db.run(
        "INSERT INTO contracts(project_id,slug,title,body) VALUES (?,'agree-1','Session','')",
        (s.b,),
    )
    invoice = db.run(
        "INSERT INTO invoices(project_id,slug,title,total_cents) VALUES (?,'inv-1','Session',5500)",
        (s.b,),
    )
    db.run("INSERT INTO payments(invoice_id,amount_cents,kind) VALUES (?,5500,'full')", (invoice,))
    page = s.web.get(f"/admin/studio/clients/{s.cid}")
    activity = page.text.split('id="activity"', 1)[1].split('id="licenses"', 1)[0]
    for kind, project in (("proposal", s.a), ("contract", s.b), ("invoice", s.b), ("payment", s.b)):
        row = activity.split(f'timeline-{kind}"', 1)[1].split("</li>", 1)[0]
        assert f"/admin/studio/projects/{project}#project-activity" in row
    assert "Payment received · $55.00 (full)" in activity
    assert s.web.get(f"/admin/studio/projects/{s.b}").status_code == 200


def test_activity_limit_applies_across_projects_not_per_project(studio):
    s = studio
    for index in range(42):
        db.run(
            """INSERT INTO emails_log(project_id,doc_kind,to_email,subject,created_at)
               VALUES (?,'other','agent@example.test',?,?)""",
            (s.a if index % 2 else s.b, f"Email {index:02}", f"2030-03-02 01:{index:02}:00"),
        )
    page = s.web.get(f"/admin/studio/clients/{s.cid}")
    assert page.text.count('#project-activity"') == 40
    assert "Email 41" in page.text and "Email 02" in page.text
    assert "Email 01" not in page.text and "Email 00" not in page.text
