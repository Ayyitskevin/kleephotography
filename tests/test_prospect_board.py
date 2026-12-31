"""Unit and integration tests for the Outbound Sales Kanban Board (PR A, zero migration)."""

import json
import pathlib
import re
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import audit, config, db, ratelimit
from app.admin import studio as studio_mod
from app.main import app
from app.sales import commands, queries, rules

BOARD = "/admin/studio/prospects/board"
PROSPECTS = "/admin/studio/prospects"


@pytest.fixture
def admin(monkeypatch):
    ratelimit._hits.clear()
    monkeypatch.setattr(studio_mod, "_today", lambda: __import__("datetime").date(2026, 12, 24))
    client = TestClient(app)
    assert client.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 200
    yield client
    client.close()
    for sql in (
        "DELETE FROM prospect_handoffs",
        "DELETE FROM prospect_contact_events",
        "DELETE FROM prospect_message_drafts",
        "DELETE FROM prospect_outreach_preferences",
        "DELETE FROM tasks WHERE prospect_id IS NOT NULL",
        "DELETE FROM audit_log WHERE entity_type IN ('prospect','prospect_task','prospect_handoff','prospect_outreach')",
        "DELETE FROM prospects",
        "DELETE FROM projects WHERE title LIKE 'Kanban Fixture%'",
        "DELETE FROM clients WHERE email LIKE '%@kanban.example'",
    ):
        db.run(sql)


def _seed_prospect(
    business="Aurora Bistro",
    *,
    contact_name="Maya Chen",
    email="maya@aurora.example",
    phone="(828) 555-0199",
    specialty="fb",
    source="Walk-in research",
    qualification="unreviewed",
    notes="Needs refreshed menu photography.",
) -> int:
    return db.run(
        "INSERT INTO prospects (business, contact_name, email, phone, specialty, source, "
        "qualification, notes, business_key, contact_key, email_key, phone_key) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            business,
            contact_name,
            email,
            phone,
            specialty,
            source,
            qualification,
            notes,
            rules.text_key(business),
            rules.text_key(contact_name),
            rules.text_key(email) or None,
            rules.phone_key(phone) or None,
        ),
    )


def _seed_contact(
    pid: int, *, channel="email", direction="out", outcome="sent", occurred_on="2026-12-20"
):
    key = uuid.uuid4().hex
    return db.run(
        "INSERT INTO prospect_contact_events "
        "(prospect_id, operation_key, request_digest, channel, direction, outcome, occurred_on, notes) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (pid, key, "d" * 64, channel, direction, outcome, occurred_on, "Fixture note"),
    )


def _seed_task(pid: int, *, title="Send sample menu reel", due_date="2026-12-24"):
    return db.run(
        "INSERT INTO tasks (title, due_date, done, prospect_id, version) VALUES (?,?,0,?,1)",
        (title, due_date, pid),
    )


def _seed_pref(
    pid: int,
    *,
    mode="active",
    snoozed_until=None,
    email_blocked=0,
    sms_blocked=0,
    call_blocked=0,
    preferred_channel="",
    reason="Fixture preference",
):
    db.run(
        "INSERT INTO prospect_outreach_preferences "
        "(prospect_id, mode, snoozed_until, email_blocked, sms_blocked, call_blocked, "
        "preferred_channel, reason, version, last_command_digest) VALUES (?,?,?,?,?,?,?,?,1,?)",
        (
            pid,
            mode,
            snoozed_until,
            email_blocked,
            sms_blocked,
            call_blocked,
            preferred_channel,
            reason,
            "p" * 64,
        ),
    )


def _seed_handoff(pid: int) -> int:
    cid = db.run(
        "INSERT INTO clients (name, company, email, phone) VALUES (?,?,?,?)",
        ("Maya Chen", "Aurora Bistro", f"c{pid}@kanban.example", "8285550199"),
    )
    proj_id = db.run(
        "INSERT INTO projects (client_id, title, status) VALUES (?, ?, 'inquiry_received')",
        (cid, f"Kanban Fixture Project {pid}"),
    )
    db.run(
        "INSERT INTO prospect_handoffs "
        "(prospect_id, client_id, project_id, operation_key, request_digest, prospect_snapshot, "
        "photography_need, specialty, task_disposition) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            pid,
            cid,
            proj_id,
            uuid.uuid4().hex,
            "h" * 64,
            json.dumps({"id": pid}),
            "Seasonal menu photography",
            "fb",
            "none",
        ),
    )
    return proj_id


def _side_table_snapshot() -> dict[str, list[dict]]:
    tables = (
        "prospect_contact_events",
        "prospect_message_drafts",
        "prospect_handoffs",
        "prospect_outreach_preferences",
        "tasks",
        "clients",
        "projects",
    )
    return {
        t: [dict(r) for r in db.all_(f"SELECT * FROM {db.ident(t, tables)} ORDER BY rowid")]
        for t in tables
    }


# ── Pure unit tests ──────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    "facts,held,expected",
    [
        ({"qualification": "unreviewed"}, False, "research"),
        ({"qualification": "potential_fit"}, False, "ready"),
        ({"qualification": "unreviewed", "last_attempt_on": "2026-12-20"}, False, "contacted"),
        (
            {"qualification": "potential_fit", "latest_response_outcome": "conversation"},
            False,
            "engaged",
        ),
        (
            {"qualification": "potential_fit", "latest_response_outcome": "reply_received"},
            False,
            "engaged",
        ),
        (
            {"qualification": "potential_fit", "latest_response_outcome": "not_interested"},
            False,
            "closed",
        ),
        ({"qualification": "not_fit", "last_attempt_on": "2026-12-20"}, False, "closed"),
        ({"qualification": "potential_fit", "last_attempt_on": "2026-12-20"}, True, "on_hold"),
        # Precedence: handed_off beats not_fit AND held
        (
            {"qualification": "not_fit", "linked_project_id": 42, "last_attempt_on": "2026-12-20"},
            True,
            "handed_off",
        ),
        # Precedence: closed beats on_hold
        ({"qualification": "not_fit"}, True, "closed"),
    ],
)
def test_lane_for_precedence(facts, held, expected):
    assert rules.lane_for(facts, held=held) == expected


@pytest.mark.unit
def test_drop_plan_gates_fact_lanes_and_allows_qualification():
    base = {"qualification": "unreviewed"}
    assert rules.drop_plan("ready", base, held=False) == {
        "kind": "qualify",
        "qualification": "potential_fit",
        "reopen": False,
    }
    assert rules.drop_plan("closed", base, held=False) == {
        "kind": "qualify",
        "qualification": "not_fit",
        "reopen": False,
    }
    assert rules.drop_plan("research", base, held=False)["kind"] == "noop"

    # Fact-gated lanes refuse
    for gated, expected_action in (
        ("handed_off", "handoff"),
        ("contacted", "contact"),
        ("engaged", "contact"),
        ("on_hold", "outreach"),
    ):
        plan = rules.drop_plan(gated, base, held=False)
        assert plan["kind"] == "refuse"
        assert plan["action"] == expected_action

    # Moving out of handed_off is refused
    handed = {"qualification": "potential_fit", "linked_project_id": 9}
    assert rules.drop_plan("closed", handed, held=False)["kind"] == "refuse"
    assert rules.drop_plan("ready", handed, held=False)["kind"] == "refuse"

    # Moving out of on_hold to active is refused, but on_hold -> closed is allowed
    assert rules.drop_plan("ready", base, held=True)["kind"] == "refuse"
    assert rules.drop_plan("closed", base, held=True)["kind"] == "qualify"

    # Reopen from not_fit works, but not_interested refuses
    assert rules.drop_plan("ready", {"qualification": "not_fit"}, held=False) == {
        "kind": "qualify",
        "qualification": "potential_fit",
        "reopen": True,
    }
    not_int = {"qualification": "potential_fit", "latest_response_outcome": "not_interested"}
    assert rules.drop_plan("ready", not_int, held=False)["kind"] == "refuse"
    both_closed = {"qualification": "not_fit", "latest_response_outcome": "not_interested"}
    assert rules.drop_plan("ready", both_closed, held=False)["kind"] == "refuse"


@pytest.mark.unit
def test_days_since_and_attention():
    assert rules.days_since("2026-12-24", "2026-12-24") == 0
    assert rules.days_since("2026-12-20", "2026-12-24") == 4
    assert rules.days_since("2026-12-28", "2026-12-24") == 0
    assert rules.days_since(None, "2026-12-24") is None

    overdue = rules.card_attention(
        {"qualification": "potential_fit", "task_id": 1, "due_date": "2026-12-20"},
        held=False,
        outreach_label="No outreach hold",
        today="2026-12-24",
    )
    assert overdue["tone"] == "urgent" and "overdue" in overdue["text"].lower()


def _line(today="2026-12-24", **facts):
    return rules.card_attention(
        {"qualification": "potential_fit", **facts},
        held=False,
        outreach_label="No outreach hold",
        today=today,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "facts,key,text",
    [
        ({}, "not_contacted", "Not contacted yet · no next step"),
        (
            {
                "last_contact_on": "2026-12-23",
                "last_contact_direction": "in",
                "last_contact_outcome": "other",
            },
            "recorded",
            "Contact recorded yesterday · review history",
        ),
        (
            {
                "last_contact_on": "2026-12-18",
                "last_contact_direction": "out",
                "last_contact_outcome": "attempted",
            },
            "waiting",
            "Waiting · you tried 6 days ago",
        ),
        (
            {
                "last_contact_on": "2026-12-17",
                "last_contact_direction": "out",
                "last_contact_outcome": "attempted",
            },
            "quiet",
            "Quiet for 7 days · follow up or close",
        ),
        (
            {
                "last_contact_on": "2026-12-23",
                "last_contact_direction": "in",
                "last_contact_outcome": "reply_received",
            },
            "answered",
            "They answered yesterday · your move",
        ),
        (
            {
                "last_contact_on": "2026-12-20",
                "last_contact_direction": "out",
                "last_contact_outcome": "conversation",
            },
            "talked",
            "You talked 4 days ago · no next step",
        ),
        (
            {"task_id": 1, "task_title": "Call back", "due_date": "2026-12-23"},
            "overdue",
            "Call back · 1 day overdue",
        ),
        (
            {"task_id": 1, "task_title": "Call back", "due_date": "2026-12-26"},
            "scheduled",
            "Call back · Sat Dec 26",
        ),
        # A reply must never disappear behind a scheduled step.
        (
            {
                "task_id": 1,
                "task_title": "Call back",
                "due_date": "2026-12-26",
                "last_contact_on": "2026-12-24",
                "last_contact_direction": "in",
                "last_contact_outcome": "conversation",
            },
            "answered",
            "They answered today · Call back · Sat Dec 26",
        ),
    ],
)
def test_card_says_one_true_thing(facts, key, text):
    line = _line(**facts)
    assert (line["key"], line["text"]) == (key, text)


@pytest.mark.unit
def test_prospect_board_css_uses_no_raw_hex():
    css = pathlib.Path("static/studio-prospects.css").read_text(encoding="utf-8")
    board_section = css.split("/* ── Outbound Sales Kanban Board", 1)[1]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", board_section), "raw hex found in board CSS"


# ── Integration tests ────────────────────────────────────────────────────────


@pytest.mark.integration
def test_board_requires_admin_auth():
    anon = TestClient(app)
    for path in (BOARD, f"{BOARD}/fragment", f"{PROSPECTS}/1/peek"):
        r = anon.get(path, follow_redirects=False)
        assert r.status_code in (302, 303, 401)
    r = anon.post(f"{PROSPECTS}/1/board-move", data={"to": "ready"}, follow_redirects=False)
    assert r.status_code in (302, 303, 401, 403)
    anon.close()


@pytest.mark.integration
def test_board_lanes_filters_holds_and_snooze_expiry(admin):
    _seed_prospect(
        "Alpha Bakery",
        email="a@ex.com",
        phone="8285550101",
        specialty="fb",
        qualification="unreviewed",
    )
    p_ready = _seed_prospect(
        "Beta Realty",
        email="b@ex.com",
        phone="8285550102",
        specialty="re",
        qualification="potential_fit",
    )
    p_out = _seed_prospect(
        "Gamma Cafe",
        email="c@ex.com",
        phone="8285550103",
        specialty="fb",
        qualification="unreviewed",
    )
    _seed_contact(p_out, channel="email", direction="out", outcome="sent", occurred_on="2026-12-21")

    # Outbound call that connected counts as In conversation
    p_eng = _seed_prospect(
        "Delta Hotel",
        email="d@ex.com",
        phone="8285550104",
        specialty="re",
        qualification="potential_fit",
    )
    _seed_contact(
        p_eng, channel="call", direction="out", outcome="conversation", occurred_on="2026-12-22"
    )

    # Reply after not_interested reopens into In conversation
    p_reopen = _seed_prospect(
        "Epsilon Studio",
        email="e@ex.com",
        phone="8285550105",
        specialty="pl",
        qualification="potential_fit",
    )
    _seed_contact(
        p_reopen,
        channel="email",
        direction="in",
        outcome="not_interested",
        occurred_on="2026-12-10",
    )
    _seed_contact(
        p_reopen,
        channel="email",
        direction="in",
        outcome="reply_received",
        occurred_on="2026-12-23",
    )

    # Held prospect (snoozed through tomorrow -> on_hold)
    p_held = _seed_prospect(
        "Zeta Lounge",
        email="z@ex.com",
        phone="8285550106",
        specialty="fb",
        qualification="potential_fit",
    )
    _seed_pref(p_held, mode="snoozed", snoozed_until="2026-12-26", reason="Holiday closure")

    # Expired snooze returns automatically to its factual lane (ready)
    p_expired = _seed_prospect(
        "Eta Florist",
        email="et@ex.com",
        phone="8285550107",
        specialty="pl",
        qualification="potential_fit",
    )
    _seed_pref(p_expired, mode="snoozed", snoozed_until="2026-12-23", reason="Back today")

    # Handed off beats not_fit + stopped
    p_ho = _seed_prospect(
        "Theta Diner",
        email="th@ex.com",
        phone="8285550108",
        specialty="fb",
        qualification="not_fit",
    )
    _seed_pref(p_ho, mode="stopped", reason="Stop marketing")
    _seed_handoff(p_ho)

    # Closed via not_fit
    _seed_prospect(
        "Iota Shop", email="io@ex.com", phone="8285550109", specialty="pl", qualification="not_fit"
    )

    _seed_task(p_ready, title="Call broker", due_date="2026-12-20")

    proj = queries.board_projection(today="2026-12-24", show_held=False)
    assert proj["lane_counts"] == {
        "research": 1,
        "ready": 2,  # Beta Realty + Eta Florist (expired snooze)
        "contacted": 1,  # Gamma Cafe (contacted while unreviewed)
        "engaged": 2,  # Delta Hotel (outbound call conversation) + Epsilon Studio
        "handed_off": 1,  # Theta Diner
        "on_hold": 1,  # Zeta Lounge
        "closed": 1,  # Iota Shop
    }
    assert [c["key"] for c in proj["columns"]] == [
        "research",
        "ready",
        "contacted",
        "engaged",
        "handed_off",
        "closed",
    ]
    assert proj["held_count"] == 1
    assert proj["due_count"] == 1

    # Full page renders cleanly with GET creating zero audits
    before_audits = db.one("SELECT COUNT(*) AS n FROM audit_log")["n"]
    r = admin.get(BOARD)
    assert r.status_code == 200
    assert "Alpha Bakery" in r.text
    assert "Zeta Lounge" not in r.text  # hidden until show_held=1
    assert "1 on hold" in r.text
    assert "Value unknown" not in r.text and "No estimated value" not in r.text
    assert db.one("SELECT COUNT(*) AS n FROM audit_log")["n"] == before_audits

    # Toggle show_held=1 reveals On hold lane
    r_held = admin.get(f"{BOARD}?show_held=1")
    assert r_held.status_code == 200
    assert "Zeta Lounge" in r_held.text
    assert "On hold" in r_held.text

    # Specialty filter narrows results
    r_spec = admin.get(f"{BOARD}?specialty=re")
    assert r_spec.status_code == 200
    assert "Beta Realty" in r_spec.text
    assert "Alpha Bakery" not in r_spec.text

    # Search narrows results
    r_q = admin.get(f"{BOARD}?q=Delta")
    assert r_q.status_code == 200
    assert "Delta Hotel" in r_q.text
    assert "Alpha Bakery" not in r_q.text


@pytest.mark.integration
def test_peek_respects_channel_blocks_and_holds(admin):
    p_blocked = _seed_prospect("Blocked Email Co", email="no@ex.com", phone="8285550111")
    _seed_pref(
        p_blocked, mode="active", email_blocked=1, preferred_channel="call", reason="Prefers phone"
    )

    r = admin.get(f"{PROSPECTS}/{p_blocked}/peek")
    assert r.status_code == 200
    assert "mailto:no@ex.com" not in r.text
    assert "Email excluded" in r.text
    assert "tel:8285550111" in r.text
    assert "Prepare draft" in r.text

    p_held = _seed_prospect("Stopped Co", email="stop@ex.com", phone="8285550112")
    _seed_pref(p_held, mode="stopped", reason="Requested no outreach")
    r_held = admin.get(f"{PROSPECTS}/{p_held}/peek")
    assert r_held.status_code == 200
    assert "mailto:" not in r_held.text
    assert "tel:" not in r_held.text
    assert "sms:" not in r_held.text
    assert "Prepare draft" not in r_held.text
    assert "Direct contact links hidden" in r_held.text


@pytest.mark.integration
def test_board_move_writes_audit_preserves_tasks_and_refuses_forged_moves(admin):
    pid = _seed_prospect("Moveable Bistro", qualification="unreviewed")
    tid = _seed_task(pid, title="Check dining room lighting", due_date="2026-12-25")
    before_side = _side_table_snapshot()

    # 1. Valid HTMX move: research -> ready
    r = admin.post(
        f"{PROSPECTS}/{pid}/board-move",
        data={"to": "ready", "expected": "unreviewed"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "Moved Moveable Bistro to Ready to pitch." in r.text
    assert (
        db.one("SELECT qualification FROM prospects WHERE id=?", (pid,))["qualification"]
        == "potential_fit"
    )
    assert _side_table_snapshot() == before_side  # Exact row equality across all side tables
    task = db.one("SELECT done, canceled_at, version FROM tasks WHERE id=?", (tid,))
    assert task["done"] == 0 and task["canceled_at"] is None and task["version"] == 1
    audits = db.all_(
        "SELECT action, diff_json FROM audit_log WHERE entity_type='prospect' AND entity_id=?",
        (pid,),
    )
    assert len(audits) == 1
    assert audits[0]["action"] == "qualification"
    diff = json.loads(audits[0]["diff_json"])
    assert diff["qualification"] == ["unreviewed", "potential_fit"]
    assert diff["lane"] == ["research", "ready"]

    # 2. Repeated identical move is a no-op with zero extra audit rows
    r_dup = admin.post(
        f"{PROSPECTS}/{pid}/board-move",
        data={"to": "ready", "expected": "potential_fit"},
        headers={"HX-Request": "true"},
    )
    assert r_dup.status_code == 200
    assert "already in Ready to pitch" in r_dup.text
    assert (
        len(
            db.all_("SELECT id FROM audit_log WHERE entity_type='prospect' AND entity_id=?", (pid,))
        )
        == 1
    )

    # 3. Fact-gated moves write nothing: contact lanes open the log form, others link to their page
    for target, host, expected in (
        ("handed_off", "#prospect-board-alert", "/handoff"),
        ("contacted", "#prospect-board-log", "What happened with Moveable Bistro?"),
        ("engaged", "#prospect-board-log", "What happened with Moveable Bistro?"),
        ("on_hold", "#prospect-board-alert", "/outreach"),
    ):
        r_ref = admin.post(
            f"{PROSPECTS}/{pid}/board-move",
            data={"to": target, "expected": "potential_fit"},
            headers={"HX-Request": "true"},
        )
        assert r_ref.status_code == 409
        assert r_ref.headers.get("X-Prospect-Board-Refusal") == "1"
        assert r_ref.headers.get("HX-Retarget") == host
        assert r_ref.headers.get("HX-Reswap") == "innerHTML"
        assert expected in r_ref.text
    assert (
        db.one("SELECT qualification FROM prospects WHERE id=?", (pid,))["qualification"]
        == "potential_fit"
    )
    assert _side_table_snapshot() == before_side

    # 4. Stale expected qualification returns 409 and writes nothing
    r_stale = admin.post(
        f"{PROSPECTS}/{pid}/board-move",
        data={"to": "closed", "expected": "unreviewed"},
        headers={"HX-Request": "true"},
    )
    assert r_stale.status_code == 409
    assert "changed in another tab" in r_stale.text
    assert (
        db.one("SELECT qualification FROM prospects WHERE id=?", (pid,))["qualification"]
        == "potential_fit"
    )

    # 5. Close -> Reopen lands in contacted if contact was recorded in the meantime
    assert (
        admin.post(
            f"{PROSPECTS}/{pid}/board-move",
            data={"to": "closed", "expected": "potential_fit"},
            headers={"HX-Request": "true"},
        ).status_code
        == 200
    )
    _seed_contact(pid, channel="email", direction="out", outcome="sent", occurred_on="2026-12-23")
    r_reopen = admin.post(
        f"{PROSPECTS}/{pid}/board-move",
        data={"to": "ready", "expected": "not_fit"},
        headers={"HX-Request": "true"},
    )
    assert r_reopen.status_code == 200
    assert "Reopened Moveable Bistro" in r_reopen.text
    assert "Outreach sent" in r_reopen.text


@pytest.mark.integration
def test_stale_tab_guard_on_prospect_edit_form(admin):
    pid = _seed_prospect("Tab Race Cafe", qualification="unreviewed")
    # Board moves it to potential_fit
    assert (
        admin.post(
            f"{PROSPECTS}/{pid}/board-move",
            data={"to": "ready", "expected": "unreviewed"},
            headers={"HX-Request": "true"},
        ).status_code
        == 200
    )

    # Stale detail tab submits notes with old expected_qualification=unreviewed
    r = admin.post(
        f"{PROSPECTS}/{pid}",
        data={
            "business": "Tab Race Cafe",
            "contact_name": "Maya Chen",
            "email": "maya@aurora.example",
            "phone": "(828) 555-0199",
            "specialty": "fb",
            "source": "Walk-in research",
            "qualification": "unreviewed",
            "expected_qualification": "unreviewed",
            "notes": "Fresh notes I do not want to lose.",
        },
    )
    assert r.status_code == 409
    assert "changed in another tab" in r.text
    assert "Fresh notes I do not want to lose." in r.text
    # Database stayed at potential_fit!
    assert (
        db.one("SELECT qualification FROM prospects WHERE id=?", (pid,))["qualification"]
        == "potential_fit"
    )


@pytest.mark.integration
def test_audit_failure_rolls_back_board_move(admin, monkeypatch):
    pid = _seed_prospect("Rollback Tavern", qualification="unreviewed")

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated audit failure")

    monkeypatch.setattr(audit, "log", boom)
    with pytest.raises(RuntimeError, match="simulated audit failure"):
        commands.move_prospect_on_board(
            pid, target_lane="ready", expected_qualification="unreviewed", today="2026-12-24"
        )
    assert (
        db.one("SELECT qualification FROM prospects WHERE id=?", (pid,))["qualification"]
        == "unreviewed"
    )


@pytest.mark.integration
def test_concurrent_conflicting_board_moves_produce_one_winner_and_one_409(admin):
    pid = _seed_prospect("Race Grill", qualification="unreviewed")

    def attempt(target):
        try:
            commands.move_prospect_on_board(
                pid, target_lane=target, expected_qualification="unreviewed", today="2026-12-24"
            )
            return 200
        except rules.BoardMoveRefused as err:
            return err.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(attempt, ("ready", "closed")))
    assert results == [200, 409]


@pytest.mark.integration
def test_escaping_and_both_css_modes(admin, monkeypatch):
    evil = '<script>alert("xss")</script> & Bistro'
    pid = _seed_prospect(evil, contact_name="<b>Chef</b>", email="x@ex.com")

    for sr_on in (True, False):
        monkeypatch.setattr(config, "SCREENING_ROOM", sr_on)
        r = admin.get(BOARD)
        assert r.status_code == 200
        assert "<script>alert" not in r.text
        assert "&lt;script&gt;alert" in r.text

    r_peek = admin.get(f"{PROSPECTS}/{pid}/peek")
    assert r_peek.status_code == 200
    assert "<script>alert" not in r_peek.text
    assert "<b>Chef</b>" not in r_peek.text


@pytest.mark.integration
def test_http_refusals_out_of_handed_off_held_and_not_interested(admin):
    # 1. Handed-off prospect cannot move to ready or closed
    p_ho = _seed_prospect(
        "Handed Off Co", email="ho@ex.com", phone="8285550120", qualification="potential_fit"
    )
    _seed_handoff(p_ho)
    for target in ("ready", "closed"):
        r = admin.post(
            f"{PROSPECTS}/{p_ho}/board-move",
            data={"to": target, "expected": "potential_fit"},
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 409
        assert r.headers.get("HX-Reswap") == "innerHTML"
        assert "/admin/studio/projects/" in r.text

    # 2. On-hold prospect cannot move to ready (must update outreach preferences)
    p_held = _seed_prospect(
        "Held Co", email="held@ex.com", phone="8285550121", qualification="potential_fit"
    )
    _seed_pref(p_held, mode="stopped", reason="Hold test")
    r_held = admin.post(
        f"{PROSPECTS}/{p_held}/board-move",
        data={"to": "ready", "expected": "potential_fit"},
        headers={"HX-Request": "true"},
    )
    assert r_held.status_code == 409
    assert "/outreach" in r_held.text

    # 3. Closed via not_interested (both alone and combined with not_fit) cannot reopen by drag
    for qual, suffix in (("potential_fit", "122"), ("not_fit", "123")):
        p_ni = _seed_prospect(
            f"Not Interested {qual}",
            email=f"ni{suffix}@ex.com",
            phone=f"8285550{suffix}",
            qualification=qual,
        )
        _seed_contact(
            p_ni,
            channel="email",
            direction="in",
            outcome="not_interested",
            occurred_on="2026-12-20",
        )
        r_ni = admin.post(
            f"{PROSPECTS}/{p_ni}/board-move",
            data={"to": "ready", "expected": qual},
            headers={"HX-Request": "true"},
        )
        assert r_ni.status_code == 409
        assert "#prospect-activity" in r_ni.text


@pytest.mark.integration
def test_closed_and_held_cards_never_show_needs_next_step_and_edit_keeps_board_return(admin):
    p_closed = _seed_prospect(
        "Closed Venue", email="cl@ex.com", phone="8285550130", qualification="not_fit"
    )
    p_ni = _seed_prospect(
        "Declined Venue", email="dc@ex.com", phone="8285550131", qualification="potential_fit"
    )
    _seed_contact(
        p_ni, channel="email", direction="in", outcome="not_interested", occurred_on="2026-12-20"
    )
    p_held = _seed_prospect(
        "Paused Venue", email="ps@ex.com", phone="8285550132", qualification="potential_fit"
    )
    _seed_pref(p_held, mode="stopped", reason="Paused")

    proj = queries.board_projection(today="2026-12-24", show_held=True)
    assert proj["unplanned_count"] == 0

    r = admin.get(f"{BOARD}?show_held=1")
    assert r.status_code == 200
    assert "Needs next step" not in r.text

    # Editing from the board keeps Back to sales board across POST redirect
    r_save = admin.post(
        f"{PROSPECTS}/{p_closed}?board=1&specialty=fb",
        data={
            "business": "Closed Venue",
            "contact_name": "Maya Chen",
            "email": "cl@ex.com",
            "phone": "8285550130",
            "specialty": "fb",
            "source": "Walk-in research",
            "qualification": "not_fit",
            "expected_qualification": "not_fit",
            "notes": "Updated notes from board detour.",
        },
        follow_redirects=True,
    )
    assert r_save.status_code == 200
    assert "Back to sales board" in r_save.text
    assert "/admin/studio/prospects/board?specialty=fb" in r_save.text


@pytest.mark.integration
def test_lane_card_cap_discloses_truncation(admin):
    for i in range(105):
        _seed_prospect(
            f"Volume Prospect {i:03d}",
            email=f"vol{i}@ex.com",
            phone=f"828555{1000 + i:04d}",
            qualification="unreviewed",
        )
    proj = queries.board_projection(today="2026-12-24")
    research_col = next(c for c in proj["columns"] if c["key"] == "research")
    assert research_col["count"] == 105
    assert len(research_col["cards"]) == 100
    assert research_col["truncated"] == 5

    r = admin.get(BOARD)
    assert r.status_code == 200
    assert "Showing first 100 of 105" in r.text


@pytest.mark.integration
def test_outgoing_conversation_is_engagement_but_not_an_incoming_reply(admin):
    pid = _seed_prospect("Blue Hill Listings", specialty="re")
    _seed_contact(pid, channel="call", outcome="conversation", occurred_on="2026-12-24")
    peek = admin.get(f"{PROSPECTS}/{pid}/peek")
    card = peek.context["card"]
    assert card["last_attempt_on"] == "2026-12-24"
    assert card["last_reply_on"] is None
    assert card["lane"] == "engaged"
    assert 'value="Follow up on the conversation"' in peek.text
    assert re.search(r"Last incoming reply</dt>\s*<dd>None recorded</dd>", peek.text)
    assert not admin.get(f"{PROSPECTS}/follow-ups?filter=replies").context["prospects"]


@pytest.mark.integration
def test_incoming_reply_age_survives_later_attempts_and_a_backdated_call(admin):
    pid = _seed_prospect()
    _seed_contact(pid, direction="in", outcome="reply_received", occurred_on="2026-12-17")
    _seed_contact(pid, channel="call", outcome="conversation", occurred_on="2026-12-21")
    _seed_contact(pid, occurred_on="2026-12-24")
    _seed_contact(
        pid, channel="call", direction="in", outcome="conversation", occurred_on="2026-12-02"
    )
    before = _side_table_snapshot()
    peek = admin.get(f"{PROSPECTS}/{pid}/peek")
    assert 'value="Reply and suggest a time"' not in peek.text
    for page in (
        peek,
        admin.get(f"{PROSPECTS}/follow-ups?filter=unplanned"),
        admin.get(f"{PROSPECTS}/{pid}"),
        admin.get(f"{PROSPECTS}/review-work?review=unplanned"),
    ):
        assert page.status_code == 200
        assert "Last incoming reply" in page.text
        assert "2026-12-17</time> · 7 days ago" in page.text
    assert _side_table_snapshot() == before


@pytest.mark.integration
def test_quick_plan_follows_latest_contact_without_resetting_incoming_date(admin):
    pid = _seed_prospect()
    _seed_contact(
        pid, channel="call", direction="in", outcome="conversation", occurred_on="2026-12-23"
    )
    peek = admin.get(f"{PROSPECTS}/{pid}/peek")
    assert 'value="Reply and suggest a time"' in peek.text
    assert "2026-12-23</time> · yesterday" in peek.text
    _seed_contact(pid, occurred_on="2026-12-23")
    after = admin.get(f"{PROSPECTS}/{pid}/peek")
    assert 'value="Reply and suggest a time"' not in after.text
    assert "2026-12-23</time> · yesterday" in after.text
    _seed_contact(pid, channel="call", outcome="not_interested", occurred_on="2026-12-24")
    declined = admin.get(f"{PROSPECTS}/{pid}/peek")
    assert declined.context["card"]["lane"] == "closed"
    assert "2026-12-23</time> · yesterday" in declined.text
    assert "Set a next step" not in declined.text
