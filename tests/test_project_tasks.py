"""Project work stays with one session, including after a task action."""

import pytest

from app import db
from tests.test_project_workflows import save, visit
from tests.test_project_workflows import studio as studio

pytestmark = pytest.mark.integration


def board(project):
    return f"/admin/tasks?project_id={project}"


def test_open_and_recent_tasks_are_scoped_before_limits(studio):
    s = studio
    db.run("UPDATE projects SET title='Maple <Road>' WHERE client_id=?", (s.cid,))
    db.run("INSERT INTO tasks(project_id,title) VALUES (?, 'Confirm gate access')", (s.a,))
    db.run(
        "INSERT INTO tasks(project_id,title,due_date) VALUES (?, 'Twilight','2000-01-01')", (s.a,)
    )
    db.run("INSERT INTO tasks(project_id,title) VALUES (?, 'Another listing')", (s.b,))
    db.run("INSERT INTO tasks(title) VALUES ('Studio errands')")
    db.run(
        """INSERT INTO tasks(project_id,title,done,done_at)
           VALUES (?, 'Walkthrough', 1, datetime('now','-1 day'))""",
        (s.a,),
    )
    for _ in range(14):
        db.run(
            """INSERT INTO tasks(project_id,title,done,done_at)
               VALUES (?, 'Delivered elsewhere', 1, datetime('now'))""",
            (s.b,),
        )
    page = s.web.get(board(s.a))
    assert page.context["open_count"] == 2 and page.context["done_week"] == 1
    assert page.context["held_count"] == 0
    assert [[t["title"] for t in col["tasks"]] for col in page.context["columns"]] == [
        ["Twilight"],
        ["Confirm gate access"],
        ["Walkthrough"],
    ]
    assert f"Project #{s.a}" in page.text and "Maple &lt;Road&gt;" in page.text
    assert "Another listing" not in page.text and "Studio errands" not in page.text
    assert f'href="/admin/studio/projects/{s.a}#job-heading"' in page.text
    assert f'href="{board(s.a)}"' in s.web.get(f"/admin/studio/projects/{s.a}").text
    assert s.web.get("/admin/tasks").context["open_count"] == 4
    assert not db.one("SELECT 1 FROM project_workflows")


def test_create_complete_reopen_and_delete_return_to_this_project(studio):
    s = studio
    form = {"board_project_id": s.a}
    page = s.web.get(board(s.a))
    assert f'name="board_project_id" value="{s.a}"' in page.text
    assert 'aria-label="Session"' not in page.text
    saved = s.web.post("/admin/tasks", data=dict(form, title="Capture front elevation"))
    assert saved.status_code == 303 and saved.headers["location"] == board(s.a)
    task = db.one("SELECT * FROM tasks")
    assert task["project_id"] == s.a
    for verb, expected in (("toggle", 1), ("toggle", 0), ("delete", None)):
        path = f"/admin/tasks/{task['id']}/{verb}"
        result = s.web.post(path, data=form)
        assert result.status_code == 303 and result.headers["location"] == board(s.a)
        row = db.one("SELECT done FROM tasks WHERE id=?", (task["id"],))
        assert (row["done"] if row else None) == expected
    assert not db.one("SELECT 1 FROM messages")


def test_invalid_or_changed_project_never_defaults_to_global_work(studio):
    s = studio
    assert s.web.get(board(999)).status_code == 404
    for invalid in (-1, 0, 10**25):
        assert s.web.get(board(invalid)).status_code == 422
    form = {"board_project_id": s.a}
    mismatch = s.web.post("/admin/tasks", data=dict(form, title="Wrong list", project_id=s.b))
    assert mismatch.status_code == 409
    assert not db.one("SELECT 1 FROM tasks")
    other = db.run("INSERT INTO tasks(project_id,title) VALUES (?, 'Other listing')", (s.b,))
    for verb in ("toggle", "delete"):
        assert s.web.post(f"/admin/tasks/{other}/{verb}", data=form).status_code == 409
    assert db.one("SELECT done FROM tasks WHERE id=?", (other,))["done"] == 0
    db.run("UPDATE projects SET status='archived' WHERE id=?", (s.a,))
    assert 'id="tk-add-btn"' not in s.web.get(board(s.a)).text
    assert s.web.post("/admin/tasks", data=dict(form, title="Stale form")).status_code == 409
    assert not db.one("SELECT 1 FROM tasks WHERE project_id=?", (s.a,))


def test_reviewing_workflow_tasks_does_not_run_or_change_the_workflow(studio):
    s = studio
    visit(s)
    assert save(s).status_code == 303
    before = [dict(r) for r in db.all_("SELECT * FROM project_workflow_steps")]
    page = s.web.get(board(s.a))
    assert page.context["open_count"] == 3
    assert all(t["automated"] for c in page.context["columns"] for t in c["tasks"])
    assert [dict(r) for r in db.all_("SELECT * FROM project_workflow_steps")] == before
    assert s.web.get(board(s.b)).context["open_count"] == 0
