"""Inquiry conversion through the Studio routes, with isolated SQLite and no workers."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import config, db, jobs, security
from app.admin import studio
from app.main import app

pytestmark = pytest.mark.integration
ROOT = "/admin/studio/inquiries"


@pytest.fixture
def dispatched(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "conversion.db")
    db.migrate()
    seen = []

    def dispatch(ids):
        for job_id in ids:
            # A separate reader must already see the committed job.
            row = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
            assert row["kind"] == "notion_sync_inquiry" and row["status"] == "queued"
            seen.append(json.loads(row["payload"]))

    monkeypatch.setattr(jobs, "dispatch", dispatch)
    return seen


@pytest.fixture
def admin(dispatched):
    # Keep these repeated logins out of the shared testclient rate-limit bucket.
    client = TestClient(app, client=("192.0.2.42", 50000), follow_redirects=False)
    assert client.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 303
    yield client
    client.close()


def inquiry(*, booking=False):
    return db.run(
        """INSERT INTO inquiries (name, email, business, message, created_at, kind, service, shoot_date)
           VALUES ('Chef', 'chef@fixture.example', 'Bistro', 'Spring menu', '2030-01-01', ?, ?, ?)""",
        ("booking", "Food", "2030-04-05") if booking else ("contact", None, None),
    )


def state():
    tables = {"inquiries", "clients", "projects", "proposals", "audit_log", "jobs"}
    return {
        table: db.all_(f"SELECT * FROM {db.ident(table, tables)} ORDER BY id") for table in tables
    }


def simultaneous_clicks(admin, iid, actions):
    barrier = threading.Barrier(2)
    cookies = dict(admin.cookies)

    def click(action):
        client = TestClient(app, cookies=cookies, follow_redirects=False)
        try:
            barrier.wait(timeout=10)
            return client.post(f"{ROOT}/{iid}/{action}")
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(click, actions))


@pytest.mark.parametrize("actions", [("quote", "quote"), ("client", "client"), ("quote", "client")])
def test_simultaneous_booking_clicks_claim_once(admin, dispatched, actions):
    iid = inquiry(booking=True)
    responses = simultaneous_clicks(admin, iid, actions)
    same = actions[0] == actions[1]
    assert sorted(r.status_code for r in responses) == ([303, 303] if same else [303, 409])
    if same:
        assert responses[0].headers["location"] == responses[1].headers["location"]
    rows = state()
    for table in ("clients", "projects", "audit_log", "jobs"):
        assert len(rows[table]) == 1, table
    assert dispatched == [{"inquiry_id": iid}]
    project = rows["projects"][0]
    assert project["title"] == "Food — 2030-04-05" and project["shoot_date"] == "2030-04-05"
    assert project["status"] == "inquiry_received"
    assert project["id"] == rows["inquiries"][0]["converted_project_id"]
    assert project["client_id"] == rows["inquiries"][0]["converted_client_id"]
    winner = 0 if responses[0].status_code == 303 else 1
    location = responses[winner].headers["location"]
    if actions[winner] == "quote":
        (draft,) = rows["proposals"]
        assert draft["project_id"] == project["id"]
        assert location == f"/admin/studio/proposals/{draft['id']}"
    else:
        assert not rows["proposals"]
        assert location == f"/admin/studio/projects/{project['id']}"


def test_dismiss_and_convert_cannot_both_win(admin, dispatched):
    iid = inquiry()
    quote, dismiss = simultaneous_clicks(admin, iid, ("quote", "dismiss"))
    rows = state()
    (lead,) = rows["inquiries"]
    assert dispatched == [{"inquiry_id": iid}]
    if quote.status_code == 303:
        assert dismiss.status_code == 400
        assert lead["converted_at"] and not lead["dismissed_at"]
    else:
        assert quote.status_code == 409 and dismiss.status_code == 303
        assert lead["dismissed_at"] and not lead["converted_at"]
        assert not rows["clients"] and not rows["projects"] and not rows["proposals"]


def test_quote_retry_returns_only_the_recorded_draft_and_undo_keeps_edits(admin, dispatched):
    iid = inquiry()
    url = f"{ROOT}/{iid}"
    first = admin.post(f"{url}/quote")
    (draft,) = state()["proposals"]
    assert first.headers["location"] == f"/admin/studio/proposals/{draft['id']}"
    assert draft["title"] == "Quote — Shoot" and draft["status"] == "draft"
    assert draft["intro"] == "Quote prepared from inquiry received 2030-01-01.\n\nSpring menu"
    assert draft["line_items"] == "[]" and draft["total_cents"] == 0
    db.run("UPDATE clients SET name='Edited client'")
    db.run("UPDATE projects SET title='Edited project'")
    db.run("UPDATE proposals SET intro='Edited intro'")
    db.run(
        "INSERT INTO proposals (project_id,slug,title) VALUES (?,?,'Later quote')",
        (draft["project_id"], security.new_slug()),
    )
    edited = state()
    assert draft["slug"] not in edited["audit_log"][0]["diff_json"]
    assert admin.post(f"{url}/quote").headers["location"] == first.headers["location"]
    assert admin.post(f"{url}/client").status_code == 409
    assert state() == edited and dispatched == [{"inquiry_id": iid}]

    assert admin.post(f"{url}/unconvert").headers["location"] == "/admin/studio"
    undone = state()
    for key in ("converted_at", "converted_client_id", "converted_project_id"):
        assert undone["inquiries"][0][key] is None
    for table in ("clients", "projects", "proposals"):
        assert undone[table] == edited[table]
    assert admin.post(f"{url}/unconvert").status_code == 303
    assert state() == undone
    review = admin.post(f"{url}/quote")
    decision = {
        "client_choice": str(edited["clients"][0]["id"]),
        "review_key": review.context["review_key"],
    }
    new = admin.post(f"{url}/quote", data=decision)
    assert new.headers["location"] != first.headers["location"]
    assert admin.post(f"{url}/quote", data=decision).headers["location"] == new.headers["location"]
    assert dispatched == [{"inquiry_id": iid}] * 3


@pytest.mark.parametrize("legacy", [False, True])
def test_no_guess_for_reused_proposal_id_or_preexisting_conversion(admin, legacy):
    iid = inquiry(booking=True)
    url = f"{ROOT}/{iid}/quote"
    if legacy:
        cid = db.run("INSERT INTO clients (name) VALUES ('Existing')")
        pid = db.run("INSERT INTO projects (client_id,title) VALUES (?,'Existing')", (cid,))
        db.run(
            "UPDATE inquiries SET converted_at=datetime('now'), converted_client_id=?, "
            "converted_project_id=? WHERE id=?",
            (cid, pid, iid),
        )
    else:
        assert admin.post(url).status_code == 303
        pid = db.one("SELECT project_id FROM proposals")["project_id"]
        db.run("DELETE FROM proposals")
    # SQLite can recycle the original INTEGER PRIMARY KEY on the same project.
    db.run(
        "INSERT INTO proposals (project_id,slug,title) VALUES (?,?,'Unrelated')",
        (pid, security.new_slug()),
    )
    before = state()
    assert admin.post(url).status_code == 409
    assert state() == before


def test_existing_client_and_safe_return_on_contact_retry(admin, dispatched):
    iid = inquiry()
    cid = db.run("INSERT INTO clients (name,email) VALUES ('Original','chef@fixture.example')")
    url = f"{ROOT}/{iid}/client"
    back = f"/admin/inbox?sel={iid}"
    review = admin.post(url, data={"return_to": back})
    assert review.status_code == 200 and "Original" in review.text
    decision = {"client_choice": str(cid), "review_key": review.context["review_key"]}
    assert admin.post(url, data={**decision, "return_to": back}).headers["location"] == back
    db.run("UPDATE clients SET email='edited@fixture.example' WHERE id=?", (cid,))
    before = state()
    retry = admin.post(url, data={**decision, "return_to": "https://fixture.example"})
    assert retry.headers["location"] == f"/admin/studio/clients/{cid}"
    assert before["clients"][0]["name"] == "Original" and not before["projects"]
    assert admin.post(f"{ROOT}/{iid}/quote").status_code == 409
    assert state() == before and dispatched == [{"inquiry_id": iid}]


@pytest.mark.parametrize("action", ["client", "quote"])
def test_only_active_inquiries_can_convert(admin, action):
    iid = inquiry()
    db.run("UPDATE inquiries SET dismissed_at=datetime('now') WHERE id=?", (iid,))
    before = state()
    assert admin.post(f"{ROOT}/{iid}/{action}").status_code == 409
    assert admin.post(f"{ROOT}/{iid + 1}/{action}").status_code == 404
    assert state() == before


@pytest.mark.parametrize(
    "route", [studio.inquiry_to_client, studio.inquiry_to_quote, studio.inquiry_unconvert]
)
def test_staging_failure_rolls_back_every_write(dispatched, monkeypatch, route):
    iid = inquiry(booking=True)
    if route is studio.inquiry_unconvert:
        studio.inquiry_to_quote(iid, request=None)
        dispatched.clear()
    before = state()
    stage = jobs.stage

    def fail_after_insert(con, kind, payload):
        stage(con, kind, payload)
        raise RuntimeError("Synthetic stage failure")

    monkeypatch.setattr(jobs, "stage", fail_after_insert)
    with pytest.raises(RuntimeError, match="Synthetic stage failure"):
        if route is studio.inquiry_unconvert:
            route(iid, "")
        else:
            route(iid, request=None)
    assert state() == before and not dispatched


def _phone_lead(phone, email=""):
    return db.run(
        """INSERT INTO inquiries (name,email,phone,kind,message)
           VALUES ('Caller',?,?,'sms','New listing')""",
        (email, phone),
    )


def test_blank_emails_never_identify_a_client(admin):
    db.run("INSERT INTO clients(name,email) VALUES ('Unrelated','')")
    for action, phone, email in (("client", "2025550110", ""), ("quote", "2025550111", "   ")):
        iid = _phone_lead(phone, email)
        assert admin.post(f"{ROOT}/{iid}/{action}").status_code == 303
        client = db.one(
            "SELECT c.* FROM clients c JOIN inquiries i ON i.converted_client_id=c.id WHERE i.id=?",
            (iid,),
        )
        assert client["phone"] == phone and client["email"] is None
    assert len(state()["clients"]) == 3


def test_phone_and_email_candidates_need_one_explicit_choice(admin, dispatched):
    phone_id = db.run("INSERT INTO clients(name,phone) VALUES ('Agent A','+1 (202) 555-0110')")
    db.run("INSERT INTO clients(name,email) VALUES ('Agent B','TEAM@fixture.example')")
    iid = _phone_lead("2025550110", "team@fixture.example")
    url = f"{ROOT}/{iid}/quote"
    before = state()
    review = admin.post(url)
    assert review.status_code == 200
    assert "Agent A" in review.text and "Agent B" in review.text
    assert "same phone" in review.text and "same email" in review.text
    assert before == state() and not dispatched
    data = {"client_choice": str(phone_id), "review_key": review.context["review_key"]}
    assert admin.post(url, data={**data, "client_choice": "123456"}).status_code == 409
    assert admin.post(f"{ROOT}/{iid}/client", data=data).status_code == 409
    assert before == state()
    result = admin.post(url, data=data)
    assert result.status_code == 303
    assert db.one("SELECT converted_client_id FROM inquiries WHERE id=?", (iid,))[0] == phone_id
    assert admin.post(url, data=data).headers["location"] == result.headers["location"]
    assert admin.post(url, data={**data, "client_choice": "new"}).status_code == 409
    assert dispatched == [{"inquiry_id": iid}] and state()["clients"] == before["clients"]


def test_shared_inbox_different_person_can_create_separately_and_stale_review_fails(admin):
    db.run("INSERT INTO clients(name,email) VALUES ('Agent A','chef@fixture.example')")
    iid = inquiry()
    url = f"{ROOT}/{iid}/client"
    page = admin.post(url)
    assert page.status_code == 200 and "Create a separate client" in page.text
    data = {"client_choice": "new", "review_key": page.context["review_key"]}
    db.run("UPDATE clients SET name='New contact'")
    before = state()
    assert admin.post(url, data=data).status_code == 409
    assert state() == before
    data["review_key"] = admin.post(url).context["review_key"]
    assert admin.post(url, data=data).status_code == 303
    assert len(state()["clients"]) == 2
    assert admin.post(url, data=data).status_code == 303
    assert len(state()["clients"]) == 2
