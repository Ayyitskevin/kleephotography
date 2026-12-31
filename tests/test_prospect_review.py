"""Guided navigation is read-only; existing commands remain explicit and retry-safe."""

import datetime as dt
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import config, db, ratelimit
from app.admin import prospect_followups, studio
from app.main import app
from app.sales import queries

pytestmark = pytest.mark.integration
ROOT = "/admin/studio/prospects"
DAY = "2037-04-15"


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "review.db")
    monkeypatch.setattr(studio, "_today", lambda: dt.date.fromisoformat(DAY))
    db.migrate()
    ratelimit._hits.clear()
    client = TestClient(app)
    assert client.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 200
    yield client
    client.close()


def prospect(label, due=DAY):
    pid = db.run(
        "INSERT INTO prospects (business,source,qualification,business_key,contact_key) "
        "VALUES (?, 'Synthetic research', 'potential_fit', ?, '')",
        (label, label.casefold()),
    )
    if due:
        db.run(
            "INSERT INTO tasks (title,due_date,prospect_id) VALUES ('Review request',?,?)",
            (due, pid),
        )
    return pid


def counts():
    return tuple(
        db.one(f"SELECT COUNT(*) n FROM {table}")["n"]
        for table in ("audit_log", "prospect_contact_events", "tasks", "jobs", "messages")
    )


def test_auth_read_only_order_and_navigation(admin):
    first = prospect("First", "2037-04-14")
    second = prospect("Second")
    before = counts()
    anonymous = TestClient(app)
    try:
        assert anonymous.get(f"{ROOT}/review-work", follow_redirects=False).status_code in (
            302,
            303,
        )
    finally:
        anonymous.close()
    page = admin.get(f"{ROOT}/review-work")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert page.context["prospect_id"] == first and page.context["total"] == 2
    page = admin.get(page.context["next_url"])
    assert page.context["prospect_id"] == second
    assert counts() == before


@pytest.mark.parametrize(
    "review,due", [("due", DAY), ("upcoming", "2037-04-16"), ("unplanned", None)]
)
def test_navigation_wraps_both_ways_and_preserves_search(admin, review, due):
    search = "Café & Bar / menu"
    ids = [prospect(f"{search} {letter}", due) for letter in "ABC"]
    prospect("Outside this search", due)
    before = counts()
    tasks = [dict(row) for row in db.all_("SELECT * FROM tasks ORDER BY id")]
    page = admin.get(f"{ROOT}/review-work", params={"review": review, "q": search})
    assert page.context["total"] == 3 and page.context["prospect_id"] == ids[0]
    for direction, selected, position in [
        ("previous_url", ids[2], 3),
        ("previous_url", ids[1], 2),
        ("next_url", ids[2], 3),
        ("next_url", ids[0], 1),
    ]:
        target = urlsplit(page.context[direction])
        assert target.path == f"{ROOT}/review-work"
        assert parse_qs(target.query) == {
            "review": [review],
            "q": [search],
            "prospect_id": [str(selected)],
        }
        page = admin.get(page.context[direction])
        assert page.context["prospect_id"] == selected and page.context["position"] == position
        assert "Previous prospect</a>" in page.text and "Next prospect</a>" in page.text
    assert counts() == before
    assert [dict(row) for row in db.all_("SELECT * FROM tasks ORDER BY id")] == tasks


@pytest.mark.parametrize(
    "review,due", [("due", DAY), ("upcoming", "2037-04-16"), ("unplanned", None)]
)
def test_single_and_empty_queues_do_not_offer_self_navigation(admin, review, due):
    page = admin.get(f"{ROOT}/review-work", params={"review": review})
    assert page.context["total"] == 0 and page.context["position"] is None
    assert page.context["previous_url"] is None and page.context["next_url"] is None
    assert "No eligible prospects in this queue" in page.text
    pid = prospect("Only match", due)
    before = counts()
    page = admin.get(f"{ROOT}/review-work", params={"review": review})
    assert page.context["prospect_id"] == pid and page.context["position"] == 1
    assert page.context["total"] == 1
    assert page.context["previous_url"] is None and page.context["next_url"] is None
    assert "Previous prospect</a>" not in page.text and "Next prospect</a>" not in page.text
    assert "Position 1" in page.text and counts() == before


def test_removed_selection_requires_explicit_navigation_without_previous(admin):
    removed = prospect("Complete me")
    remaining = prospect("Still due")
    task = db.one("SELECT * FROM tasks WHERE prospect_id=?", (removed,))
    response = admin.post(
        f"{ROOT}/{removed}/follow-ups/{task['id']}?review=due",
        data={"action": "complete", "version": task["version"], "note": "Reviewed manually"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    before = counts()
    page = admin.get(response.headers["location"])
    assert page.context["prospect_id"] == removed and not page.context.get("prospect")
    assert page.context["position"] is None and page.context["previous_url"] is None
    assert page.context["total"] == 1 and "This prospect is no longer in this queue" in page.text
    assert "Review next eligible prospect</a>" in page.text and "data-contact-form" not in page.text
    page = admin.get(page.context["next_url"])
    assert page.context["prospect_id"] == remaining
    assert page.context["previous_url"] is None and page.context["next_url"] is None
    assert counts() == before


def test_navigation_uses_due_order_and_skips_holds_but_keeps_partial_preferences(admin):
    last = prospect("Due today")
    first = prospect("Oldest due", "2037-04-12")
    held = prospect("Held oldest", "2037-04-11")
    middle = prospect("Partially restricted", "2037-04-13")
    for pid, mode in [(held, "stopped"), (middle, "active")]:
        db.run(
            "INSERT INTO prospect_outreach_preferences "
            "(prospect_id,mode,email_blocked,reason,version,last_command_digest) "
            "VALUES (?,?,1,'Fixture restriction',1,'fixture')",
            (pid, mode),
        )
    before = counts()
    page = admin.get(f"{ROOT}/review-work")
    assert page.context["prospect_id"] == first and page.context["total"] == 3
    assert admin.get(page.context["previous_url"]).context["prospect_id"] == last
    page = admin.get(page.context["next_url"])
    assert page.context["prospect_id"] == middle and "Excluded channels: email" in page.text
    assert admin.get(page.context["previous_url"]).context["prospect_id"] == first
    page = admin.get(page.context["next_url"])
    assert page.context["prospect_id"] == last
    assert admin.get(page.context["next_url"]).context["prospect_id"] == first
    assert counts() == before


@pytest.mark.parametrize(
    "mode,until,blocked", [("stopped", None, 0), ("snoozed", DAY, 0), ("active", None, 1)]
)
def test_held_prospect_cannot_be_selected(admin, mode, until, blocked):
    pid = prospect("Held")
    db.run(
        "INSERT INTO prospect_outreach_preferences "
        "(prospect_id,mode,snoozed_until,email_blocked,sms_blocked,call_blocked,reason,version,last_command_digest) "
        "VALUES (?,?,?,?,?,?,'Fixture hold',1,'fixture')",
        (pid, mode, until, blocked, blocked, blocked),
    )
    page = admin.get(f"{ROOT}/review-work?prospect_id={pid}")
    assert page.context["total"] == 0 and not page.context.get("prospect")
    assert "data-contact-form" not in page.text


def test_live_context_after_completion_and_exact_retry(admin):
    pid = prospect("Cafe & Bar")
    task = db.one("SELECT * FROM tasks WHERE prospect_id=?", (pid,))
    url = f"{ROOT}/{pid}/follow-ups/{task['id']}?review=due&q=Cafe%20%26%20Bar"
    data = {"action": "complete", "version": str(task["version"]), "note": "Reviewed manually"}
    response = admin.post(url, data=data, follow_redirects=False)
    assert response.status_code == 303
    target = urlsplit(response.headers["location"])
    assert target.path == f"{ROOT}/review-work"
    assert parse_qs(target.query) == {
        "review": ["due"],
        "q": ["Cafe & Bar"],
        "prospect_id": [str(pid)],
    }
    before = counts()
    assert admin.post(url, data=data, follow_redirects=False).status_code == 303
    assert counts() == before
    page = admin.get(response.headers["location"])
    assert page.context["total"] == 0 and not page.context.get("prospect")


def test_schedule_and_contact_keep_context_and_errors(admin):
    pid = prospect("Research", due=None)
    context = "?review=unplanned&q=Research"
    page = admin.get(f"{ROOT}/review-work" + context)
    assert "review=unplanned&amp;q=Research" in page.text
    data = {"operation_key": uuid.uuid4().hex, "title": "Next call", "due_date": "bad"}
    error = admin.post(f"{ROOT}/{pid}/follow-ups" + context, data=data)
    assert error.status_code == 400 and error.context["values"]["due_date"] == "bad"
    assert context.replace("&", "&amp;") in error.text
    saved = admin.post(
        f"{ROOT}/{pid}/follow-ups" + context, data=data | {"due_date": DAY}, follow_redirects=False
    )
    assert saved.status_code == 303 and "/review-work?" in saved.headers["location"]
    contact = {
        "operation_key": uuid.uuid4().hex,
        "channel": "call",
        "direction": "out",
        "outcome": "voicemail",
        "occurred_on": DAY,
        "task_action": "keep",
    }
    result = admin.post(
        f"{ROOT}/{pid}/contacts?review=due&q=Research", data=contact, follow_redirects=False
    )
    assert result.status_code == 303 and "/review-work?" in result.headers["location"]
    assert db.one("SELECT done FROM tasks WHERE prospect_id=?", (pid,))["done"] == 0


def test_search_escaping_unplanned_and_no_page_boundary(admin):
    for i in range(51):
        last = prospect(f"Bistro {i}", due=None)
    page = admin.get(f"{ROOT}/review-work?review=unplanned&prospect_id={last}")
    assert page.context["total"] == 51 and page.context["position"] == 51
    assert admin.get(page.context["previous_url"]).context["position"] == 50
    first = admin.get(page.context["next_url"])
    assert first.context["position"] == 1
    assert admin.get(first.context["previous_url"]).context["prospect_id"] == last
    page = admin.get(
        f"{ROOT}/review-work",
        params={"q": "<script>alert(1)</script>", "review": "https://evil.example"},
    )
    assert "<script>alert(1)</script>" not in page.text
    assert page.context["review"] == "due" and page.context["total"] == 0


def test_stale_task_error_and_invalid_return_context(admin):
    pid = prospect("Stale")
    task = db.one("SELECT * FROM tasks WHERE prospect_id=?", (pid,))
    db.run("UPDATE tasks SET version=version+1 WHERE id=?", (task["id"],))
    data = {"action": "complete", "version": str(task["version"]), "note": "Original entry"}
    error = admin.post(f"{ROOT}/{pid}/follow-ups/{task['id']}?review=due&q=Stale", data=data)
    assert error.status_code == 409 and error.context["values"]["version"] == str(task["version"])
    assert "Back to guided review" in error.text
    data["version"] = str(task["version"] + 1)
    result = admin.post(
        f"{ROOT}/{pid}/follow-ups/{task['id']}?review=//evil.example",
        data=data,
        follow_redirects=False,
    )
    assert result.headers["location"] == f"{ROOT}/{pid}"


@pytest.mark.parametrize("peers", [False, True])
def test_hold_arriving_between_queue_and_detail_hides_forms(admin, monkeypatch, peers):
    first = prospect("Still eligible first") if peers else None
    held = prospect("Race")
    if peers:
        prospect("Still eligible last")
    original = prospect_followups.detail_context

    def changed(pid):
        context = original(pid)
        if pid == held:
            context["outreach"]["held"] = True
        return context

    monkeypatch.setattr(prospect_followups, "detail_context", changed)
    before = counts()
    page = admin.get(f"{ROOT}/review-work?prospect_id={held}")
    assert not page.context.get("prospect") and "data-contact-form" not in page.text
    assert page.context["previous_url"] is None and page.context["position"] is None
    assert page.context["total"] == (2 if peers else 0)
    if peers:
        assert admin.get(page.context["next_url"]).context["prospect_id"] == first
    else:
        assert page.context["next_url"] is None
        assert "No eligible prospects in this queue" in page.text
    assert counts() == before


def test_research_detour_keeps_search_errors_and_changed_eligibility(admin):
    from html import unescape

    pid = prospect("Cafe & Bar", due=None)
    context = f"?review=unplanned&q=Cafe+%26+Bar&review_origin={pid}"
    page = admin.get(f"{ROOT}/review-work?review=unplanned&q=Cafe+%26+Bar")
    assert f'href="{ROOT}/{pid}{context}"' in unescape(page.text)
    before = counts()
    edit = admin.get(f"{ROOT}/{pid}{context}")
    assert f'action="{ROOT}/{pid}{context}"' in unescape(edit.text)
    assert "Back to guided review" in edit.text and counts() == before
    data = dict(edit.context["values"])
    invalid = admin.post(f"{ROOT}/{pid}{context}", data=data | {"source": ""})
    assert invalid.status_code == 400 and invalid.context["values"]["source"] == ""
    assert invalid.context["review_query"] == context
    saved = admin.post(
        f"{ROOT}/{pid}{context}", data=data | {"qualification": "not_fit"}, follow_redirects=False
    )
    assert saved.status_code == 303
    target = urlsplit(saved.headers["location"])
    assert target.path == f"{ROOT}/review-work"
    assert parse_qs(target.query)["q"] == ["Cafe & Bar"]
    assert parse_qs(target.query)["prospect_id"] == [str(pid)]
    assert not admin.get(saved.headers["location"]).context.get("prospect")
    assert (
        db.one("SELECT qualification FROM prospects WHERE id=?", (pid,))["qualification"]
        == "not_fit"
    )


def test_duplicate_research_error_preserves_detour(admin):
    pid = prospect("Original")
    other = prospect("Existing")
    context = f"?review=due&q=Original&review_origin={pid}"
    data = dict(admin.get(f"{ROOT}/{pid}{context}").context["values"])
    error = admin.post(f"{ROOT}/{pid}{context}", data=data | {"business": "Existing"})
    assert error.status_code == 409 and error.context["review_query"] == context
    assert error.context["values"]["business"] == "Existing"
    assert db.one("SELECT business FROM prospects WHERE id=?", (pid,))["business"] == "Original"
    assert any(match["href"] == f"{ROOT}/{other}" for match in error.context["matches"])


def test_preference_detour_hold_errors_and_retry_return_to_review(admin):
    from html import unescape

    pid = prospect("Preferences")
    context = f"?review=due&q=Preferences&review_origin={pid}"
    before = counts()
    page = admin.get(f"{ROOT}/{pid}/outreach{context}")
    assert counts() == before
    assert f'action="{ROOT}/{pid}/outreach{context}"' in unescape(page.text)
    data = {"token": page.context["token"], "mode": "stopped", "reason": ""}
    error = admin.post(f"{ROOT}/{pid}/outreach{context}", data=data)
    assert error.status_code == 400 and error.context["token"] == data["token"]
    assert error.context["review_query"] == context
    data["reason"] = "Synthetic request to stop"
    saved = admin.post(f"{ROOT}/{pid}/outreach{context}", data=data, follow_redirects=False)
    assert saved.status_code == 303
    assert urlsplit(saved.headers["location"]).path == f"{ROOT}/review-work"
    before = counts()
    retry = admin.post(f"{ROOT}/{pid}/outreach{context}", data=data, follow_redirects=False)
    assert retry.headers["location"] == saved.headers["location"] and counts() == before
    returned = admin.get(saved.headers["location"])
    assert not returned.context.get("prospect") and "data-contact-form" not in returned.text
    assert db.one("SELECT done FROM tasks WHERE prospect_id=?", (pid,))["done"] == 0


def test_source_preference_detour_returns_to_original_and_preserves_stale_token(admin):
    from html import unescape

    origin = prospect("Review origin")
    source = prospect("Other source")
    context = f"?review=due&q=Review&review_origin={origin}"
    # Shared summary links carry the origin even when a linked source is edited.
    from app.render import templates

    state = {
        "label": "Synthetic linked scope",
        "members": [{"id": source, "business": "Other source"}],
        "sources": [{"prospect_id": source, "mode": "active", "reason": "Fixture"}],
    }
    markup = templates.get_template("admin/_outreach_preferences.html").module.summary(
        state, origin, context
    )
    assert f'href="{ROOT}/{source}/outreach{context}"' in unescape(markup)
    url = f"{ROOT}/{source}/outreach{context}"
    page = admin.get(url)
    data = {
        "token": page.context["token"],
        "mode": "active",
        "reason": "Synthetic preference",
        "email_blocked": "1",
    }
    saved = admin.post(url, data=data, follow_redirects=False)
    assert parse_qs(urlsplit(saved.headers["location"]).query)["prospect_id"] == [str(origin)]
    assert admin.get(saved.headers["location"]).context["prospect_id"] == origin
    assert (
        db.one(
            "SELECT email_blocked FROM prospect_outreach_preferences WHERE prospect_id=?", (source,)
        )["email_blocked"]
        == 1
    )
    assert not db.one("SELECT * FROM prospect_outreach_preferences WHERE prospect_id=?", (origin,))
    stale = admin.post(url, data=data | {"reason": "A different command"})
    assert stale.status_code == 409 and stale.context["token"] == data["token"]
    assert stale.context["review_query"] == context
    assert f'href="{ROOT}/{source}/outreach{context}"' in unescape(stale.text)


@pytest.mark.parametrize("origin", ["//evil.example", "-1", "0", "1/../2", "9" * 19])
def test_invalid_detour_origin_falls_back_to_standalone(admin, origin):
    from urllib.parse import urlencode

    pid = prospect("Local only")
    context = "?" + urlencode(
        {
            "review": "due",
            "q": "Local",
            "review_origin": origin,
            "return_url": "https://evil.example",
        }
    )
    page = admin.get(f"{ROOT}/{pid}{context}")
    assert "review_query" not in page.context
    data = dict(page.context["values"])
    saved = admin.post(f"{ROOT}/{pid}{context}", data=data, follow_redirects=False)
    assert saved.headers["location"] == f"{ROOT}/{pid}"
    preferences = admin.get(f"{ROOT}/{pid}/outreach{context}")
    result = admin.post(
        f"{ROOT}/{pid}/outreach{context}",
        data={
            "token": preferences.context["token"],
            "mode": "active",
            "reason": "Synthetic review",
        },
        follow_redirects=False,
    )
    assert result.headers["location"] == f"{ROOT}/{pid}/outreach"


def test_history_filter_rechecks_removed_prospect_without_switching_to_next(admin):
    pid = prospect("No longer due", "2037-04-16")
    prospect("Still due")
    before = counts()
    res = admin.get(
        f"{ROOT}/review-work?review=due&prospect_id={pid}&history=task",
        headers={"HX-Target": "prospect-history"},
    )
    assert res.headers["HX-Redirect"] == f"{ROOT}/review-work?review=due&q=&prospect_id={pid}"
    assert "history" not in res.context and "data-contact-form" not in res.text
    assert "This prospect is no longer in this queue" in admin.get(res.headers["HX-Redirect"]).text
    assert counts() == before


def test_history_links_keep_only_validated_navigation_and_reset_page(admin):
    pid = prospect("Hill & Dale")
    url = f"{ROOT}/{pid}"
    for query in (
        "board=1&q=Hill+%26+Dale&specialty=re&show_held=1",
        f"review=due&q=Hill+%26+Dale&review_origin={pid}",
    ):
        response = admin.get(f"{url}?{query}&history=task&history_before=bad&unrelated=value")
        history = response.context["history"]
        assert history["kind"] == "task" and history["notice"]
        for key, _, link in history["filters"]:
            assert link == f"{url}?{query}&history={key}#prospect-history"
        assert 'id="prospect-history"' in response.text and "open>" in response.text


def log_contact(pid, *, day=DAY, direction="in", outcome="reply_received"):
    db.run(
        """INSERT INTO prospect_contact_events
           (prospect_id,operation_key,request_digest,channel,direction,outcome,occurred_on)
           VALUES (?,?,'fixture','email',?,?,?)""",
        (pid, uuid.uuid4().hex, direction, outcome, day),
    )


def test_reply_review_agrees_with_board_and_keeps_future_commitments(admin):
    future = prospect("Listing & Co", "2037-04-21")
    recent = prospect("Listing agent", None)
    log_contact(recent)
    log_contact(future, day="2037-04-11", outcome="conversation")
    log_contact(future, day="2037-04-09", direction="out", outcome="sent")
    log_contact(prospect("Outside search"))
    db.run(
        """INSERT INTO prospect_outreach_preferences
              (prospect_id,mode,email_blocked,reason,version,last_command_digest)
              VALUES (?, 'active',1,'Fixture',1,'fixture')""",
        (future,),
    )
    before = counts()
    board = admin.get(ROOT + "/board?q=Listing&specialty=re")
    assert board.context["review_reply_count"] == 2
    assert "Replies to review (2) · All specialties" in board.text
    queue = admin.get(ROOT + "/follow-ups?filter=replies&q=Listing")
    assert [r["id"] for r in queue.context["prospects"]] == [future, recent]
    assert "Had a conversation · Email · 2037-04-11" in queue.text
    assert "Excluded: email" in queue.text and "2037-04-21" in queue.text
    page = admin.get(ROOT + "/review-work?review=replies&q=Listing")
    assert page.context["prospect_id"] == future
    assert "review=replies&amp;q=Listing" in page.text
    assert admin.get(page.context["next_url"]).context["prospect_id"] == recent
    assert admin.get(page.context["queue_url"]).context["total"] == 2
    assert counts() == before
    assert admin.get(ROOT + "/follow-ups?filter=upcoming").context["total"] == 1


def test_reply_exclusions_and_same_day_answer_are_consistent(admin):
    held, closed, linked = [prospect(name) for name in ("Paused", "Closed", "Linked")]
    for pid in (held, closed, linked):
        log_contact(pid)
    db.run(
        """INSERT INTO prospect_outreach_preferences
              (prospect_id,mode,reason,version,last_command_digest)
              VALUES (?, 'stopped','Fixture',1,'fixture')""",
        (held,),
    )
    db.run("UPDATE prospects SET qualification='not_fit' WHERE id=?", (closed,))
    cid = db.run("INSERT INTO clients(name) VALUES ('Demo')")
    project = db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Test job')", (cid,))
    db.run(
        """INSERT INTO prospect_handoffs
              (prospect_id,client_id,project_id,operation_key,request_digest,prospect_snapshot,
               photography_need,task_disposition)
              VALUES (?,?,?,?,'fixture','{}','Listing','none')""",
        (linked, cid, project, uuid.uuid4().hex),
    )
    log_contact(prospect("Declined"), outcome="not_interested")
    log_contact(prospect("Other"), outcome="other")
    log_contact(prospect("Outgoing chat"), direction="out", outcome="conversation")
    active = prospect("Review me")
    log_contact(active, direction="out", outcome="sent")
    log_contact(active)
    queue = ROOT + "/follow-ups?filter=replies"
    assert [p["id"] for p in admin.get(queue).context["prospects"]] == [active]
    assert admin.get(ROOT + "/board?show_held=1").context["review_reply_count"] == 1
    task = dict(db.one("SELECT * FROM tasks WHERE prospect_id=?", (active,)))
    response = admin.post(
        f"{ROOT}/{active}/contacts?review=replies&q=Review",
        data={
            "operation_key": uuid.uuid4().hex,
            "channel": "email",
            "direction": "out",
            "outcome": "sent",
            "occurred_on": DAY,
            "task_action": "keep",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert f"review=replies&q=Review&prospect_id={active}" in response.headers["location"]
    page = admin.get(response.headers["location"])
    assert not page.context.get("prospect") and "data-contact-form" not in page.text
    assert "No replies to review" in admin.get(queue).text
    assert admin.get(ROOT + "/board").context["review_reply_count"] == 0
    assert dict(db.one("SELECT * FROM tasks WHERE prospect_id=?", (active,))) == task
    assert not db.one("SELECT 1 FROM jobs") and not db.one("SELECT 1 FROM messages")


def test_replies_beyond_board_and_list_caps_and_live_removal(admin, monkeypatch):
    monkeypatch.setattr(prospect_followups, "PAGE_SIZE", 2)
    monkeypatch.setattr(queries, "MAX_CARDS_PER_LANE", 1)
    ids = [prospect(f"First {i}", None) for i in range(4)]
    for pid in ids:
        log_contact(pid)
    assert admin.get(ROOT + "/board").context["review_reply_count"] == 4
    queue = admin.get(ROOT + "/follow-ups?filter=replies&page=2")
    assert [p["id"] for p in queue.context["prospects"]] == ids[2:]
    original = prospect_followups.detail_context

    def record_answer(pid):
        detail = original(pid)
        log_contact(pid, direction="out", outcome="sent")
        return detail

    monkeypatch.setattr(prospect_followups, "detail_context", record_answer)
    page = admin.get(f"{ROOT}/review-work?review=replies&prospect_id={ids[0]}")
    assert page.context["total"] == 3 and "data-contact-form" not in page.text
    assert f"prospect_id={ids[1]}" in page.context["next_url"]


def test_decline_is_not_unplanned_but_never_erases_an_existing_commitment(admin):
    declined = prospect("Declined inquiry", None)
    promised = prospect("Declined with reminder")
    for pid in (declined, promised):
        log_contact(pid, day="2037-03-18", outcome="not_interested")
        log_contact(pid, day="2037-04-01", direction="out", outcome="sent")
    before = counts()
    assert admin.get(ROOT + "/board").context["unplanned_count"] == 0
    assert admin.get(ROOT + "/follow-ups?filter=unplanned").context["total"] == 0
    assert admin.get(ROOT + "/review-work?review=unplanned").context["total"] == 0
    assert admin.get(ROOT + "/follow-ups?filter=quiet").context["total"] == 0
    assert 'is-warn">Needs next step' not in admin.get(f"{ROOT}/{declined}").text
    all_page = admin.get(ROOT + "/follow-ups?filter=all")
    assert all_page.context["total"] == 2
    assert "Plan next action" not in all_page.text
    due = admin.get(ROOT + "/follow-ups?filter=due")
    assert [p["id"] for p in due.context["prospects"]] == [promised]
    assert "Not interested" in due.text
    assert counts() == before
    log_contact(declined, day="2037-04-01")
    assert admin.get(ROOT + "/follow-ups?filter=unplanned").context["total"] == 1
    assert admin.get(ROOT + "/follow-ups?filter=replies").context["total"] == 1


def test_quiet_review_uses_last_attempt_not_age_of_reply_and_keeps_search(admin, monkeypatch):
    boundary = prospect("Listing & tour", None)
    older = prospect("Listing & staging", None)
    recent = prospect("Listing & photos", None)
    for pid in (boundary, older, recent):
        log_contact(pid, day="2037-01-15")
        log_contact(pid, direction="out", day="2037-04-01", outcome="sent")
    log_contact(boundary, direction="out", day="2037-04-08", outcome="sent")
    log_contact(recent, direction="out", day="2037-04-09", outcome="sent")
    log_contact(prospect("Outside", None), direction="out", day="2037-04-04", outcome="sent")
    monkeypatch.setattr(queries, "MAX_CARDS_PER_LANE", 1)
    monkeypatch.setattr(prospect_followups, "PAGE_SIZE", 1)
    before = counts()
    board = admin.get(ROOT + "/board?q=Listing+%26&specialty=re")
    assert "Waiting 7+ days (2) · All specialties" in board.text
    url = ROOT + "/follow-ups?filter=quiet&q=Listing+%26"
    queue = admin.get(url)
    assert queue.context["total"] == 2 and queue.context["prospects"][0]["id"] == older
    assert admin.get(url + "&page=2").context["prospects"][0]["id"] == boundary
    review = admin.get(ROOT + "/review-work?review=quiet&q=Listing+%26")
    assert review.context["prospect_id"] == older
    assert admin.get(review.context["queue_url"]).context["total"] == 2
    assert admin.get(review.context["next_url"]).context["prospect_id"] == boundary
    assert counts() == before
    # An incoming response with the same day and a higher ID takes priority.
    log_contact(older, day="2037-04-01")
    removed = admin.get(f"{ROOT}/review-work?review=quiet&prospect_id={older}")
    assert "data-contact-form" not in removed.text
    assert admin.get(url).context["total"] == 1


def test_quiet_review_skips_planned_held_unknown_closed_and_linked_prospects(admin):
    for status in ("pending", "future", "held", "unknown", "talked", "closed", "linked"):
        pid = prospect(status, {"pending": DAY, "future": "2037-05-01"}.get(status))
        outcome = {"unknown": "other", "talked": "conversation"}.get(status, "sent")
        log_contact(pid, day="2037-02-01", direction="out", outcome=outcome)
        if status == "held":
            db.run(
                """INSERT INTO prospect_outreach_preferences
                   (prospect_id,mode,reason,version,last_command_digest)
                   VALUES (?, 'stopped','Fixture',1,'fixture')""",
                (pid,),
            )
        elif status == "closed":
            db.run("UPDATE prospects SET qualification='not_fit' WHERE id=?", (pid,))
        elif status == "linked":
            client = db.run("INSERT INTO clients(name) VALUES ('Fixture')")
            project = db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Job')", (client,))
            db.run(
                """INSERT INTO prospect_handoffs
                    (prospect_id,client_id,project_id,operation_key,request_digest,prospect_snapshot,
                     photography_need,task_disposition)
                    VALUES (?,?,?,?,'fixture','{}','Listing','none')""",
                (pid, client, project, uuid.uuid4().hex),
            )
    assert admin.get(ROOT + "/board?show_held=1").context["review_quiet_count"] == 0
    assert admin.get(ROOT + "/follow-ups?filter=quiet").context["total"] == 0
    assert admin.get(ROOT + "/follow-ups?filter=unplanned").context["total"] == 2
