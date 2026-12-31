"""Public intake: one recipient per address, one lead per submission, no slow SMTP
inside the request. Each test here failed against the code it replaced."""

import json

import pytest
from fastapi.testclient import TestClient

from app import config, db, inquiry_notify, jobs, mailer, security
from app.main import app
from app.validation import one_line, valid_email
from tests.jobtest import freeze_job_pool

THREE = "a@victim1.example, b@victim2.example, c@victim3.example"


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        THREE,
        "a@x.example,b",
        "a@x.example;b@y.example",
        "Kevin <a@x.example>",
        '"a"@x.example',
        "a@x.example\x00",
        "a@x.example\nBcc:b@y.example",
        "a" * 250 + "@x.example",
        "a@localhost",
    ],
)
def test_only_one_plain_mailbox_is_an_email(value):
    assert not valid_email(value)


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    ["a@b.co", "first.last+tag@sub.example.co.uk", "o'neil@x.example", "josé@exämple.example"],
)
def test_ordinary_addresses_pass(value):
    assert valid_email(value)


@pytest.mark.unit
def test_one_line_makes_a_name_safe_for_a_subject():
    assert one_line("  Sam\r\nBcc: x \t Lee ") == "Sam Bcc: x Lee"
    assert len(one_line("x" * 5000)) == 200


@pytest.fixture
def web(monkeypatch):
    db.migrate()
    freeze_job_pool(monkeypatch)
    monkeypatch.setattr(config, "GMAIL_USER", "studio@example.com")
    monkeypatch.setattr(mailer, "configured", lambda: True)
    db.run("DELETE FROM pin_attempts WHERE gallery_id<0")
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    db.run("DELETE FROM pin_attempts WHERE gallery_id<0")


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, **kw: sent.append((to, body)))
    return sent


def _contact(web, **over):
    data = {"name": "Sam", "email": "sam@intake.example", "message": "Hello", **over}
    return web.post("/contact", data=data)


def _leads(email):
    return db.all_("SELECT * FROM inquiries WHERE email=? ORDER BY id", (email,))


def _jobs_for(inquiry_id):
    rows = db.all_("SELECT * FROM jobs WHERE kind LIKE '%inquiry%' ORDER BY id")
    return {
        r["kind"]: r["id"] for r in rows if json.loads(r["payload"]) == {"inquiry_id": inquiry_id}
    }


@pytest.mark.integration
def test_an_address_list_is_refused_and_mails_nobody(web, outbox):
    r = _contact(web, email=THREE)
    assert r.status_code == 400
    assert not _leads(THREE) and not outbox


@pytest.mark.integration
def test_the_acknowledgement_is_queued_not_sent_in_the_request(web, outbox):
    r = _contact(web, email="queued@intake.example")
    assert r.status_code == 200 and "Thanks" in r.text
    assert not outbox
    (lead,) = _leads("queued@intake.example")
    queued = _jobs_for(lead["id"])
    assert set(queued) == {
        "inquiry_owner_email",
        "inquiry_acknowledgement",
        "notion_sync_inquiry",
    }
    jobs._execute(queued["inquiry_acknowledgement"])
    assert [to for to, _ in outbox] == ["queued@intake.example"]
    assert outbox[0][1].startswith("Hi Sam,")


@pytest.mark.integration
def test_no_acknowledgement_is_queued_without_a_mailer(web, monkeypatch):
    monkeypatch.setattr(mailer, "configured", lambda: False)
    _contact(web, email="nomailer@intake.example")
    (lead,) = _leads("nomailer@intake.example")
    assert "inquiry_acknowledgement" not in _jobs_for(lead["id"])


@pytest.mark.integration
@pytest.mark.parametrize(
    "name", ["CLAIM YOUR PRIZE http://evil.example", "visit evil.example", "word " * 30]
)
def test_a_strangers_words_are_not_forwarded(web, outbox, name):
    iid = db.run(
        "INSERT INTO inquiries (name, email, message) VALUES (?,?,?)",
        (one_line(name), "target@intake.example", "x"),
    )
    inquiry_notify.deliver_acknowledgement(iid)
    assert outbox[0][1].startswith("Hi there,")
    assert "evil" not in outbox[0][1]


@pytest.mark.integration
def test_a_failed_acknowledgement_is_retried_without_storing_the_address(web, monkeypatch):
    _contact(web, email="bounce@intake.example")
    (lead,) = _leads("bounce@intake.example")
    job_id = _jobs_for(lead["id"])["inquiry_acknowledgement"]

    def boom(*a, **k):
        raise OSError("550 bounce@intake.example unknown")

    monkeypatch.setattr(mailer, "send", boom)
    jobs._execute(job_id)
    job = db.one("SELECT status, error FROM jobs WHERE id=?", (job_id,))
    assert job["status"] == "queued"
    assert "OSError" in job["error"] and "bounce@" not in job["error"]


@pytest.mark.integration
def test_a_failed_save_leaves_no_lead_and_does_not_use_up_the_throttle(web, monkeypatch):
    real = jobs.stage

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(jobs, "stage", boom)
    for _ in range(security.INQUIRY_MAX_PER_WINDOW + 1):
        assert _contact(web, email="retry@intake.example").status_code == 500
    assert not _leads("retry@intake.example")

    monkeypatch.setattr(jobs, "stage", real)
    assert _contact(web, email="retry@intake.example").status_code == 200
    assert len(_leads("retry@intake.example")) == 1


@pytest.mark.integration
def test_a_lead_form_saves_the_lead_and_the_submission_together(web, monkeypatch):
    db.run(
        "INSERT OR IGNORE INTO forms (slug, title, kind, active) VALUES (?,?,?,1)",
        ("intake-lead", "Intake lead", "lead"),
    )
    form_id = db.one("SELECT id FROM forms WHERE slug='intake-lead'")["id"]
    data = {"name": "Lee", "email": "form@intake.example"}

    with monkeypatch.context() as m:
        m.setattr(jobs, "stage", lambda *a: (_ for _ in ()).throw(RuntimeError("disk full")))
        assert web.post("/forms/intake-lead", data=data).status_code == 500
    assert not _leads("form@intake.example")
    assert not db.all_("SELECT 1 FROM form_submissions WHERE form_id=?", (form_id,))

    assert web.post("/forms/intake-lead", data={**data, "email": THREE}).status_code == 400
    assert web.post("/forms/intake-lead", data=data).status_code == 200
    (lead,) = _leads("form@intake.example")
    (sub,) = db.all_("SELECT * FROM form_submissions WHERE form_id=?", (form_id,))
    assert sub["inquiry_id"] == lead["id"]
    assert set(_jobs_for(lead["id"])) == {"inquiry_owner_email", "notion_sync_inquiry"}
