"""One save on the board: a contact, the pending step, and the next one, or nothing."""

import datetime as dt
import re
import sqlite3
import uuid

import pytest

from app import audit, db
from app.admin import studio as studio_mod
from app.sales import commands, rules
from tests.test_prospect_board import (  # noqa: F401
    BOARD,
    PROSPECTS,
    _seed_contact,
    _seed_pref,
    _seed_prospect,
    _seed_task,
    _side_table_snapshot,
    admin,
)

TODAY = "2026-12-24"
NEXT_WEEK = "2026-12-31"
HTMX = {"HX-Request": "true"}


def _entry(**changes):
    return {
        "operation_key": uuid.uuid4().hex,
        "happened": "emailed",
        "occurred_on": TODAY,
        "notes": "",
        "task_choice": "none",
        "task_id": "",
        "version": "",
        "next_title": "Follow up",
        "next_due": NEXT_WEEK,
        **changes,
    }


def _save(client, pid, entry):
    return client.post(f"{PROSPECTS}/{pid}/board-log", data=entry, headers=HTMX)


def _events(pid):
    return db.all_("SELECT * FROM prospect_contact_events WHERE prospect_id=? ORDER BY id", (pid,))


def _open_tasks(pid):
    return db.all_(
        "SELECT * FROM tasks WHERE prospect_id=? AND done=0 AND canceled_at IS NULL", (pid,)
    )


@pytest.mark.unit
def test_every_listed_choice_is_a_contact_the_shared_rules_accept():
    for choice in rules.BOARD_LOG_CHOICES.values():
        rules.contact_values(
            choice["channel"], choice["direction"], choice["outcome"], TODAY, "", today=TODAY
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    "target,facts,held,opens",
    [
        ("contacted", {"qualification": "potential_fit"}, False, True),
        ("engaged", {"qualification": "potential_fit", "last_attempt_on": TODAY}, False, True),
        ("engaged", {"latest_response_outcome": "not_interested"}, False, True),
        ("contacted", {"latest_response_outcome": "not_interested"}, False, False),
        ("contacted", {"latest_response_outcome": "conversation"}, False, False),
        ("engaged", {"qualification": "not_fit"}, False, False),
        ("contacted", {"qualification": "potential_fit"}, True, False),
        ("handed_off", {"qualification": "potential_fit"}, False, False),
    ],
)
def test_drop_opens_the_form_only_when_a_contact_could_land_there(target, facts, held, opens):
    assert rules.log_can_land(target, facts, held=held, today=TODAY) is opens


@pytest.mark.integration
def test_one_save_records_contact_and_next_step_and_moves_the_card(admin):  # noqa: F811
    pid = _seed_prospect("One Save Bistro", qualification="potential_fit")
    entry = _entry(notes="Sent three menu shots")
    r = _save(admin, pid, entry)
    assert r.status_code == 200
    assert "One Save Bistro is now under Outreach sent. Next: Follow up, Thu Dec 31." in r.text
    [event] = _events(pid)
    assert (event["channel"], event["direction"], event["outcome"]) == ("email", "out", "sent")
    assert event["notes"] == "Sent three menu shots" and event["task_action"] == "keep"
    [task] = _open_tasks(pid)
    assert (task["title"], task["due_date"]) == ("Follow up", NEXT_WEEK)
    actions = db.all_(
        "SELECT entity_type, action FROM audit_log WHERE (entity_type='prospect_contact' AND entity_id=?) "
        "OR (entity_type='prospect_task' AND entity_id=?) ORDER BY id",
        (event["id"], task["id"]),
    )
    assert [tuple(a) for a in actions] == [
        ("prospect_contact", "record"),
        ("prospect_task", "schedule"),
    ]


@pytest.mark.integration
def test_exact_retry_is_safe_after_the_lane_the_day_and_the_hold_changed(admin, monkeypatch):  # noqa: F811
    pid = _seed_prospect("Retry Bistro", qualification="potential_fit")
    entry = _entry(next_due="2026-12-25")
    assert _save(admin, pid, entry).status_code == 200
    before = _side_table_snapshot()
    _seed_pref(pid, mode="stopped")
    monkeypatch.setattr(studio_mod, "_today", lambda: dt.date(2027, 1, 3))
    r = _save(admin, pid, entry)
    assert r.status_code == 200 and "Saved. Retry Bistro" in r.text
    after = _side_table_snapshot()
    assert after["prospect_contact_events"] == before["prospect_contact_events"]
    assert after["tasks"] == before["tasks"]

    # The same key with another next step must not report success and drop it.
    r = _save(admin, pid, {**entry, "next_due": "2027-01-10"})
    assert r.status_code == 409 and "already saved with different entries" in r.text
    assert len(_events(pid)) == 1


@pytest.mark.integration
def test_done_next_completes_the_old_step_and_opens_one_new_one(admin):  # noqa: F811
    pid = _seed_prospect("Done Next Bistro", qualification="potential_fit")
    tid = _seed_task(pid, title="Call after lunch", due_date=TODAY)
    form = admin.get(f"{PROSPECTS}/{pid}/board-log", headers=HTMX).text
    assert "Current next step: Call after lunch" in form
    assert f'name="task_id" value="{tid}"' in form and 'name="version" value="1"' in form
    assert re.search(r'name="operation_key" value="[0-9a-f-]{36}"', form)
    # A step that is due needs a deliberate answer; nothing is ticked for Kevin.
    assert not re.search(r'name="task_choice"[^>]*checked', form)
    entry = _entry(happened="voicemail", task_choice="done_next", task_id=str(tid), version="1")
    assert _save(admin, pid, entry).status_code == 200
    old = db.one("SELECT * FROM tasks WHERE id=?", (tid,))
    assert old["done"] == 1 and old["completion_note"] == "Called, left a voicemail"
    [task] = _open_tasks(pid)
    assert task["id"] != tid and task["due_date"] == NEXT_WEEK
    [event] = _events(pid)
    assert event["task_id"] == tid and event["task_action"] == "complete"


@pytest.mark.integration
def test_step_finished_in_another_tab_refuses_and_keeps_every_entry(admin):  # noqa: F811
    pid = _seed_prospect("Two Tab Bistro", qualification="potential_fit")
    tid = _seed_task(pid, due_date=TODAY)
    commands.change_followup(pid, tid, action="complete", version="1", note="Done elsewhere")
    before = _side_table_snapshot()
    entry = _entry(
        notes="Owner <Ana> asked for prices", task_choice="done_next", task_id=str(tid), version="1"
    )
    r = _save(admin, pid, entry)
    assert r.status_code == 409
    assert r.headers["HX-Retarget"] == "#prospect-board-log"
    assert r.headers["X-Prospect-Board-Refusal"] == "1"
    assert "Owner &lt;Ana&gt; asked for prices" in r.text and entry["operation_key"] in r.text
    assert _side_table_snapshot() == before
    # The dead step is gone from the form, so saving again works and keeps the next step.
    assert 'name="task_id" value=""' in r.text and 'name="task_choice" value="none"' in r.text
    r = _save(admin, pid, {**entry, "task_choice": "none", "task_id": "", "version": ""})
    assert r.status_code == 200 and len(_events(pid)) == 1 and len(_open_tasks(pid)) == 1


@pytest.mark.integration
@pytest.mark.parametrize("choice", ["keep", "done"])
def test_a_typed_next_step_is_never_dropped_behind_a_success_message(admin, choice):  # noqa: F811
    pid = _seed_prospect("Lunch Quote Bistro", qualification="potential_fit")
    tid = _seed_task(pid, title="Follow up", due_date="2026-12-29")
    form = admin.get(f"{PROSPECTS}/{pid}/board-log", headers=HTMX).text
    assert re.search(r'value="keep"[^>]*checked', form)
    assert "selected" not in form.split("data-pb-log-due", 1)[1]
    entry = _entry(
        happened="they_emailed",
        task_choice=choice,
        task_id=str(tid),
        version="1",
        next_title="Send the lunch quote",
    )
    r = _save(admin, pid, entry)
    assert r.status_code == 400 and "Done, set the next one" in r.text
    assert "Send the lunch quote" in r.text and not _events(pid)


@pytest.mark.integration
def test_done_nothing_next_never_comes_back_as_a_new_step(admin):  # noqa: F811
    pid = _seed_prospect("Nothing Next Bistro", qualification="potential_fit")
    tid = _seed_task(pid, due_date=TODAY)
    commands.change_followup(pid, tid, action="complete", version="1", note="Done elsewhere")
    r = _save(
        admin,
        pid,
        _entry(task_choice="done", task_id=str(tid), version="1", next_title="", next_due=""),
    )
    assert r.status_code == 409
    assert "selected" not in r.text.split("data-pb-log-due", 1)[1]
    assert re.search(r'name="next_title"[^>]*value="Follow up"', r.text)


@pytest.mark.integration
def test_a_reply_that_reopens_a_no_can_plan_the_next_step(admin):  # noqa: F811
    pid = _seed_prospect("Changed Mind Bistro", qualification="potential_fit")
    _seed_contact(pid, direction="in", outcome="not_interested", occurred_on="2026-12-20")
    assert "next_due" in admin.get(f"{PROSPECTS}/{pid}/board-log", headers=HTMX).text
    r = _save(admin, pid, _entry(happened="they_called"))
    assert r.status_code == 200 and "now under In conversation. Next: Follow up" in r.text


@pytest.mark.integration
def test_step_added_in_another_tab_is_shown_and_asked_about(admin):  # noqa: F811
    pid = _seed_prospect("New Step Bistro", qualification="potential_fit")
    entry = _entry()
    tid = _seed_task(pid, title="Drop off a card", due_date="2026-12-29")
    r = _save(admin, pid, entry)
    assert r.status_code == 409 and not _events(pid)
    assert "Current next step: Drop off a card" in r.text and f'value="{tid}"' in r.text
    assert not re.search(r'name="task_choice"[^>]*checked', r.text)


@pytest.mark.integration
def test_hold_added_while_the_form_is_open_never_costs_the_contact(admin):  # noqa: F811
    pid = _seed_prospect("Paused Bistro", qualification="potential_fit")
    entry = _entry()
    _seed_pref(pid, mode="stopped")
    r = _save(admin, pid, entry)
    assert r.status_code == 409 and not _events(pid)
    assert "You can still record contact" in r.text
    # Second try with the same key and no next step keeps the true record.
    r = _save(admin, pid, {**entry, "next_due": ""})
    assert r.status_code == 200 and "Paused Bistro is now under On hold" in r.text
    assert len(_events(pid)) == 1 and not _open_tasks(pid)


@pytest.mark.integration
def test_a_no_closes_without_a_next_step_and_names_the_one_left_open(admin):  # noqa: F811
    pid = _seed_prospect("No Thanks Bistro", qualification="potential_fit")
    r = _save(admin, pid, _entry(happened="no_email"))
    assert r.status_code == 409 and "Set When to “No next step”" in r.text and not _events(pid)
    tid = _seed_task(pid, title="Send samples")
    entry = _entry(
        happened="no_email", task_choice="keep", task_id=str(tid), version="1", next_due=""
    )
    r = _save(admin, pid, entry)
    assert r.status_code == 200
    assert "No Thanks Bistro is now under Closed / Not fit." in r.text
    assert "“Send samples” is still in your follow-ups." in r.text


@pytest.mark.integration
def test_backdated_reply_is_saved_and_the_message_says_where_the_card_really_is(admin):  # noqa: F811
    pid = _seed_prospect("Backdated Bistro", qualification="potential_fit")
    _seed_contact(pid, direction="in", outcome="not_interested", occurred_on="2026-12-20")
    r = _save(admin, pid, _entry(happened="they_emailed", occurred_on="2026-12-10", next_due=""))
    assert r.status_code == 200 and "Backdated Bistro is now under Closed / Not fit." in r.text
    assert len(_events(pid)) == 2


@pytest.mark.integration
@pytest.mark.parametrize("broken", ["task", "audit"])
def test_a_failure_halfway_leaves_no_trace(admin, monkeypatch, broken):  # noqa: F811
    pid = _seed_prospect("Rollback Bistro", qualification="potential_fit")
    tid = _seed_task(pid, due_date=TODAY)
    before = _side_table_snapshot()
    audits = db.one("SELECT COUNT(*) n FROM audit_log")["n"]
    if broken == "task":

        def fail(*args, **kwargs):
            raise sqlite3.IntegrityError("forced")

        monkeypatch.setattr(commands, "insert_followup", fail)
        entry = _entry(task_choice="done_next", task_id=str(tid), version="1")
        r = _save(admin, pid, entry)
        assert r.status_code == 409 and "Nothing was recorded" in r.text
    else:
        real = audit.log

        def fail(con, entity_type, *args, **kwargs):
            if entity_type == "prospect_contact":
                raise RuntimeError("forced")
            return real(con, entity_type, *args, **kwargs)

        monkeypatch.setattr(audit, "log", fail)
        entry = _entry(task_choice="done_next", task_id=str(tid), version="1")
        with pytest.raises(RuntimeError):
            _save(admin, pid, entry)
    assert _side_table_snapshot() == before
    assert db.one("SELECT COUNT(*) n FROM audit_log")["n"] == audits


@pytest.mark.integration
@pytest.mark.parametrize(
    "change",
    [
        {"happened": "made_up"},
        {"occurred_on": "2026-12-25"},
        {"occurred_on": "soon"},
        {"next_due": "2026-12-23"},
        {"next_title": "  "},
        {"task_choice": "cancel"},
        {"task_choice": "done", "task_id": "x"},
        {"operation_key": "short"},
        {"notes": "x" * 4001},
    ],
)
def test_bad_entries_are_refused_and_write_nothing(admin, change):  # noqa: F811
    pid = _seed_prospect("Strict Bistro", qualification="potential_fit")
    before = _side_table_snapshot()
    assert _save(admin, pid, _entry(**change)).status_code in {400, 409}
    assert _side_table_snapshot() == before


@pytest.mark.integration
def test_works_without_script_and_opening_the_form_writes_nothing(admin):  # noqa: F811
    pid = _seed_prospect("Plain Bistro", qualification="potential_fit")
    before = _side_table_snapshot()
    page = admin.get(f"{PROSPECTS}/{pid}/board-log?q=Plain")
    assert page.status_code == 200
    assert "Outbound sales" in page.text and "What happened with Plain Bistro?" in page.text
    assert f'href="{BOARD}?q=Plain" data-pb-log-cancel' in page.text
    board = admin.get(f"{BOARD}?q=Plain").text
    assert f'<noscript><a href="{PROSPECTS}/{pid}/board-log?board=1&amp;q=Plain">' in board
    moved = admin.post(f"{PROSPECTS}/{pid}/board-move", data={"to": "contacted"})
    assert moved.status_code == 409 and "What happened with Plain Bistro?" in moved.text
    assert _side_table_snapshot() == before
    r = admin.post(f"{PROSPECTS}/{pid}/board-log", data=_entry(q="Plain"), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"{BOARD}?q=Plain"


@pytest.mark.integration
def test_next_step_from_quick_actions_and_its_retry(admin):  # noqa: F811
    pid = _seed_prospect("Plan Bistro", qualification="potential_fit")
    assert "board-plan" in admin.get(f"{PROSPECTS}/{pid}/peek").text
    data = {"operation_key": uuid.uuid4().hex, "title": "Send first pitch", "due_date": NEXT_WEEK}
    for _ in range(2):
        r = admin.post(f"{PROSPECTS}/{pid}/board-plan", data=data, headers=HTMX)
        assert r.status_code == 200 and "Next step saved: Send first pitch, Thu Dec 31." in r.text
    assert len(_open_tasks(pid)) == 1
    assert "board-plan" not in admin.get(f"{PROSPECTS}/{pid}/peek").text
    r = admin.post(
        f"{PROSPECTS}/{pid}/board-plan",
        data={**data, "operation_key": uuid.uuid4().hex},
        headers=HTMX,
    )
    assert r.status_code == 409 and "already has a next action" in r.text


@pytest.mark.integration
def test_review_count_matches_the_queue_it_opens_and_quiet_leads_rise(admin):  # noqa: F811
    for name, specialty in (("Due Food", "fb"), ("Due Homes", "re")):
        _seed_task(
            _seed_prospect(name, specialty=specialty, email=f"{specialty}@x.example", phone=""),
            due_date=TODAY,
        )
    for name, day in (("Tried Lately", "2026-12-22"), ("Long Quiet", "2026-11-01")):
        pid = _seed_prospect(
            name, specialty="fb", email=f"{day}@x.example", phone="", qualification="potential_fit"
        )
        _seed_contact(pid, occurred_on=day)
    page = admin.get(f"{BOARD}?specialty=fb").text
    assert "Review all due (2)" in page and "<strong>1</strong> due/overdue" in page
    assert "2 currently eligible" in admin.get(f"{PROSPECTS}/review-work?review=due&q=").text
    assert page.index("Long Quiet") < page.index("Tried Lately")


@pytest.mark.integration
def test_closing_names_the_follow_up_it_leaves_open(admin):  # noqa: F811
    pid = _seed_prospect("Closing Bistro", qualification="potential_fit")
    _seed_task(pid, title="Call after lunch")
    r = admin.post(
        f"{PROSPECTS}/{pid}/board-move",
        data={"to": "closed", "expected": "potential_fit"},
        headers=HTMX,
    )
    assert "“Call after lunch” is still in your follow-ups." in r.text
    assert len(_open_tasks(pid)) == 1
