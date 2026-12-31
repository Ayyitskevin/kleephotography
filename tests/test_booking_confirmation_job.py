"""A booking change and the messages about it commit together.

They used to be two steps: commit the booking, then send the emails and calendar
invite inline. A process that died in between left a client who had booked, and
maybe paid, with no confirmation, and nothing ever came back for it: Stripe's
redelivery of the same event is answered as a duplicate. These drive that gap.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app import booking_notify, config, db, jobs, scheduling
from app.admin import scheduling as admin_scheduling
from app.main import app
from tests.jobtest import freeze_job_pool
from tests.test_pay_to_book import (
    _SECRET,
    _a_slot,
    _book,
    _checkout_completed,
    _held_booking,
    _signed_event,
    event_type,  # noqa: F401 — pytest fixture
)

pytestmark = pytest.mark.integration


@pytest.fixture
def client(monkeypatch):
    freeze_job_pool(monkeypatch)
    # event_type deletes its bookings and SQLite reuses the ids, so an earlier
    # test's job would look like this one's.
    db.run("DELETE FROM jobs WHERE kind IN ('booking_confirmation', 'booking_cancellation')")
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", _SECRET)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def crash(monkeypatch):
    """The process dies right after commit: nothing staged gets to run."""
    monkeypatch.setattr(jobs, "run_now", lambda job_ids: None)


@pytest.fixture
def confirmed(monkeypatch):
    sent = []
    monkeypatch.setattr(booking_notify, "confirm", sent.append)
    return sent


def _confirmations(booking_id):
    rows = db.all_("SELECT * FROM jobs WHERE kind='booking_confirmation' ORDER BY id")
    return [r for r in rows if json.loads(r["payload"])["booking_id"] == booking_id]


def _booking(et):
    return db.one("SELECT * FROM bookings WHERE event_type_id=? ORDER BY id DESC", (et["id"],))


def test_free_booking_survives_a_crash_after_commit(client, event_type, crash, confirmed):  # noqa: F811
    assert _book(client, event_type, _a_slot(event_type)).status_code == 303
    b = _booking(event_type)
    assert confirmed == []

    (job,) = _confirmations(b["id"])
    assert job["status"] == "queued"
    jobs._execute(job["id"])
    assert confirmed == [b["id"]]


@pytest.mark.parametrize("event_type", [15000], indirect=True)
def test_paid_booking_survives_a_crash_after_commit(
    client,
    event_type,  # noqa: F811
    crash,
    confirmed,
    monkeypatch,
):
    b = _held_booking(client, event_type, monkeypatch)
    assert _confirmations(b["id"]) == [], "an unpaid hold must not queue a confirmation"

    event = _checkout_completed("evt_bk_crash", b["id"], 15000)
    assert _signed_event(client, event).json() == {"ok": True}
    # Stripe redelivers. It is a duplicate, so the queued row is the only way back.
    assert _signed_event(client, event).json().get("duplicate") is True
    assert confirmed == []

    (job,) = _confirmations(b["id"])
    jobs._execute(job["id"])
    assert confirmed == [b["id"]]


@pytest.mark.parametrize("event_type", [15000], indirect=True)
def test_payment_and_confirmation_roll_back_together(
    client,
    event_type,  # noqa: F811
    monkeypatch,
):
    b = _held_booking(client, event_type, monkeypatch)

    def fail(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(jobs, "stage", fail)
    with pytest.raises(RuntimeError):
        _signed_event(client, _checkout_completed("evt_bk_rollback", b["id"], 15000))

    # Nothing kept, so Stripe's retry finds the hold and applies it properly.
    assert _booking(event_type)["status"] == "pending_payment"
    assert not db.one("SELECT 1 FROM booking_payments WHERE booking_id=?", (b["id"],))


def test_reschedule_survives_a_crash_after_commit(
    client,
    event_type,  # noqa: F811
    crash,
    confirmed,
    monkeypatch,
):
    _book(client, event_type, _a_slot(event_type))
    old = _booking(event_type)
    r = client.post(
        f"/booking/{old['token']}/reschedule",
        data={"start": _a_slot(event_type), "tz": ""},
        follow_redirects=False,
    )
    assert r.status_code == 303
    new = _booking(event_type)
    assert new["reschedule_of"] == old["id"]

    (job,) = _confirmations(new["id"])
    jobs._execute(job["id"])
    assert confirmed == [new["id"]]


def test_confirmation_does_not_wait_for_the_pool(client, event_type, confirmed):  # noqa: F811
    """The pool is frozen here, as it effectively is behind a batch of transcodes."""
    _book(client, event_type, _a_slot(event_type))
    b = _booking(event_type)
    assert confirmed == [b["id"]]
    assert _confirmations(b["id"])[0]["status"] == "done"


def test_a_failing_confirmation_is_retried_not_shown_to_the_client(
    client,
    event_type,  # noqa: F811
    monkeypatch,
):
    def fail(booking_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(booking_notify, "confirm", fail)
    assert _book(client, event_type, _a_slot(event_type)).status_code == 303
    (job,) = _confirmations(_booking(event_type)["id"])
    assert job["status"] == "queued" and job["next_attempt_at"]


def test_run_now_never_raises_and_releases_the_job(monkeypatch):
    def locked(job_id):
        raise db.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jobs, "_claim", locked)
    jobs.run_now([987654])
    assert 987654 not in jobs._inflight


def test_shoot_intake_commits_with_the_booking(client, event_type, crash):  # noqa: F811
    db.run("UPDATE event_types SET creates_notion_session=1 WHERE id=?", (event_type["id"],))
    et = db.one("SELECT * FROM event_types WHERE id=?", (event_type["id"],))
    r = client.post(
        f"/book/{et['slug']}",
        data={
            "name": "Test Client",
            "email": "intake@example.com",
            "start": _a_slot(et),
            "tz": "",
            "venue_address": " 12 Main St ",
            "dish_count": "8",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    b = _booking(et)
    assert (b["venue_address"], b["dish_count"], b["parking_notes"]) == ("12 Main St", "8", "")


@pytest.mark.parametrize("dies_in", ["inquiry", "project"])
def test_a_rerun_does_not_duplicate_crm_rows(client, event_type, crash, monkeypatch, dies_in):  # noqa: F811
    """Kill the job on the write that links the new row back to the booking."""
    email = f"rerun-{dies_in}@example.com"
    db.run("UPDATE event_types SET creates_notion_session=1 WHERE id=?", (event_type["id"],))
    et = db.one("SELECT * FROM event_types WHERE id=?", (event_type["id"],))
    bid, _token, (job_id,) = scheduling.book(et, _a_slot(et), "Re Run", email, "", "", "")

    column = {"inquiry": "inquiry_id", "project": "project_id"}[dies_in]
    db.run(
        f"""CREATE TRIGGER die_mid_confirm BEFORE UPDATE OF {column} ON bookings
            BEGIN SELECT RAISE(ABORT, 'killed'); END"""
    )
    try:
        booking_notify.confirm(bid)
    finally:
        db.run("DROP TRIGGER die_mid_confirm")
    jobs._execute(job_id)

    b = db.one("SELECT * FROM bookings WHERE id=?", (bid,))
    try:
        assert b["inquiry_id"] and b["client_id"] and b["project_id"]
        inquiry = db.one("SELECT * FROM inquiries WHERE id=?", (b["inquiry_id"],))
        assert inquiry["converted_client_id"] == b["client_id"]
        assert inquiry["converted_project_id"] == b["project_id"]
        assert db.one("SELECT COUNT(*) n FROM inquiries WHERE email=?", (email,))["n"] == 1
        assert (
            db.one("SELECT COUNT(*) n FROM projects WHERE client_id=?", (b["client_id"],))["n"] == 1
        )
    finally:
        db.run(
            "UPDATE bookings SET inquiry_id=NULL, client_id=NULL, project_id=NULL WHERE id=?",
            (bid,),
        )
        db.run("DELETE FROM inquiries WHERE email=?", (email,))
        db.run("DELETE FROM projects WHERE client_id=?", (b["client_id"],))
        db.run("DELETE FROM clients WHERE id=?", (b["client_id"],))


def test_cancelled_booking_skips_recovered_confirmation(client, event_type, crash, monkeypatch):  # noqa: F811
    _book(client, event_type, _a_slot(event_type))
    bid = _booking(event_type)["id"]
    db.run("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    touched = []
    monkeypatch.setattr(booking_notify.gcal, "on_booking_confirmed", touched.append)
    monkeypatch.setattr(booking_notify.mailer, "configured", lambda: True)
    monkeypatch.setattr(
        booking_notify.mailer, "send", lambda *args, **kwargs: touched.append("mail")
    )
    jobs._execute(_confirmations(bid)[0]["id"])
    assert touched == []
    assert _booking(event_type)["inquiry_id"] is None


def test_a_failed_inquiry_row_still_reaches_studio(client, event_type, crash):  # noqa: F811
    """The inquiry failure is swallowed, so no later run comes back to add the client."""
    email = "no-inquiry@example.com"
    bid, _token, (job_id,) = scheduling.book(
        event_type, _a_slot(event_type), "No Inquiry", email, "", "", ""
    )
    db.run(
        """CREATE TRIGGER no_inquiry BEFORE UPDATE OF inquiry_id ON bookings
           BEGIN SELECT RAISE(ABORT, 'killed'); END"""
    )
    try:
        jobs._execute(job_id)
    finally:
        db.run("DROP TRIGGER no_inquiry")
    try:
        assert db.one("SELECT status FROM jobs WHERE id=?", (job_id,))["status"] == "done"
        b = db.one("SELECT inquiry_id, client_id FROM bookings WHERE id=?", (bid,))
        assert b["inquiry_id"] is None and b["client_id"]
    finally:
        db.run("UPDATE bookings SET client_id=NULL WHERE id=?", (bid,))
        db.run("DELETE FROM clients WHERE email=?", (email,))


@pytest.mark.parametrize("by_admin", [False, True])
def test_cancellation_survives_a_crash_after_commit(
    client,
    event_type,  # noqa: F811
    crash,
    monkeypatch,
    by_admin,
):
    _book(client, event_type, _a_slot(event_type))
    b = _booking(event_type)
    told = []
    monkeypatch.setattr(
        booking_notify, "cancelled", lambda bid, by_admin: told.append((bid, by_admin))
    )
    if by_admin:
        admin_scheduling.admin_cancel(b["id"])
    else:
        client.post(f"/booking/{b['token']}/cancel", data={"reason": "x"}, follow_redirects=False)
    assert _booking(event_type)["status"] == "cancelled"
    assert told == []

    (job,) = db.all_("SELECT * FROM jobs WHERE kind='booking_cancellation'")
    jobs._execute(job["id"])
    assert told == [(b["id"], by_admin)]

    # A second click cancels nothing, so it tells nobody again.
    assert scheduling.cancel(b["token"]) == []
    assert len(db.all_("SELECT 1 FROM jobs WHERE kind='booking_cancellation'")) == 1
