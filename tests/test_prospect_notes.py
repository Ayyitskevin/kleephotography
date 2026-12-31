"""Internal observations are independent of the sales record and outreach."""

import datetime as dt
import shutil
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app import audit, config, db, ratelimit
from app.admin import prospect_drafts, studio
from app.main import app
from app.sales import commands, history, queries, reporting, rules

pytestmark = pytest.mark.integration
ROOT = "/admin/studio/prospects"
TODAY = "2037-04-15"


def prospect(label):
    return db.run(
        """INSERT INTO prospects (business,source,qualification,business_key,contact_key,notes)
           VALUES (?, 'Synthetic directory', 'potential_fit', ?, '', 'Research summary')""",
        (label, label.casefold()),
    )


@pytest.fixture
def desk(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "notes.db")
    monkeypatch.setattr(studio, "_today", lambda: dt.date.fromisoformat(TODAY))
    db.migrate()
    ratelimit._hits.clear()
    web = TestClient(app, follow_redirects=False)
    assert web.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 303
    yield web, prospect("Pine Listings"), prospect("Juniper Bistro")
    web.close()


def note(body="Evening light on the west side"):
    return {"body": body, "operation_key": uuid.uuid4().hex}


def snapshot(pid):
    with closing(db.connect()) as con:
        draft = prospect_drafts._context(con, pid)
    return (
        draft,
        queries.prospect_card_detail(pid, today=TODAY),
        reporting.outbound_report("2000-01-01", "2100-01-01", "", "", 0),
        db.one("SELECT count(*) FROM jobs")[0],
        db.one("SELECT count(*) FROM messages")[0],
        db.one("SELECT count(*) FROM clients")[0],
        db.one("SELECT count(*) FROM projects")[0],
    )


def test_private_note_keeps_research_tasks_contact_drafts_and_reporting_unchanged(desk):
    web, pid, _ = desk
    db.run(
        "INSERT INTO tasks(title,prospect_id,due_date) VALUES ('Walk through',?,?)", (pid, TODAY)
    )
    db.run(
        """INSERT INTO prospect_contact_events(prospect_id,operation_key,request_digest,
           channel,direction,outcome,occurred_on,notes)
           VALUES (?,?,'fixture','email','in','reply_received','2037-04-09','Manual reply')""",
        (pid, uuid.uuid4().hex),
    )
    before = snapshot(pid)
    assert history.page(pid)["note_count"] == 0
    post = note("  <west> & garden  ")
    path = f"{ROOT}/{pid}/notes?review=replies&q=Pine"
    for _ in range(2):
        result = web.post(path, data=post)
        assert result.status_code == 303
        assert result.headers["location"] == (
            f"{ROOT}/review-work?review=replies&q=Pine&prospect_id={pid}&history=note#prospect-history-heading"
        )
    page = web.get(result.headers["location"])
    assert page.context["history"]["note_count"] == 1
    assert "&lt;west&gt; &amp; garden" in page.text and "<west>" not in page.text
    assert page.context["history"]["contact_count"] == 1
    assert db.one("SELECT body FROM prospect_notes")[0] == "<west> & garden"
    audit_rows = db.all_("SELECT * FROM audit_log WHERE entity_type='prospect_note'")
    assert len(audit_rows) == 1 and "garden" not in audit_rows[0]["diff_json"]
    assert snapshot(pid) == before
    assert web.post(path, data=post | {"body": "different"}).status_code == 409


def test_multiple_corrections_are_separate_and_scoped_to_one_prospect(desk):
    web, pid, other = desk
    form = note()
    source = commands.add_note(pid, **form)
    url = f"{ROOT}/{pid}/notes/{source}/correct?board=1&q=Pine&specialty=re"
    original = web.get(url)
    assert original.context["original"]["body"] == form["body"]
    assert "no-store" in original.headers["cache-control"]
    for body in ("Morning access", "Use the north gate instead"):
        change = note(body)
        for _ in range(2):
            saved = web.post(url, data=change)
            assert saved.status_code == 303
            assert (
                saved.headers["location"]
                == f"{ROOT}/{pid}?board=1&q=Pine&specialty=re&history=note#prospect-history-heading"
            )
    events = history.page(pid, kind="note")["events"]
    assert [e.label for e in events] == ["Correction", "Correction", "Internal note"]
    assert all(f"corrects note #{source}" in e.title for e in events[:2])
    assert events[-1].notes == form["body"]
    assert history.page(pid, kind="contact")["events"] == []
    assert web.post(f"{ROOT}/{other}/notes", data=form).status_code == 409
    assert web.post(url, data=form).status_code == 409
    foreign = f"{ROOT}/{other}/notes/{source}/correct"
    assert web.get(foreign).status_code == web.post(foreign, data=note()).status_code == 404
    assert history.page(other)["events"] == []
    assert db.one("SELECT count(*) FROM audit_log WHERE entity_type='prospect_note'")[0] == 3
    with pytest.raises(sqlite3.IntegrityError):
        db.run(
            """INSERT INTO prospect_notes(prospect_id,body,correction_of_id,operation_key,request_digest)
               VALUES (?,'Wrong property',?,?,'fixture')""",
            (other, source, uuid.uuid4().hex),
        )


def test_notes_allowed_after_handoff_and_hold_without_changing_them(desk):
    web, pid, other = desk
    cid = db.run("INSERT INTO clients(name) VALUES ('Listing agent')")
    project = db.run("INSERT INTO projects(title,client_id) VALUES ('Pine',?)", (cid,))
    db.run(
        """INSERT INTO prospect_handoffs(prospect_id,client_id,project_id,operation_key,
           request_digest,prospect_snapshot,photography_need,task_disposition)
           VALUES (?,?,?,?,'fixture','{}','Twilight photos','none')""",
        (pid, cid, project, uuid.uuid4().hex),
    )
    db.run(
        """INSERT INTO prospect_outreach_preferences(prospect_id,mode,reason,version,last_command_digest)
           VALUES (?,'stopped','Requested',1,'fixture')""",
        (other,),
    )
    for target in (pid, other):
        before = snapshot(target)
        response = web.post(f"{ROOT}/{target}/notes", data=note())
        assert response.status_code == 303
        assert snapshot(target) == before
        assert history.page(target)["note_count"] == 1


def test_receipt_is_atomic_under_simultaneous_submissions_and_audit_failure(desk, monkeypatch):
    _, pid, _ = desk
    args = note()
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: commands.add_note(pid, **args), range(2)))
    assert ids[0] == ids[1]

    def fail(*args, **kwargs):
        raise RuntimeError("Synthetic audit failure")

    monkeypatch.setattr(audit, "log", fail)
    with pytest.raises(RuntimeError, match="Synthetic audit failure"):
        commands.add_note(pid, correction_of_id=ids[0], **note("Changed"))
    assert history.page(pid)["note_count"] == 1
    assert db.one("SELECT count(*) FROM audit_log WHERE entity_type='prospect_note'")[0] == 1


def test_note_validation_and_return_paths(desk):
    web, pid, other = desk
    path = f"{ROOT}/{pid}/notes"
    with closing(TestClient(app, follow_redirects=False)) as anon:
        assert anon.post(path, data=note()).status_code in (302, 303, 401, 403)
    for body in ("   ", "x" * 4001, "x\0y"):
        invalid = web.post(path, data=note(body))
        assert invalid.status_code == 400
        assert invalid.context["body"] == body
    assert web.post(path, data=note() | {"operation_key": "short"}).status_code == 400
    assert web.post(f"{ROOT}/9999/notes", data=note()).status_code == 404
    assert web.post(path + "/9999/correct", data=note()).status_code == 404
    assert web.get(path + "/" + "9" * 25 + "/correct").status_code == 422
    assert not history.page(pid)["events"]
    response = web.post(
        path + f"?review=invalid&review_origin={other}&q=https://example.test",
        data=note("x" * 4000),
    )
    assert response.headers["location"] == f"{ROOT}/{pid}?history=note#prospect-history-heading"
    assert history.page(pid)["note_count"] == 1 and not history.page(other)["events"]


def test_history_stays_bounded_with_same_second_notes_and_corrections(desk):
    _, pid, other = desk
    with db.tx() as con:
        con.executemany(
            """INSERT INTO prospect_notes(prospect_id,body,operation_key,request_digest,recorded_at)
               VALUES (?,?,?,'fixture','2036-02-29 22:05:00')""",
            [(pid, str(n), uuid.uuid4().hex) for n in range(52)],
        )
    newest = history.page(pid, kind="note")
    older = history.page(pid, kind="note", before=newest["older"])
    assert [int(n.notes) for n in newest["events"] + older["events"]] == list(reversed(range(52)))
    assert not older["older"]
    assert history.page(other, before=newest["older"])["notice"]
    assert history.page(pid, kind="contact", before=newest["older"])["notice"]
    with pytest.raises(rules.ActivityError):
        commands.add_note(pid, correction_of_id=-1, **note())


def test_upgrading_preserves_old_research_and_repeated_startup_keeps_notes(tmp_path, monkeypatch):
    source = db.MIGRATIONS_DIR
    baseline = tmp_path / "before-notes"
    baseline.mkdir()
    for path in source.glob("*.sql"):
        if path.name < "094_":
            shutil.copy(path, baseline / path.name)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "upgrade.db")
    monkeypatch.setattr(db, "MIGRATIONS_DIR", baseline)
    db.migrate()
    pid = prospect("Existing studio")
    before = dict(db.one("SELECT * FROM prospects WHERE id=?", (pid,)))
    monkeypatch.setattr(db, "MIGRATIONS_DIR", source)
    db.migrate()
    assert not history.page(pid)["events"]
    saved = commands.add_note(pid, **note())
    db.migrate()
    assert dict(db.one("SELECT * FROM prospects WHERE id=?", (pid,))) == before
    assert [event.source_id for event in history.page(pid)["events"]] == [saved]
    assert (
        db.one("SELECT count(*) FROM schema_migrations WHERE name='094_prospect_notes.sql'")[0] == 1
    )
    assert not db.all_("PRAGMA foreign_key_check")
