"""Suggested shots stay optional, project-scoped and safe to retry."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import audit, config, db
from app.admin import shotlist
from app.main import app
from app.usage_vocab import SHOT_CATEGORIES, SHOT_PRIORITIES

pytestmark = pytest.mark.integration


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "shot-plan.db")
    db.migrate()
    cid = db.run("INSERT INTO clients(name) VALUES ('Listing agent')")
    pid = db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Cedar & Oak')", (cid,))
    other = db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Next property')", (cid,))
    client = TestClient(app, client=("192.0.2.146", 50000))
    url = f"/admin/studio/projects/{pid}/shots/plan"
    assert client.get(url, follow_redirects=False).status_code in (302, 303, 401, 403)
    assert client.post(url, follow_redirects=False).status_code in (302, 303, 401, 403)
    assert (
        client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        ).status_code
        == 303
    )
    yield client, url, pid, other
    client.close()


def _shots(pid):
    return db.all_(
        "SELECT * FROM shot_list WHERE project_id=? AND deleted_at IS NULL ORDER BY sort_order, id",
        (pid,),
    )


def _review(client, url, *keys, specialty="re"):
    page = client.get(url + "?specialty=" + specialty)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    return {"specialty": specialty, "pick": list(keys), "revision": page.context["revision"]}


def _audits():
    return db.all_("SELECT * FROM audit_log WHERE entity_type='shot_list' AND action='create'")


@pytest.mark.parametrize("specialty", ["re", "pl", "fb"])
def test_sets_are_opt_in_and_feed_the_existing_editor(project, specialty):
    client, url, pid, other = project
    page = client.get(url)
    assert 'name="pick"' not in page.text
    choices = shotlist._STARTERS[specialty]
    assert all(s.category in SHOT_CATEGORIES and s.priority in SHOT_PRIORITIES for s in choices)
    assert len({s.key for s in choices}) == len(choices)
    values = _review(
        client, url, choices[-1].key, choices[0].key, choices[0].key, specialty=specialty
    )
    assert not _shots(pid) and not _audits()
    saved = client.post(url, data=values, follow_redirects=False)
    assert saved.status_code == 303
    assert saved.headers["location"] == url + "?specialty=" + specialty + "#planned"
    assert [s["title"] for s in _shots(pid)] == [choices[0].title, choices[-1].title]
    assert client.post(url, data=values, follow_redirects=False).status_code == 303
    assert len(_shots(pid)) == len(_audits()) == 2
    assert not _shots(other)
    assert client.get(saved.headers["location"]).text.count("Already planned") == 2
    editor = client.get(f"/admin/studio/projects/{pid}")
    assert len(editor.context["shots"]) == 2
    assert f'value="{choices[0].category}" selected' in editor.text
    for table in ("tasks", "jobs", "messages", "bookings"):
        assert not db.one(f"SELECT 1 FROM {table}")


def test_manual_title_wins_and_all_planned_shots_keep_order_and_notes(project):
    client, url, pid, _ = project
    db.run(
        """INSERT INTO shot_list(project_id,title,category,priority,sort_order,note)
              VALUES (?, '  PRIMARY   bedroom ', 'Detail', 'want', 12, '<b>Keep private</b>')""",
        (pid,),
    )
    current = dict(_shots(pid)[0])
    values = _review(client, url, "primary", "kitchen")
    page = client.post(url, data=values)
    assert page.status_code == 200 and "Cedar &amp; Oak" in page.text
    assert "&lt;b&gt;Keep private&lt;/b&gt;" in page.text
    one, two = _shots(pid)
    assert dict(one) == current and two["sort_order"] > 12
    assert len(_audits()) == 1


def test_invalid_selection_or_other_project_form_cannot_add_shots(project):
    client, url, pid, other = project
    valid = _review(client, url, "front")
    for extra in ({"specialty": "other"}, {"pick": ["front", "headshot"]}, {"pick": []}):
        assert client.post(url, data={**valid, **extra}).status_code == 400
    assert client.post(f"/admin/studio/projects/{other}/shots/plan", data=valid).status_code == 409
    assert not _shots(pid) and not _shots(other) and not _audits()


def test_stale_form_cannot_restore_a_removed_shot_or_add_a_partial_set(project):
    client, url, pid, _ = project
    values = _review(client, url, "front", "kitchen")
    client.post(url, data=values)
    first, second = _shots(pid)
    client.post(f"/admin/studio/shots/{first['id']}/delete")
    stale = client.post(url, data=values)
    assert stale.status_code == 409 and "Review the current list" in stale.text
    assert [s["id"] for s in _shots(pid)] == [second["id"]]
    assert len(_audits()) == 2
    # A fresh explicit choice adds a new row. The previous deletion stays intact.
    assert client.post(url, data=_review(client, url, "front")).status_code == 200
    assert _shots(pid)[1]["id"] != first["id"]
    assert db.one("SELECT deleted_at FROM shot_list WHERE id=?", (first["id"],))["deleted_at"]


def test_simultaneous_retry_adds_one_set(project):
    client, url, pid, _ = project
    values = _review(client, url, "front", "living")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: client.post(url, data=values, follow_redirects=False), range(2))
        )
    assert [r.status_code for r in results] == [303, 303]
    assert len(_shots(pid)) == len(_audits()) == 2


def test_audit_failure_rolls_back_every_selection(project, monkeypatch):
    client, url, pid, _ = project
    values = _review(client, url, "front", "outdoor")
    original = audit.log
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == 2:
            raise RuntimeError("fixture failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(audit, "log", fail_second)
    with pytest.raises(RuntimeError, match="fixture failure"):
        client.post(url, data=values)
    assert len(calls) == 2 and not _shots(pid) and not _audits()
