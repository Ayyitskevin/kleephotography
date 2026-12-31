"""A repeat client can have two listings without sharing their appointments."""

from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app import booking_links, config, db, jobs, scheduling
from app.main import app
from app.public import scheduling as public
from tests.test_pay_to_book import _SECRET, _a_slot, _checkout_completed, _signed_event

pytestmark = pytest.mark.integration


@pytest.fixture
def studio(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "bookings.db")
    db.migrate()
    web = TestClient(app, client=("192.0.2.62", 50000), follow_redirects=False)
    assert web.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 303
    eid = db.run("""INSERT INTO event_types(slug,name,creates_notion_session,duration_min,
         min_notice_hours,booking_window_days) VALUES ('listing-shoot','Listing',1,60,0,60)""")
    for wd in range(7):
        db.run(
            "INSERT INTO availability_rules(event_type_id,weekday,start_min,end_min) VALUES (?,?,540,1020)",
            (eid, wd),
        )
    cid = db.run(
        "INSERT INTO clients(name,email,phone) VALUES ('Alex','agent@example.org','8285550100')"
    )
    a, b = [
        db.run("INSERT INTO projects(client_id,title) VALUES (?,?)", (cid, addr))
        for addr in ("Hill House", "River House")
    ]
    return SimpleNamespace(
        web=web,
        et=db.one("SELECT * FROM event_types WHERE id=?", (eid,)),
        client=cid,
        a=a,
        b=b,
        schedule=f"/admin/scheduling/projects/{b}/schedule",
    )


def issue(s):
    r = s.web.post(s.schedule, data={"event_type_id": s.et["id"]})
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
    path = urlsplit(r.context["link"]).path
    assert path in r.text
    assert path not in s.web.get(s.schedule).text
    return path


def submit(s, path="/book/listing-shoot", **kwargs):
    return s.web.post(
        path,
        data={
            "name": "Alex",
            "email": "AGENT@example.org",
            "start": _a_slot(s.et),
            "venue_address": "River House",
            **kwargs,
        },
    )


def latest():
    return db.one("SELECT * FROM bookings ORDER BY id DESC LIMIT 1")


@pytest.mark.parametrize("delay", [False, True])
def test_targeted_booking_survives_reschedule_and_delayed_confirmation(studio, monkeypatch, delay):
    s = studio
    assert s.schedule in s.web.get(f"/admin/studio/projects/{s.b}").text
    path = issue(s)
    for headers in ({}, {"hx-request": "true"}):
        page = s.web.get(path, headers=headers)
        assert page.context["form_action"] == path and path in page.text
        assert "River House" not in page.text and "agent@example.org" not in page.text
    assert submit(s, path, email="other@example.org").status_code == 409
    assert not latest()
    with monkeypatch.context() as patch:
        if delay:
            patch.setattr(jobs, "run_now", lambda ids: None)
        assert submit(s, path).status_code == 303
    old = latest()
    assert old["project_id"] == (None if delay else s.b)
    assert s.web.get(path).status_code == 410
    assert submit(s, path).status_code == 410
    assert (
        s.web.post(f"/booking/{old['token']}/reschedule", data={"start": _a_slot(s.et)}).status_code
        == 303
    )
    b = latest()
    booking_links.link(old["id"])
    booking_links.link(b["id"])
    assert (b["client_id"], b["project_id"], b["reschedule_of"]) == (s.client, s.b, old["id"])
    assert db.one("SELECT booking_id FROM project_booking_invites")[0] == b["id"]
    assert db.one("SELECT COUNT(*) FROM projects WHERE client_id=?", (s.client,))[0] == 2
    assert db.one("SELECT shoot_date FROM projects WHERE id=?", (s.a,))[0] is None
    assert (
        db.one("SELECT converted_project_id FROM inquiries WHERE id=?", (b["inquiry_id"],))[0]
        == s.b
    )


@pytest.mark.parametrize("change", ["revoke", "expire", "archive", "client", "event"])
def test_stale_link_cannot_claim_a_slot(studio, change):
    s = studio
    path = issue(s)
    if change == "revoke":
        iid = db.one("SELECT id FROM project_booking_invites")[0]
        assert s.web.post(f"/admin/scheduling/projects/{s.b}/revoke/{iid}").status_code == 303
    elif change == "expire":
        db.run("UPDATE project_booking_invites SET expires_at=datetime('now','-1 day')")
    elif change == "archive":
        db.run("UPDATE projects SET status='archived' WHERE id=?", (s.b,))
    elif change == "client":
        db.run("UPDATE clients SET email='changed@example.org' WHERE id=?", (s.client,))
    else:
        db.run("INSERT INTO event_types(slug,name,duration_min) VALUES('other','Other',60)")
        path = path.replace("listing-shoot", "other")
    assert s.web.get(path).status_code == submit(s, path).status_code == 410
    assert not latest()


@pytest.mark.parametrize("choice", ["project", "client", "new"])
def test_public_contact_match_needs_an_explicit_current_choice(studio, choice):
    s = studio
    db.run("INSERT INTO clients(name,phone) VALUES ('Other agent','8285550181')")
    assert submit(s, phone="+1 (828) 555-0181").status_code == 303
    b = latest()
    assert b["status"] == "confirmed" and not b["inquiry_id"] and not b["client_id"]
    url = f"/admin/scheduling/booking/{b['id']}/link"
    assert url in s.web.get("/admin/scheduling/bookings").text
    page = s.web.get(url)
    assert all(needle in page.text for needle in ("Hill House", "River House", "Other agent"))
    data = {
        "choice": {"project": f"project:{s.b}", "client": f"client:{s.client}", "new": "new"}[
            choice
        ],
        "review_key": page.context["review_key"],
    }
    db.run("UPDATE projects SET status='archived' WHERE id=?", (s.a,))
    assert s.web.post(url, data=data).status_code == 409
    data["review_key"] = s.web.get(url).context["review_key"]
    assert s.web.post(url, data={**data, "choice": f"project:{s.a}"}).status_code == 409
    assert s.web.post(url, data=data).status_code == 303
    assert s.web.post(url, data=data).status_code == 409
    b = latest()
    assert b["project_id"] and (b["project_id"] == s.b) == (choice == "project")
    assert (b["client_id"] == s.client) == (choice != "new")
    assert db.one("SELECT phone FROM clients WHERE id=?", (s.client,))[0] == "8285550100"
    assert (
        db.one("SELECT converted_project_id FROM inquiries WHERE id=?", (b["inquiry_id"],))[0]
        == b["project_id"]
    )
    assert url not in s.web.get("/admin/scheduling/bookings").text


def test_hold_only_links_on_payment(studio, monkeypatch):
    s = studio
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(config, "STRIPE_SECRET_KEY", "sk_test")
    session = SimpleNamespace(
        id="cs_wh",
        url="https://checkout.stripe.test/pay",
        status="open",
        amount_total=15000,
        currency="usd",
    )
    monkeypatch.setattr(public.stripe.checkout.Session, "create", lambda **kw: session)
    db.run("UPDATE event_types SET booking_fee_cents=15000 WHERE id=?", (s.et["id"],))
    path = issue(s)
    assert submit(s, path).status_code == 303
    hold = latest()
    assert hold["status"] == "pending_payment" and hold["project_id"] is None
    assert s.web.get(path).status_code == 410
    event = _checkout_completed("evt_listing_paid", hold["id"], 15000)
    assert _signed_event(s.web, event).status_code == 200
    assert _signed_event(s.web, event).json()["duplicate"]
    assert latest()["project_id"] == s.b
    assert db.one("SELECT COUNT(*) FROM inquiries WHERE converted_project_id=?", (s.b,))[0] == 1


def test_cancelled_review_and_anonymous_admin_access(studio):
    s = studio
    assert submit(s).status_code == 303
    b = latest()
    url = f"/admin/scheduling/booking/{b['id']}/link"
    for path in (s.schedule, url):
        guest = TestClient(app, follow_redirects=False)
        assert guest.get(path).headers["location"] == "/admin/login"
        assert guest.post(path).headers["location"] == "/admin/login"
    key = s.web.get(url).context["review_key"]
    assert scheduling.cancel(b["token"])
    assert s.web.post(url, data={"choice": "new", "review_key": key}).status_code == 409
    assert latest()["inquiry_id"] is None


def test_project_choice_is_also_the_session_identity(studio, monkeypatch):
    from app import notion_sync

    s = studio
    db.run("UPDATE projects SET notion_page_id='hill-session' WHERE id=?", (s.a,))
    db.run("UPDATE projects SET notion_page_id='river-session' WHERE id=?", (s.b,))
    monkeypatch.setattr(config, "NOTION_TOKEN", "stub")
    monkeypatch.setattr(config, "NOTION_SESSIONS_DB", "stub")
    monkeypatch.setattr(notion_sync, "sync_booking", lambda bid: None)
    created = []
    monkeypatch.setattr(notion_sync, "_create_page", lambda *a: created.append(a))
    assert submit(s, email="agent@example.org").status_code == 303
    b = latest()
    assert b["notion_session_id"] is None and not created
    url = f"/admin/scheduling/booking/{b['id']}/link"
    key = s.web.get(url).context["review_key"]
    assert s.web.post(url, data={"choice": f"project:{s.b}", "review_key": key}).status_code == 303
    assert latest()["notion_session_id"] == "river-session" and not created


@pytest.mark.parametrize("manual", [False, True])
def test_cancellation_updates_only_the_scheduled_date(studio, manual):
    s = studio
    assert submit(s, issue(s)).status_code == 303
    assert db.one("SELECT shoot_date FROM projects WHERE id=?", (s.b,))[0]
    if manual:
        db.run("UPDATE projects SET shoot_date='2031-03-01' WHERE id=?", (s.b,))
    assert scheduling.cancel(latest()["token"])
    assert db.one("SELECT shoot_date FROM projects WHERE id=?", (s.b,))[0] == (
        "2031-03-01" if manual else None
    )
