"""An owner notification is not shown as a personal reply."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "replies.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.51", 50000)) as client:
        login = client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        yield client


def _inquiry(**cols):
    base = {
        "name": "Ada",
        "email": "ada@example.test",
        "message": "Hello",
        "kind": "contact",
    }
    base.update(cols)
    keys = ", ".join(base)
    marks = ", ".join("?" * len(base))
    return db.run(f"INSERT INTO inquiries ({keys}) VALUES ({marks})", tuple(base.values()))


def test_owner_mail_is_not_called_a_reply(admin):
    bare = _inquiry()
    notified = _inquiry(
        name="Bea",
        email="bea@example.test",
        emailed=1,
        owner_email_status="delivered",
        owner_email_delivered_at="2026-12-18 12:00:00",
    )
    home = admin.get("/admin/home")
    assert "No reply recorded" in home.text
    assert "You've replied" not in home.text
    notified_page = admin.get(f"/admin/inbox?sel={notified}")
    assert "Owner notified. No reply recorded." in notified_page.text
    assert "You've replied" not in notified_page.text
    bare_page = admin.get(f"/admin/inbox?sel={bare}")
    assert "No reply recorded" in bare_page.text
    assert "Owner notified" not in bare_page.text


def test_an_outbound_message_is_the_reply(admin):
    iid = _inquiry(name="Cy", email="cy@example.test")
    db.run(
        """INSERT INTO messages (inquiry_id, direction, channel, body)
           VALUES (?, 'out', 'email', 'I can shoot Thursday.')""",
        (iid,),
    )
    page = admin.get(f"/admin/inbox?sel={iid}")
    assert "Reply recorded" in page.text
    assert "No reply recorded" not in page.text


def test_a_draft_conversion_is_not_a_reply(admin):
    cid = db.run("INSERT INTO clients (name) VALUES ('Draft Co')")
    pid = db.run(
        "INSERT INTO projects (client_id, title, status) VALUES (?, 'Draft job', 'inquiry_received')",
        (cid,),
    )
    db.run(
        """INSERT INTO proposals (project_id, slug, title, status)
           VALUES (?, 'draft-prop', 'Draft', 'draft')""",
        (pid,),
    )
    iid = _inquiry(
        name="Dee",
        email="dee@example.test",
        converted_at="2026-12-18 12:00:00",
        converted_project_id=pid,
        converted_client_id=cid,
    )
    page = admin.get(f"/admin/inbox?sel={iid}&tab=archived")
    assert "Converted to a draft. No reply recorded." in page.text


def _message(iid, direction, body, channel="sms", at="2026-01-02 12:00:00"):
    db.run(
        """INSERT INTO messages (inquiry_id,direction,channel,body,created_at)
              VALUES (?,?,?,?,?)""",
        (iid, direction, channel, body, at),
    )


def test_filter_before_preview_and_keep_original_request_after_reply(admin):
    for i in range(6):
        iid = _inquiry(name=f"Answered {i}", created_at="2025-01-01")
        _message(iid, "out", "Here is the quote", "email")
    pending = _inquiry(name="Unanswered", created_at="2026-01-01")
    home = admin.get("/admin/home").context
    assert [q["id"] for q in home["queue"]] == [pending]
    assert home["new_inquiries"] == 7 and home["reply_count"] == 1
    assert not any("Answered" in n["text"] for n in home["next_steps"])
    page = admin.get(f"/admin/inbox?sel={iid}").context
    assert [m["body"] for m in page["active"]["messages"]] == ["Hello", "Here is the quote"]
    assert page["counts"]["review"] == 1


def test_latest_inbound_wins_ties_and_followups_keep_first_wait_time(admin):
    iid = _inquiry(created_at="2025-01-01", phone="2025550110")
    _message(iid, "out", "Yes")
    _message(iid, "in", "What time?")
    _message(iid, "in", "Also, access?", at="2026-01-05 13:00:00")
    page = admin.get("/admin/inbox?tab=review").context
    assert page["active"]["reply_evidence"] == "Client replied. Review the new message."
    assert page["threads"][0]["preview"] == "Also, access?"
    assert page["threads"][0]["unread"]
    assert page["active"]["waiting_since"] == "2026-01-02 12:00:00"
    home = admin.get("/admin/home").context
    assert home["queue"][0]["evidence"] == page["active"]["reply_evidence"]
    _message(iid, "out", "At noon", at="2026-01-05 13:00:00")
    assert admin.get("/admin/home").context["reply_count"] == 0
    assert not admin.get("/admin/inbox?tab=review").context["threads"]


def test_call_is_not_a_reply_and_sms_seed_is_not_duplicated(admin):
    iid = _inquiry(kind="sms", email="", phone="2025550110", created_at="2026-01-01")
    _message(iid, "in", "Hello")
    _message(iid, "out", "Outgoing call · no answer", "call")
    page = admin.get("/admin/inbox?tab=review").context
    assert len(page["active"]["messages"]) == 2
    assert "Review call" in page["active"]["reply_evidence"]
    assert not page["active"]["is_replied"]
    assert admin.get("/admin/home").context["on_deck"][0]["action"] == "Review"


def test_new_inbound_after_conversion_routes_to_that_client_without_reopening(admin, monkeypatch):
    from app import mailer

    iid = _inquiry(created_at="2025-01-01", converted_at="2026-01-01")
    _inquiry(dismissed_at="2026-01-01")
    assert not admin.get("/admin/home").context["queue"]
    _message(iid, "in", "Can we move the shoot?")
    home = admin.get("/admin/home").context
    assert home["new_inquiries"] == 0 and home["reply_count"] == 1
    card = home["on_deck"][0]
    assert admin.get(card["url"]).context["active"]["id"] == iid
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda *a: None)
    response = admin.post(
        f"/admin/inbox/{iid}/reply",
        data={"tab": "review", "message": "Yes", "subject": "Schedule"},
        headers={"HX-Request": "true"},
    )
    assert response.headers["HX-Redirect"] == f"/admin/inbox?tab=archived&sel={iid}"
    assert not admin.get("/admin/home").context["queue"]
    assert db.one("SELECT converted_at FROM inquiries WHERE id=?", (iid,))[0] == "2026-01-01"


def test_snooze_precedes_limit_and_new_inbound_resurfaces(admin):
    ids = [_inquiry(created_at="2026-01-01") for _ in range(8)]
    admin.post("/admin/home/nudge/dismiss", data={"key": f"inq_reply:{ids[0]}"})
    page = admin.get("/admin/home").context
    assert page["reply_count"] == 7
    assert [q["id"] for q in page["queue"]] == ids[1:7]
    assert admin.get("/admin/inbox?tab=review").context["counts"]["review"] == 7
    _message(ids[0], "in", "Second question")
    assert admin.get("/admin/home").context["reply_count"] == 8


def test_review_paginates_and_stale_link_never_selects_another_client(admin):
    ids = [_inquiry(created_at="2025-01-01") for _ in range(101)]
    last = ids[-1]
    page = admin.get("/admin/inbox?tab=review&offset=100")
    assert page.context["counts"]["review"] == 101
    assert "data-thread-open" not in page.text
    opened = admin.get(f"/admin/inbox?tab=review&sel={last}&offset=100")
    assert "data-thread-open" in opened.text
    assert 'href="/admin/inbox?tab=review&amp;offset=100"' in opened.text
    assert [row["id"] for row in page.context["threads"]] == [last]
    assert admin.get(f"/admin/inbox?tab=review&sel={last}").context["active"]["id"] == last
    _message(last, "out", "Thanks for reaching out.", "email")
    stale = admin.get(f"/admin/inbox?tab=review&sel={last}")
    assert stale.context["active"] is None
    assert "data-thread-open" not in stale.text
    assert stale.context["counts"]["review"] == 100


def test_inbound_before_conversion_stays_archived_and_missing_channel_needs_review(admin):
    old = _inquiry(converted_at="2026-01-04", created_at="2025-01-01")
    _message(old, "in", "Earlier follow-up")
    missing = _inquiry(email="", phone="")
    home = admin.get("/admin/home").context
    assert [q["id"] for q in home["queue"]] == [missing]
    assert home["queue"][0]["action"] == "Review"
    assert "No email or phone" in home["queue"][0]["evidence"]


@pytest.mark.parametrize(
    "service,starter",
    [
        ("Real Estate", "Listing priorities"),
        ("Portraits", "Portrait style"),
        ("Food & Beverage", "Menu priorities"),
        ("Brand Partner (monthly retainer)", "Content goals"),
        ('<img alt="unknown">', "Project goals"),
    ],
)
def test_starters_use_only_fixed_questions_and_never_promise_a_proposal(
    admin, monkeypatch, service, starter
):
    from app import mailer

    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda *a: pytest.fail("unexpected send"))
    iid = _inquiry(service=service, message="Confidential details", name="Private customer")
    page = admin.get(f"/admin/inbox?tab=all&sel={iid}")
    choices = dict(page.context["active"]["reply_starters"])
    assert [*choices] == ["Thank them", starter, "Target date"]
    for text in choices.values():
        assert "Private customer" not in text and "Confidential" not in text and "img" not in text
    assert 'type="button" class="ib-snippet"' in page.text
    assert "within the hour" not in page.text and 'aria-label="Reply text"' in page.text
    assert f'hx-post="/admin/inbox/{iid}/reply"' in page.text and "Send reply" in page.text
    assert not db.one("SELECT 1 FROM messages")
    assert not db.one("SELECT 1 FROM emails_log")
    assert admin.get("/admin/inbox?tab=review").context["counts"]["review"] == 1


def test_requested_date_followup_and_call_get_different_questions_without_echoing_values(admin):
    iid = _inquiry(service="Real Estate", shoot_date="2037-04-10")
    url = f"/admin/inbox?sel={iid}"
    original = admin.get(url)
    assert "Draft a reply" in original.text and "Send reply" not in original.text
    options = dict(original.context["active"]["reply_starters"])
    assert "Access" in options and "Target date" not in options
    assert all("2037-04-10" not in text for text in options.values())
    _message(iid, "out", "I have a question.")
    after = admin.get(url)
    assert "Thank them" not in dict(after.context["active"]["reply_starters"])
    _message(iid, "in", "Here are the details.")
    followup = admin.get(url)
    assert list(dict(followup.context["active"]["reply_starters"])) == [
        "Acknowledge",
        "Access",
        "Listing priorities",
    ]
    _message(iid, "in", "Missed call", "call")
    assert "Call time" in dict(admin.get(url).context["active"]["reply_starters"])
    assert db.one("SELECT COUNT(*) n FROM messages")["n"] == 3


def test_manual_draft_needs_a_contact_and_never_changes_reply_state(admin, monkeypatch):
    from app import sms

    iid = _inquiry(email="", phone="2025550110", kind="sms")
    missing = _inquiry(email="", phone="")
    url = f"/admin/inbox?sel={iid}"
    phone = admin.get(url)
    assert "Texting is unavailable" in phone.text
    assert "Draft a reply" in phone.text and "Send reply" not in phone.text
    assert "data-inbox-editor" not in admin.get(f"/admin/inbox?sel={missing}").text
    monkeypatch.setattr(sms, "configured", lambda: True)
    sms_page = admin.get(url)
    assert 'name="channel" value="sms"' in sms_page.text
    assert "Send reply" in sms_page.text and "data-inbox-editor" in sms_page.text
    assert not db.one("SELECT 1 FROM messages")
    assert sms_page.context["counts"]["review"] == 2


@pytest.mark.parametrize("tab", ["all", "review", "bookings", "archived"])
def test_explicit_stale_inbox_link_never_opens_another_client(admin, tab):
    closed = "2030-03-02 13:00:00"
    archived = tab == "archived"
    other = _inquiry(kind="booking", dismissed_at=closed if archived else None)
    target = _inquiry(kind="booking", dismissed_at=None if archived else closed)
    page = admin.get(f"/admin/inbox?tab={tab}&sel={target}")
    assert [t["id"] for t in page.context["threads"]] == [other]
    assert page.context["active"] is None
    assert "data-inbox-editor" not in page.text and 'id="ib-context"' not in page.text
    destination = "all" if archived else "archived"
    assert f'href="/admin/inbox?tab={destination}&amp;sel={target}"' in page.text
    assert (
        admin.get(f"/admin/inbox?tab={destination}&sel={target}").context["active"]["id"] == target
    )
    assert admin.get(f"/admin/inbox?tab={tab}").context["active"]["id"] == other


def test_inbox_missing_thread_or_empty_tab_has_no_accidental_fallback(admin):
    target = _inquiry()
    for stale in (0, -1, 9999, 10**25):
        page = admin.get(f"/admin/inbox?sel={stale}")
        assert page.context["active"] is None and "no longer available" in page.text
        assert "data-inbox-editor" not in page.text and "Open in " not in page.text
    page = admin.get(f"/admin/inbox?tab=bookings&sel={target}")
    assert f'href="/admin/inbox?tab=all&amp;sel={target}"' in page.text
    assert page.context["counts"]["bookings"] == 0


@pytest.mark.parametrize("tab", ["all", "review", "bookings", "archived"])
def test_pinned_inquiry_does_not_strand_the_last_row_on_a_full_page(admin, tab):
    stamp = "2030-04-05 12:00:00"
    ids = [
        _inquiry(
            kind="booking", created_at=stamp, dismissed_at=stamp if tab == "archived" else None
        )
        for _ in range(102)
    ]
    ordered = ids if tab == "review" else ids[::-1]
    url = f"/admin/inbox?tab={tab}"
    page = admin.get(f"{url}&sel={ordered[-1]}")
    assert [t["id"] for t in page.context["threads"]] == [ordered[-1], *ordered[:99]]
    assert "Showing 1&ndash;99 of 102" in page.text
    assert f'href="{url}&amp;offset=99"' in page.text
    after = admin.get(f"{url}&offset=99")
    assert [t["id"] for t in after.context["threads"]] == ordered[99:]
    assert len({t["id"] for t in page.context["threads"] + after.context["threads"]}) == 102
    assert f'href="{url}&amp;offset=0"' in after.text


def test_shrinking_review_recovers_last_page_and_respects_stale_selection(admin):
    ids = [_inquiry(created_at="2030-05-06") for _ in range(101)]
    _message(ids[-1], "out", "Synthetic answer", "email")
    for offset in (100, 100000, 10**25):
        page = admin.get(f"/admin/inbox?tab=review&offset={offset}&sel={ids[-1]}")
        assert page.context["offset"] == 0
        assert len(page.context["threads"]) == 100 and page.context["active"] is None
        assert f'href="/admin/inbox?tab=all&amp;sel={ids[-1]}"' in page.text
    page = admin.get("/admin/inbox?tab=review&offset=99")
    assert [t["id"] for t in page.context["threads"]] == [ids[-2]]
    assert 'href="/admin/inbox?tab=review&amp;offset=0"' in page.text


def test_page_two_stays_selected_after_an_already_delivered_receipt(admin, monkeypatch):
    monkeypatch.setattr("app.admin.inbox.mailer.configured", lambda: True)
    old = _inquiry(created_at="2020-01-01", owner_email_delivered_at="2020-01-02")
    for _ in range(100):
        _inquiry(created_at="2030-01-01")
    url = f"/admin/inbox?tab=all&sel={old}&offset=100"
    page = admin.get(url)
    assert 'name="offset" value="100"' in page.text
    action = f"/admin/inbox/{old}/retry-owner-email"
    form = {"tab": "all", "offset": 100}
    response = admin.post(action, data=form, headers={"HX-Request": "true"})
    assert f'href="{url}" class="ib-row is-active"' in response.text
    regular = admin.post(action, data=form, follow_redirects=False)
    assert regular.headers["location"] == url
    db.run("UPDATE inquiries SET dismissed_at='2035-01-01' WHERE id=?", (old,))
    stale = admin.post(action, data=form, headers={"HX-Request": "true"})
    assert stale.headers["HX-Redirect"] == url
    assert not stale.text and not db.one("SELECT 1 FROM messages")
