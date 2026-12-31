"""Manual gallery mail stays attributable, including interrupted SMTP calls."""

import smtplib
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db, mailer
from tests.gallery_forms import gallery_form
from tests.test_project_workflows import save, visit
from tests.test_project_workflows import studio as studio

pytestmark = pytest.mark.integration


@pytest.fixture
def gallery(studio, monkeypatch):
    s = studio
    s.gid = db.run(
        """INSERT INTO galleries (slug,title,pin,published,project_id,client_id)
                  VALUES ('mail-test','Daylight set','8755',1,?,?)""",
        (s.a, s.cid),
    )
    db.run("UPDATE projects SET gallery_id=? WHERE id=?", (s.gid, s.a))
    s.gallery_url = f"/admin/galleries/{s.gid}"
    s.workspace = f"/admin/studio/projects/{s.a}"
    s.sent = []
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda *args: s.sent.append(args))
    return s


def data(s, kind="final"):
    return gallery_form(
        s.web,
        s.gid,
        to="agent@example.org",
        subject="Daylight",
        message="Private body",
        email_kind=kind,
    )


def submit(s, d):
    return s.web.post(s.gallery_url + "/email", data=d)


def test_simultaneous_submit_and_deliberate_resend(gallery):
    s = gallery
    d = data(s)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: submit(s, d).status_code, range(2)))
    assert sorted(results) == [303, 409]
    assert len(s.sent) == 1
    assert submit(s, d).status_code == 409
    next_form = data(s, "proofing")
    assert submit(s, dict(next_form, reviewed="")).status_code == 409
    assert submit(s, next_form).status_code == 303
    assert len(s.sent) == 2
    attempts = db.all_("SELECT * FROM gallery_mail_attempts ORDER BY id")
    assert [x["kind"] for x in attempts] == ["final", "proofing"]
    assert all(x["outcome"] == "accepted" and x["email_log_id"] for x in attempts)
    assert "Private body" not in str([dict(x) for x in attempts])
    assert db.one("SELECT COUNT(*) FROM emails_log WHERE project_id=?", (s.a,))[0] == 2
    assert "Accepted by mail server" in s.web.get(s.workspace).text


def test_unknown_after_mailer_return_stops_replay(gallery):
    s = gallery
    db.run("""CREATE TRIGGER fail_log BEFORE INSERT ON emails_log
              BEGIN SELECT RAISE(ABORT,'log offline'); END""")
    d = data(s)
    assert submit(s, d).status_code == 503
    assert submit(s, d).status_code == 409
    assert len(s.sent) == 1
    assert tuple(db.one("SELECT outcome, email_log_id FROM gallery_mail_attempts")) == (
        "unknown",
        None,
    )
    assert not db.one("SELECT 1 FROM emails_log")
    assert "Outcome unknown" in s.web.get(s.workspace).text


@pytest.mark.parametrize(
    "error,outcome",
    [(smtplib.SMTPDataError(550, b"refused"), "rejected"), (TimeoutError(), "unknown")],
)
def test_rejected_or_uncertain(gallery, monkeypatch, error, outcome):
    s = gallery

    def fail(*args):
        # The independent connection can write while SMTP is running.
        db.run("UPDATE projects SET notes='during send' WHERE id=?", (s.a,))
        raise error

    monkeypatch.setattr(mailer, "send", fail)
    d = data(s)
    assert submit(s, dict(d, email_kind="invented")).status_code == 400
    assert submit(s, dict(d, submission_id="")).status_code == 409
    assert submit(s, d).status_code == 502
    assert db.one("SELECT outcome FROM gallery_mail_attempts")[0] == outcome
    assert not db.one("SELECT 1 FROM emails_log")


def test_galleries_keep_distinct_identity_and_history(gallery):
    s = gallery
    db.run(
        """INSERT INTO galleries(slug,title,pin,project_id)
              VALUES ('twilight-set','Twilight set','',?)""",
        (s.a,),
    )
    db.run(
        """INSERT INTO emails_log(project_id,doc_id,doc_kind,to_email,subject)
              VALUES (?,?,'other','example@example.org','Final edits delivered')""",
        (s.a, s.gid),
    )
    page = s.web.get(s.workspace).text
    assert "Primary gallery" in page and "Additional gallery" in page
    assert page.count("No verified history") == 2
    d = data(s)
    db.run("UPDATE galleries SET project_id=? WHERE id=?", (s.b, s.gid))
    assert submit(s, d).status_code == 409 and not s.sent
    assert "Review conflicting gallery links" in s.web.get(s.workspace).text
    assert 'id="g-send-email"' not in s.web.get(s.gallery_url).text
    assert "8755" not in s.web.get(s.workspace + "/delivery-check").text
    db.run("UPDATE projects SET gallery_id=NULL WHERE id=?", (s.a,))
    assert submit(s, d).status_code == 409 and not s.sent
    assert submit(s, data(s)).status_code == 303
    assert not db.one("SELECT 1 FROM gallery_mail_attempts WHERE project_id=?", (s.a,))
    assert "Accepted by mail server" in s.web.get(f"/admin/studio/projects/{s.b}").text


def test_final_send_offers_the_next_real_action(gallery):
    s = gallery
    assert submit(s, data(s)).status_code == 303
    assert "Review closeout" in s.web.get(s.gallery_url).text
    bid = visit(s)
    assert save(s).status_code == 303
    page = s.web.get(s.gallery_url).text
    assert "Review shoot" in page and 'name="email_kind" form="gallery-email"' in page
    db.run("UPDATE bookings SET start_utc='2020-06-10',end_utc='2020-06-11' WHERE id=?", (bid,))
    assert "Review task" in s.web.get(s.gallery_url).text
    assert len(s.sent) == 1


def test_project_activity_uses_one_verified_event_per_attempt_and_no_subject_guessing(gallery):
    s = gallery
    assert submit(s, data(s, "proofing")).status_code == 303
    assert submit(s, data(s, "final")).status_code == 303
    db.run("""UPDATE gallery_mail_attempts SET started_at='2034-02-01 01:00:00',
              finished_at='2034-02-01 01:01:00'""")
    db.run(
        """INSERT INTO emails_log(project_id,doc_id,doc_kind,to_email,subject,created_at)
              VALUES (?,?,'other','agent@example.test','Final edits delivered','2034-02-01 00:02:00')""",
        (s.a, s.gid),
    )
    before = len(s.sent)
    page = s.web.get(s.workspace)
    newest, proof, older = page.context["timeline"]
    assert newest["kind"] == proof["kind"] == "gallery"
    assert newest["text"] == "Final email · Daylight set · Accepted by mail server"
    assert proof["text"] == "Proofing email · Daylight set · Accepted by mail server"
    assert proof["ts"] == "2034-02-01 01:01:00"
    assert proof["url"] != newest["url"]
    for event in (newest, proof):
        assert f'id="{event["url"][1:]}"' in page.text
        assert f'href="{event["url"]}"' in page.text
    assert older["kind"] == "email" and "Final edits delivered" in older["text"]
    assert len(page.context["emails"]) == 3
    assert "Private body" not in page.text and len(s.sent) == before


def test_gallery_activity_keeps_unknown_and_rejected_separate_from_send_evidence(gallery):
    s = gallery
    for outcome in ("unknown", "rejected"):
        db.run(
            """INSERT INTO gallery_mail_attempts
                  (submission_id, gallery_id, project_id, client_id, kind, outcome, started_at)
                  VALUES (lower(hex(randomblob(16))),?,?,?,'delivery',?,'2034-04-01 02:00:00')""",
            (s.gid, s.a, s.cid, outcome),
        )
    page = s.web.get(s.workspace)
    refused, uncertain = page.context["timeline"]
    assert refused["text"].endswith("Rejected by mail server")
    assert "Outcome unknown" in uncertain["text"]
    assert uncertain["ts"] == "2034-04-01 02:00:00"
    assert not s.sent and not db.one("SELECT 1 FROM emails_log")
    assert not s.web.get(f"/admin/studio/projects/{s.b}").context["timeline"]
    db.run("UPDATE galleries SET project_id=? WHERE id=?", (s.b, s.gid))
    for pid in (s.a, s.b):
        assert not s.web.get(f"/admin/studio/projects/{pid}").context["timeline"]


def test_changed_ownership_and_mismatched_logs_do_not_relabel_messages(gallery):
    s = gallery
    assert submit(s, data(s, "delivery")).status_code == 303
    db.run("UPDATE emails_log SET doc_id=999 WHERE project_id=?", (s.a,))
    assert {e["kind"] for e in s.web.get(s.workspace).context["timeline"]} == {"email", "gallery"}
    db.run("UPDATE galleries SET project_id=? WHERE id=?", (s.b, s.gid))
    page = s.web.get(s.workspace)
    assert [e["kind"] for e in page.context["timeline"]] == ["email"]
    assert "Daylight set" not in page.text
