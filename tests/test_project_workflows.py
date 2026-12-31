"""Confirmed jobs drive internal tasks. The operator still owns the decisions."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app import project_workflows as workflows
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "workflows.db")
    monkeypatch.setattr(config, "TIMEZONE", "America/New_York")
    db.migrate()
    web = TestClient(app, client=("192.0.2.78", 50000), follow_redirects=False)
    assert web.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 303
    cid = db.run("INSERT INTO clients(name) VALUES ('Morgan')")
    a, b = [
        db.run(
            "INSERT INTO projects(client_id,title,shoot_date) VALUES (?,?,'2099-01-15')",
            (cid, title),
        )
        for title in ("Hill House", "River House")
    ]
    eid = db.run(
        "INSERT INTO event_types(slug,name,creates_notion_session) VALUES ('re-wf','Listing',1)"
    )
    return SimpleNamespace(web=web, cid=cid, a=a, b=b, eid=eid, url=f"/admin/workflows/{a}")


def visit(s, *, pid=None, cid=None, status="confirmed", start="2099-04-02 02:00:00", prior=None):
    return db.run(
        """INSERT INTO bookings(token,event_type_id,name,email,client_id,project_id,
          start_utc,end_utc,status,reschedule_of)
        VALUES (lower(hex(randomblob(16))),?,'Morgan','example@example.org',?,?,?,datetime(?,'+1 hour'),?,?)""",
        (s.eid, cid or s.cid, pid or s.a, start, start, status, prior),
    )


def tasks(s):
    return db.all_("SELECT * FROM tasks WHERE project_id=? ORDER BY id", (s.a,))


def save(s, revision=0, **overrides):
    return s.web.post(
        s.url,
        data={
            "revision": revision,
            "action": "enable",
            "specialty": "re",
            "prep_days": 1,
            "edit_days": 1,
            "followup_days": 3,
            **overrides,
        },
    )


def test_preview_is_read_only_and_follows_studio_day(studio):
    s = studio
    visit(s)
    visit(s, pid=s.b)
    visit(s, status="pending_payment")
    visit(s, status="cancelled")
    visit(s, start="2000-04-01 08:00:00")
    visit(s, cid=db.run("INSERT INTO clients(name) VALUES ('Other')"))
    workflows.sweep()
    assert not tasks(s)
    assert s.url in s.web.get(f"/admin/studio/projects/{s.a}").text
    assert s.url in s.web.get("/admin/workflows").text
    assert "Confirm property access" in s.web.get(s.url).text
    assert "wardrobe" in s.web.get(s.url + "?specialty=pl").text
    assert "dish order" in s.web.get(s.url + "?specialty=fb").text
    assert not db.one("SELECT 1 FROM project_workflows")
    assert save(s).status_code == 303
    assert [t["due_date"] for t in tasks(s)] == ["2099-03-31", "2099-04-02", "2099-04-04"]
    assert not db.one("SELECT 1 FROM tasks WHERE project_id=?", (s.b,))
    assert "3 open" in s.web.get("/admin/workflows").text
    board = s.web.get("/admin/tasks")
    assert s.url in board.text and "Confirm property access" in board.text
    assert save(s, revision=1, edit_days=2).status_code == 303
    assert tasks(s)[1]["due_date"] == "2099-04-03"
    assert not db.one("SELECT 1 FROM jobs")


def test_late_link_reschedules_and_cancel_preserve_operator_choices(studio):
    s = studio
    assert save(s).status_code == 303
    assert not tasks(s)
    assert "Waiting for a confirmed booking" in s.web.get(s.url).text
    bid = visit(s)
    workflows.sweep()
    prep, edit, follow = tasks(s)
    assert s.web.post(f"/admin/tasks/{prep['id']}/toggle").status_code == 303
    assert s.web.post(f"/admin/tasks/{follow['id']}/delete").status_code == 303
    manual = db.run("INSERT INTO tasks(title,project_id) VALUES ('Manual note',?)", (s.a,))
    for start in ("2099-04-09 13:00:00", "2099-04-10 13:00:00"):
        db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
        bid = visit(s, prior=bid, start=start)
        workflows.sweep()
    assert [t["id"] for t in tasks(s)] == [prep["id"], edit["id"], manual]
    done, moved, _ = tasks(s)
    assert done["done"] and done["title"] == prep["title"]
    assert moved["due_date"] == "2099-04-11"
    assert "Skipped" in s.web.get(s.url).text
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    workflows.sweep()
    assert [t["id"] for t in tasks(s)] == [prep["id"], manual]
    assert db.one("SELECT COUNT(*) FROM project_workflow_steps WHERE withdrawn=1")[0] == 1


def test_pause_resume_and_close(studio):
    s = studio
    visit(s)
    assert save(s).status_code == 303
    assert save(s, revision=1, action="pause").status_code == 303
    assert save(s, revision=1).status_code == 409
    workflows.sweep()
    assert not tasks(s)
    assert save(s, revision=2, specialty="fb").status_code == 303
    assert len(tasks(s)) == 3 and "dish order" in tasks(s)[0]["title"]
    db.run("UPDATE projects SET status='project_closed' WHERE id=?", (s.a,))
    workflows.sweep()
    assert not tasks(s)
    assert db.one("SELECT enabled FROM project_workflows")[0] == 0
    assert save(s, revision=4).status_code == 409
    assert "Reopen this project" in s.web.get(s.url).text


def test_overlapping_sweeps_make_one_set_per_visit(studio):
    s = studio
    assert save(s).status_code == 303
    visit(s)
    visit(s, start="2099-09-02 12:00:00")
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: workflows.sweep(), range(3)))
    assert len(tasks(s)) == 6
    assert db.one("SELECT COUNT(*) FROM audit_log WHERE action='workflow_tasks'")[0] == 1
    assert not db.all_("PRAGMA foreign_key_check")


def test_workflows_require_admin_and_valid_settings(studio):
    s = studio
    guest = TestClient(app, follow_redirects=False)
    for path in (s.url, "/admin/workflows"):
        assert guest.get(path).headers["location"] == "/admin/login"
    assert guest.post(s.url).headers["location"] == "/admin/login"
    assert save(s, specialty="unknown").status_code == 422
    assert save(s, edit_days=4, followup_days=3).status_code == 422
    assert save(s, prep_days=-1).status_code == 422
    assert save(s, action="send").status_code == 422
    assert s.web.get(s.url + "?specialty=re&prep_days=1").status_code == 422
    assert not db.one("SELECT 1 FROM project_workflows")


@pytest.mark.parametrize("second_visit", [False, True])
def test_final_gallery_preserves_visits_tasks_and_invitation(studio, monkeypatch, second_visit):
    from app import booking_links, mailer
    from tests.gallery_forms import gallery_form

    s = studio
    db.run("UPDATE clients SET email='agent@example.org' WHERE id=?", (s.cid,))
    gid = db.run(
        "INSERT INTO galleries (slug,title,pin,project_id,client_id,published) VALUES ('workflow-gallery','Daylight','1234',?,?,1)",
        (s.a, s.cid),
    )
    db.run("UPDATE projects SET status='session_planning',gallery_id=? WHERE id=?", (gid, s.a))
    a = visit(s, start="2020-06-02 19:00:00")
    if second_visit:
        b = visit(s, start="2099-01-12 23:00:00")
    assert save(s).status_code == 303
    db.run("UPDATE project_workflows SET started_at='2020-06-01' WHERE project_id=?", (s.a,))
    workflows.sweep()
    db.run(
        """UPDATE tasks SET done=1 WHERE id IN
          (SELECT task_id FROM project_workflow_steps WHERE project_id=? AND visit_id=? AND step IN ('prep','edit'))""",
        (s.a, a),
    )
    assert sum(not t["done"] for t in tasks(s)) == (4 if second_visit else 1)
    db.run("INSERT INTO tasks(title,project_id) VALUES ('Manual',?)", (s.a,))
    before = [dict(t) for t in tasks(s)]
    invite = booking_links.issue(s.a, s.eid).split("/")[-1]
    sent = []
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda *args: sent.append(args))
    url = f"/admin/galleries/{gid}"
    data = dict(to="agent@example.org", subject="Daylight", message="Photos")
    for i, kind in enumerate(("proofing", "final", "final"), 1):
        result = s.web.post(url + "/email", data=gallery_form(s.web, gid, **data, email_kind=kind))
        assert result.status_code == 303
        workflows.sweep()
        workflows.sweep()
        assert [dict(t) for t in tasks(s)] == before
        assert db.one("SELECT enabled FROM project_workflows WHERE project_id=?", (s.a,))[0]
        assert booking_links.available(db.one, invite, s.eid)
        assert len(sent) == i
    if second_visit:
        assert db.one("SELECT status FROM bookings WHERE id=?", (b,))[0] == "confirmed"
    assert f'href="/admin/studio/projects/{s.a}">View project' in s.web.get(url).text
    db.run("UPDATE projects SET gallery_id=? WHERE id=?", (gid, s.b))
    assert ">View project</a>" not in s.web.get(url).text
    db.run("UPDATE galleries SET client_id=NULL,project_id=NULL WHERE id=?", (gid,))
    assert ">View project</a>" not in s.web.get(url).text
    assert len(sent) == 3


def test_workspace_maps_prep_to_the_current_booking_and_respects_manual_choices(studio):
    s = studio
    url = f"/admin/studio/projects/{s.a}"
    day = visit(s)
    evening = visit(s, start="2099-04-02 23:00:00")
    assert save(s).status_code == 303
    prep = {
        r["visit_id"]: r["task_id"]
        for r in db.all_(
            "SELECT * FROM project_workflow_steps WHERE project_id=? AND step='prep'", (s.a,)
        )
    }
    assert set(prep) == {day, evening}
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (day,))
    moved = visit(s, start="2099-04-03 17:00:00", prior=day)
    workflows.sweep()
    before = [dict(r) for r in tasks(s)]
    page = s.web.get(url)
    workspace = page.context["workspace"]
    assert [(v["id"], v["prep_task"]["id"]) for v in workspace["visits"]] == [
        (evening, prep[evening]),
        (moved, prep[day]),
    ]
    assert workspace["action"] == {
        "label": "Review prep task",
        "url": f"/admin/tasks?project_id={s.a}#task-{prep[evening]}",
    }
    for tid in prep.values():
        assert f'href="/admin/tasks?project_id={s.a}#task-{tid}"' in page.text
        assert f'id="task-{tid}"' in s.web.get("/admin/tasks").text
    assert [dict(r) for r in tasks(s)] == before
    db.run("UPDATE tasks SET done=1 WHERE id=?", (prep[evening],))
    db.run("DELETE FROM tasks WHERE id=?", (prep[day],))
    after = s.web.get(url).context["workspace"]
    assert all(v["prep_task"] is None for v in after["visits"])
    assert after["action"]["url"] == "#project-shots"


def test_workspace_never_guesses_which_visit_owns_a_prep_task(studio):
    s = studio
    url = f"/admin/studio/projects/{s.a}"
    root = visit(s)
    assert save(s).status_code == 303
    visit(s, start="2099-04-02 23:00:00", prior=root)
    cards = s.web.get(url).context["workspace"]["visits"]
    assert len(cards) == 2 and all(v["prep_task"] is None for v in cards)
