"""Home dashboard rollups (app/admin/home_context, rendered by activity.home).

The dashboard is read-only, but it is the page Kevin acts from, so the numbers
have to be honest: the reply queue must surface the longest-waiting leads, and
every "collected" figure must agree with Financials/Reports.
"""

import calendar as cal
import datetime as dt
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import config, db, ratelimit
from app.admin import home_context, prospect_followups, studio
from app.main import app


@pytest.fixture
def admin_client():
    ratelimit._hits.clear()
    with TestClient(app) as client:
        response = client.post(
            "/admin/login",
            data={"password": "test-pw"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        yield client


def _open_inquiries() -> int:
    return db.one(
        "SELECT COUNT(*) AS n FROM inquiries WHERE converted_at IS NULL AND dismissed_at IS NULL"
    )["n"]


def _deposit_paid_invoice(slug: str, total: int, deposit: int, paid_at: str | None = None) -> int:
    """A half-collected invoice: the deposit landed as a real payment event but
    the invoice is still open, so `invoices.paid_at` is null. `paid_at` is the
    stored (UTC) payment timestamp. Returns the client id, for cleanup."""
    client_id = db.run("INSERT INTO clients (name) VALUES (?)", (f"{slug} Co",))
    project_id = db.run(
        "INSERT INTO projects (client_id, title) VALUES (?,?)", (client_id, f"{slug} project")
    )
    invoice_id = db.run(
        """INSERT INTO invoices (project_id, slug, title, total_cents, deposit_cents, status)
           VALUES (?,?,?,?,?, 'deposit_paid')""",
        (project_id, slug, f"{slug} invoice", total, deposit),
    )
    db.run(
        "INSERT INTO payments (invoice_id, amount_cents, kind, created_at) VALUES (?,?, 'deposit',?)",
        (invoice_id, deposit, paid_at or db.one("SELECT datetime('now') AS t")["t"]),
    )
    return client_id


def _drop_client(client_id: int) -> None:
    db.run(
        """DELETE FROM payments WHERE invoice_id IN
           (SELECT i.id FROM invoices i JOIN projects p ON p.id=i.project_id
            WHERE p.client_id=?)""",
        (client_id,),
    )
    db.run(
        "DELETE FROM invoices WHERE project_id IN (SELECT id FROM projects WHERE client_id=?)",
        (client_id,),
    )
    db.run("DELETE FROM projects WHERE client_id=?", (client_id,))
    db.run("DELETE FROM clients WHERE id=?", (client_id,))


# --- context surface ---------------------------------------------------------
#
# Jinja renders an undefined name as the empty string instead of raising, so a
# context key that stops being produced is an invisible hole in the live
# dashboard, not a red test. These pins name every key the handler returns —
# and the keys inside the nested dicts and row lists — so dropping one fails
# here loudly rather than blanking a panel in production.

# Supplied by the framework, not by the handler: `request` from
# TemplateResponse, the other two from render.templates' context processor.
_FRAMEWORK_KEYS = {"request", "csp_nonce", "static_rev"}

_HOME_KEYS = {
    "action_items",
    "activity_24h",
    "base_url",
    "confirmed_n",
    "schedule_through",
    "docs_in_flight",
    "greeting",
    "horizon_shoots",
    "kpi",
    "link_clients",
    "mini_cal",
    "new_inquiries",
    "reply_count",
    "next_steps",
    "oldest_wait_days",
    "on_deck",
    "open_invoices",
    "open_tasks",
    "orphans",
    "outstanding",
    "overdue_inv",
    "pipeline",
    "prospect_work",
    "queue",
    "recent_galleries",
    "recent_paid",
    "retainer_drafts",
    "revenue",
    "revenue_months",
    "today_str",
    "upcoming_n",
}

# Column sets of the raw-row lists, spelled out so a dropped SELECT column is a
# failure here rather than a blank cell on the dashboard.
_ROW_KEYS = {
    "orphans": {"id", "slug", "title"},
    "link_clients": {"id", "name", "company"},
    "open_tasks": {
        "id",
        "title",
        "due_date",
        "project_id",
        "project_title",
        "prospect_id",
        "business",
        "overdue",
    },
    "horizon_shoots": {
        "id",
        "title",
        "url",
        "start_utc",
        "missing_address",
        "needs_link",
        "days_out",
        "day",
        "mon",
        "aerial",
    },
    "open_invoices": {
        "id",
        "title",
        "total_cents",
        "deposit_cents",
        "outstanding_cents",
        "status",
        "due_date",
        "client_name",
        "company",
        "overdue",
    },
    "recent_paid": {"id", "title", "total_cents", "paid_at", "client_name", "company"},
    "activity_24h": {"kind", "who", "detail", "ts"},
    "docs_in_flight": {"kind", "status", "title", "client_name", "company", "ts", "url"},
    "recent_galleries": {
        "id",
        "title",
        "published",
        "client_id",
        "client_company",
        "client_name",
        "cover_id",
        "n_assets",
    },
    "queue": {
        "id",
        "name",
        "initials",
        "age_days",
        "context",
        "second",
        "evidence",
        "action",
        "key",
        "converted",
        "url",
    },
    "revenue_months": {"label", "cents", "pct", "current"},
    "pipeline": {"key", "label", "n", "projects"},
    "next_steps": {"tone", "key", "text", "url"},
    "on_deck": {
        "lane",
        "stock",
        "title",
        "meta",
        "note",
        "url",
        "action",
        "badge",
        "key",
        "second",
    },
}

_NESTED_KEYS = {
    "kpi": {"inquiries_delta", "bookings_delta", "collected_7d_cents"},
    "prospect_work": {
        "reply_total",
        "reply_url",
        "due_total",
        "overdue_total",
        "held_total",
        "due_url",
        "held_url",
    },
    "revenue": {
        "paid_cents",
        "paid_n",
        "outstanding_cents",
        "goal_cents",
        "goal_pct",
        "month_label",
    },
    "mini_cal": {"weeks", "shoot_days", "today_day", "month_label"},
    "outstanding": {"n", "cents"},
}


@pytest.fixture
def seeded_dashboard():
    """Enough studio to light up every panel at once.

    The row-shape pins are only real if no list is empty, so this seeds one of
    each: a stale lead, an overdue invoice, a paid invoice, a draft gallery with
    an asset, an orphaned published gallery, a task, a shoot inside the horizon,
    a payment, a proposal in flight and a project awaiting its retainer. The
    ages are deliberately extreme so the seeded rows survive each panel's
    ORDER BY … LIMIT against whatever else the shared suite database holds.
    """
    client_id = db.run(
        "INSERT INTO clients (name, company) VALUES (?,?)", ("Context Pin", "Context Pin LLC")
    )
    project_id = db.run(
        """INSERT INTO projects (client_id, title, status, shoot_date, stage_changed_at)
           VALUES (?,?, 'contract_signed', date('now', 'localtime', '+2 days'),
                   datetime('now', '-30 days'))""",
        (client_id, "Context Pin Shoot"),
    )
    overdue_id = db.run(
        """INSERT INTO invoices (project_id, slug, title, total_cents, status, due_date, sent_at)
           VALUES (?,?,?,?, 'sent', date('now', 'localtime', '-500 days'),
                   datetime('now', '-500 days'))""",
        (project_id, "ctx-pin-overdue", "Context Pin overdue", 250_000),
    )
    paid_id = db.run(
        """INSERT INTO invoices (project_id, slug, title, total_cents, status, paid_at)
           VALUES (?,?,?,?, 'paid', datetime('now'))""",
        (project_id, "ctx-pin-paid", "Context Pin paid", 120_000),
    )
    db.run(
        """INSERT INTO payments (invoice_id, stripe_event_id, amount_cents, kind)
           VALUES (?,?,?, 'full')""",
        (paid_id, "evt_ctx_pin", 120_000),
    )
    db.run(
        """INSERT INTO proposals (project_id, slug, title, total_cents, status, sent_at)
           VALUES (?,?,?,?, 'sent', datetime('now'))""",
        (project_id, "ctx-pin-proposal", "Context Pin proposal", 300_000),
    )
    task_id = db.run(
        "INSERT INTO tasks (title, due_date, project_id) VALUES (?, date('now','-400 days'), ?)",
        ("Context Pin task", project_id),
    )
    draft_gallery = db.run(
        """INSERT INTO galleries (slug, title, pin, published, type, client_id)
           VALUES (?,?, '0000', 0, 'gallery', ?)""",
        ("ctx-pin-draft", "Context Pin draft", client_id),
    )
    db.run(
        """INSERT INTO assets (gallery_id, kind, filename, stored, status)
           VALUES (?, 'photo', 'ctx-pin.jpg', 'ctx-pin.jpg', 'ready')""",
        (draft_gallery,),
    )
    orphan_gallery = db.run(
        """INSERT INTO galleries (slug, title, pin, published, type, client_id)
           VALUES (?,?, '0000', 1, 'gallery', NULL)""",
        ("ctx-pin-orphan", "Context Pin orphan"),
    )
    stale_lead = db.run(
        """INSERT INTO inquiries (name, email, business, message, service, created_at)
           VALUES (?,?,?,?,?, datetime('now', '-2000 days'))""",
        ("Context Pin Lead", "ctx-pin@example.com", "Pin Diner", "hello?", "Menu shoot"),
    )
    fresh_lead = db.run(
        """INSERT INTO inquiries (name, email, business, message)
           VALUES (?,?,?,?)""",
        ("Context Pin Fresh", "ctx-pin-fresh@example.com", "Pin Cafe", "just now"),
    )
    try:
        yield {"client_id": client_id, "project_id": project_id}
    finally:
        db.run("DELETE FROM inquiries WHERE id IN (?,?)", (stale_lead, fresh_lead))
        db.run("DELETE FROM assets WHERE gallery_id=?", (draft_gallery,))
        db.run("DELETE FROM galleries WHERE id IN (?,?)", (draft_gallery, orphan_gallery))
        db.run("DELETE FROM tasks WHERE id=?", (task_id,))
        db.run("DELETE FROM proposals WHERE project_id=?", (project_id,))
        db.run("DELETE FROM payments WHERE invoice_id IN (?,?)", (overdue_id, paid_id))
        db.run("DELETE FROM invoices WHERE id IN (?,?)", (overdue_id, paid_id))
        db.run("DELETE FROM projects WHERE id=?", (project_id,))
        db.run("DELETE FROM clients WHERE id=?", (client_id,))


@pytest.mark.integration
def test_home_publishes_exactly_this_set_of_context_keys(admin_client, seeded_dashboard):
    """The whole context surface, named. Anything added or dropped fails here."""
    ctx = admin_client.get("/admin/home").context
    assert set(ctx) - _FRAMEWORK_KEYS == _HOME_KEYS


@pytest.mark.integration
@pytest.mark.parametrize(
    ("status", "total", "deposit", "expected"),
    [
        ("sent", 200000, 50000, "$2,000.00 outstanding"),
        ("deposit_paid", 200001, 50000, "$1,500.01 outstanding"),
        ("viewed", 1, 0, "$0.01 outstanding"),
        ("deposit_paid", 50000, 50000, None),
        ("sent", 0, 0, None),
    ],
)
def test_overdue_card_shows_only_unpaid_balance(
    admin_client, seeded_dashboard, status, total, deposit, expected
):
    iid = db.one("SELECT id FROM invoices WHERE slug='ctx-pin-overdue'")["id"]
    db.run(
        "UPDATE invoices SET status=?, total_cents=?, deposit_cents=? WHERE id=?",
        (status, total, deposit, iid),
    )
    if status == "deposit_paid":
        db.run(
            "INSERT INTO payments (invoice_id, kind, amount_cents) VALUES (?, 'deposit', ?)",
            (iid, deposit),
        )
    ctx = admin_client.get("/admin/home").context
    cards = [c for c in ctx["on_deck"] if c["key"] == f"inv_overdue:{iid}"]
    if expected is None:
        assert not cards
        assert all(i["id"] != iid for i in ctx["open_invoices"])
    else:
        assert len(cards) == 1
        assert expected in cards[0]["title"]
        assert cards[0]["badge"] == "LATE"


@pytest.mark.integration
def test_home_row_lists_are_populated_and_keep_their_columns(admin_client, seeded_dashboard):
    """Every list panel has rows, and every row carries exactly its columns."""
    ctx = admin_client.get("/admin/home").context
    for name, expected in _ROW_KEYS.items():
        rows = ctx[name]
        assert rows, f"{name} is empty — the shape pin below would not bite"
        for row in rows:
            assert set(row.keys()) == expected, name


@pytest.mark.integration
def test_home_nested_dicts_keep_their_keys(admin_client, seeded_dashboard):
    """The four composed dicts, whose keys templates read as `revenue.goal_pct`
    and friends — a dropped one renders blank rather than raising."""
    ctx = admin_client.get("/admin/home").context
    for name, expected in _NESTED_KEYS.items():
        assert set(ctx[name].keys()) == expected, name


@pytest.mark.integration
def test_home_scalar_values_keep_their_types(admin_client, seeded_dashboard):
    """Cheap value pins for the keys with no rows of their own — enough that a
    key surviving as the wrong thing (None, a stray string) still fails."""
    ctx = admin_client.get("/admin/home").context

    assert ctx["greeting"] in ("Good morning", "Good afternoon", "Good evening")
    assert ctx["today_str"] == dt.date.today().strftime("%A, %B %-d")
    assert ctx["base_url"] == config.BASE_URL
    for name in ("new_inquiries", "upcoming_n", "overdue_inv", "retainer_drafts", "action_items"):
        assert isinstance(ctx[name], int), name
    assert ctx["action_items"] == ctx["overdue_inv"] + ctx["retainer_drafts"] + _tasks_due()
    assert ctx["oldest_wait_days"] == ctx["queue"][0]["age_days"]
    assert len(ctx["revenue_months"]) == 6
    assert [s["key"] for s in ctx["pipeline"]] == [k for k, _ in home_context.PIPELINE_STAGES]
    assert ctx["mini_cal"]["today_day"] == dt.date.today().day


def _tasks_due() -> int:
    return db.one(
        "SELECT COUNT(*) AS n FROM tasks WHERE done=0 AND canceled_at IS NULL AND due_date IS NOT NULL "
        "AND due_date <= date('now', 'localtime')"
    )["n"]


# --- one financial clock ------------------------------------------------------
#
# Home used to read dt.date.today() and SQLite's own date('now','localtime'),
# neither of which a test can pin, so nothing below could be asserted at all.
# Both are now the one monkeypatchable studio wall-clock, studio._today().

_PINNED = dt.date(2027, 4, 15)


@pytest.fixture
def pinned_clock(monkeypatch):
    """The studio clock frozen far from any real 'now', so a panel that quietly
    kept its own clock reads a different month, not merely a different second."""
    assert _PINNED != dt.date.today(), "the pin must not coincide with the real day"
    monkeypatch.setattr(studio, "_today", lambda: _PINNED)
    return _PINNED


@pytest.fixture
def clock_boundary_rows():
    """One row on each side of every date boundary Home judges, dated relative
    to the pinned day — far enough from the real day that the real clock puts
    all of them on the same (wrong) side."""
    client_id = db.run("INSERT INTO clients (name) VALUES (?)", ("Clock Pin Co",))
    project_id = db.run(
        "INSERT INTO projects (client_id, title, status, shoot_date) VALUES (?,?, 'session_planning', ?)",
        (client_id, "Clock Pin Shoot", (_PINNED + dt.timedelta(days=3)).isoformat()),
    )
    late_id = db.run(
        """INSERT INTO invoices (project_id, slug, title, total_cents, status, due_date)
           VALUES (?,?,?,?, 'sent', ?)""",
        (
            project_id,
            "clock-pin-late",
            "Clock Pin late",
            90_000,
            (_PINNED - dt.timedelta(days=1)).isoformat(),
        ),
    )
    early_id = db.run(
        """INSERT INTO invoices (project_id, slug, title, total_cents, status, due_date)
           VALUES (?,?,?,?, 'sent', ?)""",
        (
            project_id,
            "clock-pin-early",
            "Clock Pin early",
            80_000,
            (_PINNED + dt.timedelta(days=1)).isoformat(),
        ),
    )
    overdue_task = db.run(
        "INSERT INTO tasks (title, due_date, project_id) VALUES (?,?,?)",
        ("Clock Pin overdue task", (_PINNED - dt.timedelta(days=1)).isoformat(), project_id),
    )
    future_task = db.run(
        "INSERT INTO tasks (title, due_date, project_id) VALUES (?,?,?)",
        ("Clock Pin future task", (_PINNED + dt.timedelta(days=1)).isoformat(), project_id),
    )
    try:
        yield {"project_id": project_id, "late": late_id, "early": early_id}
    finally:
        db.run("DELETE FROM tasks WHERE id IN (?,?)", (overdue_task, future_task))
        db.run("DELETE FROM invoices WHERE id IN (?,?)", (late_id, early_id))
        db.run("DELETE FROM projects WHERE id=?", (project_id,))
        db.run("DELETE FROM clients WHERE id=?", (client_id,))


@pytest.mark.integration
def test_every_dated_home_panel_reads_the_pinned_studio_clock(admin_client, pinned_clock):
    """The greeting, the revenue reel, the month-to-date snapshot and the mini
    calendar all print the pinned day. Any one of them still reading its own
    clock would print the real month here."""
    ctx = admin_client.get("/admin/home").context

    assert ctx["today_str"] == "Thursday, April 15"
    assert [m["label"] for m in ctx["revenue_months"]] == ["NOV", "DEC", "JAN", "FEB", "MAR", "APR"]
    assert ctx["revenue"]["month_label"] == "April"
    assert ctx["mini_cal"]["month_label"] == "April 2027"
    assert ctx["mini_cal"]["today_day"] == 15
    assert ctx["mini_cal"]["weeks"] == cal.Calendar(firstweekday=6).monthdayscalendar(2027, 4)


@pytest.mark.integration
def test_home_row_boundaries_are_judged_on_the_pinned_studio_clock(
    admin_client, pinned_clock, clock_boundary_rows
):
    """The boundaries that decide what a row SAYS, not just what a label reads:
    days-out on the horizon, LATE on an invoice, red on a task. Each is asserted
    on both sides so a boundary stuck on the real clock fails rather than
    happening to agree."""
    ctx = admin_client.get("/admin/home").context

    shoot = next(s for s in ctx["horizon_shoots"] if s["title"] == "Clock Pin Shoot")
    assert shoot["days_out"] == 3
    assert ctx["upcoming_n"] >= 1

    by_title = {i["title"]: i for i in ctx["open_invoices"]}
    assert by_title["Clock Pin late"]["overdue"]
    assert not by_title["Clock Pin early"]["overdue"]

    tasks = {t["title"]: t for t in ctx["open_tasks"]}
    assert tasks["Clock Pin overdue task"]["overdue"]
    assert not tasks["Clock Pin future task"]["overdue"]


@pytest.mark.integration
def test_mini_calendar_dots_come_from_the_month_it_draws(
    admin_client, pinned_clock, clock_boundary_rows
):
    """The grid and the dots on it are one panel: a shoot in the pinned month
    dots the pinned grid. Selecting dots by SQLite's own month would leave the
    April 2027 grid wearing whatever the real month's shoots were."""
    ctx = admin_client.get("/admin/home").context

    assert (_PINNED + dt.timedelta(days=3)).day in ctx["mini_cal"]["shoot_days"]


@pytest.mark.integration
def test_reply_queue_shows_the_oldest_leads_and_counts_all_of_them(admin_client):
    """Eight open inquiries: the six oldest fill the queue (the oldest first),
    and the headline reports all eight — not the length of the slice."""
    baseline = _open_inquiries()
    ids = []
    try:
        for i in range(8):
            ids.append(
                db.run(
                    """INSERT INTO inquiries (name, email, message, created_at)
                       VALUES (?,?,?, datetime('now', ?))""",
                    (
                        f"Queue Lead {i}",
                        f"queue-lead-{i}@example.com",
                        "waiting on a reply",
                        f"-{400 - i} days",
                    ),
                )
            )

        response = admin_client.get("/admin/home")
        assert response.status_code == 200
        ctx = response.context

        assert ctx["new_inquiries"] == baseline + 8
        queue = ctx["queue"]
        assert len(queue) == 6
        assert queue[0]["name"] == "Queue Lead 0"
        assert [q["name"] for q in queue] == [f"Queue Lead {i}" for i in range(6)]
        assert ctx["oldest_wait_days"] == queue[0]["age_days"] >= 399

        # the On Deck reply lane deals the same corrected rows
        replies = [c for c in ctx["on_deck"] if c["lane"] == "reply"]
        assert replies and replies[0]["title"] == "Reply to Queue Lead 0"

        page = response.text
        assert f"{baseline + 8} inquir" in page
        assert "Convert Queue Lead 0" in page
    finally:
        for inquiry_id in ids:
            db.run("DELETE FROM inquiries WHERE id=?", (inquiry_id,))


@pytest.mark.integration
def test_reply_queue_ages_a_lead_against_the_same_clock_that_stamped_it(admin_client):
    """inquiries.created_at is SQLite datetime('now'), i.e. UTC. Ageing it
    against a naive local now subtracts the zone offset from every lead, so
    west of Greenwich a lead that has waited three full days reports "2d" for
    part of every day — the queue under-reports exactly the thing it exists to
    escalate. Pins a real offset because CI runs UTC, where the bug is invisible.
    """
    prev = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    inquiry_id = None
    try:
        inquiry_id = db.run(
            """INSERT INTO inquiries (name, email, message, created_at)
               VALUES (?,?,?, datetime('now', '-3 days'))""",
            ("Offset Lead", "offset-lead@example.com", "waiting on a reply"),
        )
        queue = admin_client.get("/admin/home").context["queue"]
        row = next(q for q in queue if q["name"] == "Offset Lead")
        assert row["age_days"] == 3
    finally:
        if inquiry_id is not None:
            db.run("DELETE FROM inquiries WHERE id=?", (inquiry_id,))
        if prev is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = prev
        time.tzset()


@pytest.mark.integration
def test_home_collected_counts_a_deposit_on_a_still_open_invoice(admin_client):
    """A deposit paid against an invoice that is still open is collected cash.
    Home used to read invoices.total_cents stamped by paid_at, so it showed $0
    for that invoice while Financials — reading the payments table — showed the
    deposit. Both pages now answer the same question the same way."""
    before = admin_client.get("/admin/home").context
    client_id = _deposit_paid_invoice("home-collected-deposit", 100_000, 30_000)
    try:
        ctx = admin_client.get("/admin/home").context
        assert ctx["revenue"]["paid_cents"] == before["revenue"]["paid_cents"] + 30_000
        assert ctx["kpi"]["collected_7d_cents"] == before["kpi"]["collected_7d_cents"] + 30_000
        # the invoice is still open — nothing here depends on invoices.paid_at
        inv = db.one("SELECT status, paid_at FROM invoices WHERE slug='home-collected-deposit'")
        assert inv["status"] == "deposit_paid" and inv["paid_at"] is None

        # same window, same number as the money page
        fin = admin_client.get("/admin/financials?range=month").context
        collected = next(c for c in fin["cards"] if c["label"] == "Collected")
        assert collected["value"] == f"${ctx['revenue']['paid_cents'] / 100:,.2f}"
    finally:
        _drop_client(client_id)


@pytest.mark.integration
def test_month_money_buckets_an_evening_payment_in_the_local_month(admin_client):
    """A 9:30 PM payment on the last of the month is that month's money. It is
    stored UTC, where the same instant is already the first of the next month,
    so both the reel and the month-to-date headline must bucket in local time."""
    original_tz = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        first_of_month = dt.date.today().replace(day=1)
        last_month = first_of_month - dt.timedelta(days=1)
        # 21:30 local on the last of last month, as SQLite stores it
        stored_utc = f"{first_of_month.isoformat()} 01:30:00"

        def month_cents(ctx, day):
            label = day.strftime("%b").upper()
            return next(m["cents"] for m in ctx["revenue_months"] if m["label"] == label)

        before = admin_client.get("/admin/home").context
        client_id = _deposit_paid_invoice("home-month-edge", 50_000, 12_500, paid_at=stored_utc)
        try:
            ctx = admin_client.get("/admin/home").context
            assert month_cents(ctx, last_month) == month_cents(before, last_month) + 12_500
            # …and it stays out of this month, on the bar and in the headline
            assert month_cents(ctx, first_of_month) == month_cents(before, first_of_month)
            assert ctx["revenue"]["paid_cents"] == before["revenue"]["paid_cents"]
        finally:
            _drop_client(client_id)
    finally:
        if original_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original_tz
        time.tzset()


@pytest.mark.integration
def test_the_wire_carries_favourites_and_client_notes(admin_client):
    """The two signals a photographer most wants used to happen in silence.

    Favouriting is the strongest buying signal in the business, and a client
    note is a change request; neither reached the owner anywhere.
    """
    gid = db.run(
        "INSERT INTO galleries (slug,title,pin,published) VALUES (?,?,?,1)",
        ("wire-signals", "Copper Crane — Dinner", "1234"),
    )
    vid = db.run(
        "INSERT INTO visitors (gallery_id,token) VALUES (?,?)", (gid, "wire-visitor-token")
    )
    assets = [
        db.run(
            "INSERT INTO assets (gallery_id,kind,filename,stored,status) "
            "VALUES (?,'photo',?,?,'ready')",
            (gid, f"w{n}.jpg", f"w{n}.jpg"),
        )
        for n in range(3)
    ]
    try:
        for asset_id in assets:
            db.run("INSERT INTO favorites (visitor_id, asset_id) VALUES (?,?)", (vid, asset_id))
        db.run(
            """INSERT INTO video_comments
               (asset_id, gallery_id, visitor_id, author_role, timecode, body)
               VALUES (?,?,?,'client',0,?)""",
            (assets[0], gid, vid, "Can we get a tighter crop on this one?"),
        )
        # The studio's own reply is not news to the studio.
        db.run(
            """INSERT INTO video_comments
               (asset_id, gallery_id, visitor_id, author_role, timecode, body)
               VALUES (?,?,NULL,'admin',0,?)""",
            (assets[0], gid, "On it"),
        )

        wire = admin_client.get("/admin/home").context["activity_24h"]
        by_kind = {row["kind"]: row for row in wire}

        assert "favorite" in by_kind, "a client circling their picks never reached the deck"
        # Three favourites are ONE event, not three rows — otherwise a 40-frame
        # selection pushes everything else off an eight-row wire.
        assert len([r for r in wire if r["kind"] == "favorite"]) == 1
        assert by_kind["favorite"]["who"] == "Copper Crane — Dinner"
        assert by_kind["favorite"]["detail"] == "circled 3 takes"

        assert "note" in by_kind, "a client change request never reached the deck"
        assert "tighter crop" in by_kind["note"]["detail"]
        assert not any("On it" in (r["detail"] or "") for r in wire), "studio reply echoed back"
    finally:
        db.run("DELETE FROM video_comments WHERE gallery_id=?", (gid,))
        db.run(
            "DELETE FROM favorites WHERE asset_id IN (SELECT id FROM assets WHERE gallery_id=?)",
            (gid,),
        )
        db.run("DELETE FROM assets WHERE gallery_id=?", (gid,))
        db.run("DELETE FROM visitors WHERE gallery_id=?", (gid,))
        db.run("DELETE FROM galleries WHERE id=?", (gid,))


@pytest.mark.integration
def test_a_single_favourite_reads_as_one_take(admin_client):
    """'circled 1 takes' is the kind of thing that makes a dashboard look cheap."""
    gid = db.run(
        "INSERT INTO galleries (slug,title,pin,published) VALUES (?,?,?,1)",
        ("wire-singular", "One Frame", "1234"),
    )
    vid = db.run("INSERT INTO visitors (gallery_id,token) VALUES (?,?)", (gid, "wire-singular-tok"))
    aid = db.run(
        "INSERT INTO assets (gallery_id,kind,filename,stored,status) "
        "VALUES (?,'photo','s.jpg','s.jpg','ready')",
        (gid,),
    )
    try:
        db.run("INSERT INTO favorites (visitor_id, asset_id) VALUES (?,?)", (vid, aid))
        wire = admin_client.get("/admin/home").context["activity_24h"]
        row = next(r for r in wire if r["kind"] == "favorite" and r["who"] == "One Frame")
        assert row["detail"] == "circled 1 take"
    finally:
        db.run(
            "DELETE FROM favorites WHERE asset_id IN (SELECT id FROM assets WHERE gallery_id=?)",
            (gid,),
        )
        db.run("DELETE FROM assets WHERE gallery_id=?", (gid,))
        db.run("DELETE FROM visitors WHERE gallery_id=?", (gid,))
        db.run("DELETE FROM galleries WHERE id=?", (gid,))


# --- due prospect work on Home (Sales Workbench S5 / section 5.D) ------------


def _insert_prospect(
    pids: list[int],
    business: str,
    *,
    due_date: str | None = None,
    task_title: str = "Send menu sample",
    qualification: str = "potential_fit",
    done: int = 0,
    canceled_at: str | None = None,
) -> tuple[int, int | None]:
    pid = db.run(
        "INSERT INTO prospects (business, source, qualification, business_key, contact_key) "
        "VALUES (?, 'Synthetic fixture', ?, ?, '')",
        (business, qualification, business.casefold()),
    )
    pids.append(pid)
    tid = None
    if due_date is not None:
        done_at = f"{due_date} 12:00:00" if done else None
        tid = db.run(
            "INSERT INTO tasks (title, due_date, prospect_id, done, done_at, canceled_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_title, due_date, pid, done, done_at, canceled_at),
        )
    return pid, tid


def _insert_pref(
    prospect_id: int,
    *,
    mode: str = "active",
    snoozed_until: str | None = None,
    email_blocked: int = 0,
    sms_blocked: int = 0,
    call_blocked: int = 0,
    reason: str = "Synthetic preference",
) -> None:
    db.run(
        """INSERT INTO prospect_outreach_preferences
           (prospect_id, mode, snoozed_until, email_blocked, sms_blocked, call_blocked,
            reason, version, last_command_digest)
           VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'home-test-digest')""",
        (prospect_id, mode, snoozed_until, email_blocked, sms_blocked, call_blocked, reason),
    )


def _insert_handoff(
    prospect_id: int,
    client_id: int,
    project_id: int,
    *,
    operation_key: str,
    task_id: int | None = None,
    task_disposition: str = "none",
) -> None:
    db.run(
        """INSERT INTO prospect_handoffs
           (prospect_id, client_id, project_id, operation_key, request_digest,
            prospect_snapshot, photography_need, task_id, task_disposition)
           VALUES (?, ?, ?, ?, 'home-test-digest', '{}', 'Menu photography', ?, ?)""",
        (prospect_id, client_id, project_id, operation_key, task_id, task_disposition),
    )


def _drop_prospects(prospect_ids: list[int]) -> None:
    if not prospect_ids:
        return
    marks = ",".join("?" for _ in prospect_ids)
    db.run(
        f"DELETE FROM prospect_outreach_preferences WHERE prospect_id IN ({marks})", prospect_ids
    )
    db.run(f"DELETE FROM prospect_handoffs WHERE prospect_id IN ({marks})", prospect_ids)
    db.run(f"DELETE FROM tasks WHERE prospect_id IN ({marks})", prospect_ids)
    db.run(f"DELETE FROM prospects WHERE id IN ({marks})", prospect_ids)


@pytest.mark.unit
def test_prospect_restriction_note_never_implies_consent():
    assert (
        home_context._prospect_restriction_note({"blocked": [], "preference_conflict": False}) == ""
    )
    note = home_context._prospect_restriction_note(
        {"blocked": ["email"], "preference_conflict": False}
    )
    assert "Excluded: email" in note
    assert "no consent implied" in note
    assert "allowed" not in note.lower()
    both = home_context._prospect_restriction_note(
        {"blocked": ["email", "sms"], "preference_conflict": True}
    )
    assert "Excluded: email, sms" in both
    assert "Conflicting channel preferences" in both


@pytest.mark.unit
def test_on_deck_ranks_prospects_between_replies_and_shipping_with_8_cap():
    today_iso = "2027-04-15"
    invoices = [
        {
            "id": 1,
            "title": "Invoice A",
            "total_cents": 50_000,
            "outstanding_cents": 50_000,
            "due_date": "2027-04-10",
            "client_name": "Sam",
            "company": "Harbor Co",
            "overdue": True,
        }
    ]
    queue = [
        {
            "id": 2,
            "name": "Morgan",
            "age_days": 3,
            "context": "Menu shoot",
            "action": "Reply",
            "key": "inq_reply:2",
            "converted": False,
            "url": "/admin/inbox?tab=review&sel=2",
            "evidence": "No reply recorded.",
            "second": "Draft proposal",
        }
    ]
    due_prospects = [
        {
            "id": 10 + i,
            "business": f"Bistro {i}",
            "title": f"Follow up {i}",
            "due_date": "2027-04-14" if i == 0 else today_iso,
            "outreach": {"blocked": [], "preference_conflict": False},
        }
        for i in range(9)
    ]
    galleries = [
        {
            "id": 3,
            "title": "Draft Shoot",
            "published": 0,
            "n_assets": 4,
            "client_company": "Harbor Co",
            "client_name": "Sam",
        }
    ]
    next_steps = [
        {"key": "inv_overdue:1", "tone": "warn", "text": "inv", "url": "/admin/studio/invoices/1"},
        {"key": "inq_reply:2", "tone": "warn", "text": "inq", "url": "/admin/inbox"},
        {
            "key": "retainer_send:4",
            "tone": "info",
            "text": "Send retainer",
            "url": "/admin/studio/projects/4",
        },
    ]

    deck = home_context._ctx_on_deck(
        next_steps, set(), invoices, queue, due_prospects, galleries, today_iso
    )
    assert len(deck) == 8
    assert [c["lane"] for c in deck] == ["money", "reply"] + ["prospect"] * 6
    assert deck[2]["badge"] == "Overdue"
    assert deck[2]["action"] == "Review"
    assert deck[2]["key"] is None
    assert deck[2]["url"] == "/admin/studio/prospects/review-work?review=due&prospect_id=10"
    assert deck[3]["badge"] == "Due today"

    # With only one prospect, shipping and booking still follow after prospect.
    small = home_context._ctx_on_deck(
        next_steps, set(), invoices, queue, due_prospects[:1], galleries, today_iso
    )
    assert [c["lane"] for c in small] == ["money", "reply", "prospect", "shipping", "booking"]


@pytest.mark.integration
def test_home_surfaces_due_prospects_replaces_quiet_hero_and_stays_read_only(
    admin_client, pinned_clock
):
    """Due/overdue prospects land on Home in (due_date, id) order, keep not_fit
    and handed-off obligations, link to guided review, escape untrusted text,
    replace the quiet-morning hero sentence, and write zero rows."""
    today = pinned_clock
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    today_iso = today.isoformat()
    tomorrow = (today + dt.timedelta(days=1)).isoformat()

    pids: list[int] = []
    client_id = None
    try:
        p_overdue, _ = _insert_prospect(
            pids, "Cedar Bistro", due_date=yesterday, task_title="Share dinner menu samples"
        )
        p_today, _ = _insert_prospect(
            pids,
            "Alder Bakery <script>alert(1)</script>",
            due_date=today_iso,
            task_title="Confirm morning pastry shoot <b>date</b>",
        )
        p_not_fit, _ = _insert_prospect(
            pids,
            "Not Fit Diner",
            due_date=today_iso,
            task_title="Close out pending follow-up",
            qualification="not_fit",
        )
        p_handoff, t_handoff = _insert_prospect(
            pids, "Linked Roasters", due_date=today_iso, task_title="Check retained follow-up"
        )
        _insert_prospect(pids, "Tomorrow Cafe", due_date=tomorrow, task_title="Wait until tomorrow")
        _insert_prospect(
            pids, "Done Kitchen", due_date=yesterday, task_title="Already finished", done=1
        )

        client_id = db.run("INSERT INTO clients (name) VALUES (?)", ("Linked Roasters Co",))
        project_id = db.run(
            "INSERT INTO projects (client_id, title, status) VALUES (?, 'Roasters Shoot', 'proposal_sent')",
            (client_id,),
        )
        _insert_handoff(
            p_handoff,
            client_id,
            project_id,
            operation_key="home-test-handoff-01",
            task_id=t_handoff,
            task_disposition="keep",
        )

        # Snapshot write-table counts before visiting Home (must be strictly read-only).
        before_counts = {
            table: db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"]
            for table in (
                "tasks",
                "prospect_contact_events",
                "audit_log",
                "dismissed_nudges",
                "jobs",
            )
        }

        resp = admin_client.get("/admin/home")
        assert resp.status_code == 200
        ctx = resp.context
        html = resp.text

        after_counts = {
            table: db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"]
            for table in (
                "tasks",
                "prospect_contact_events",
                "audit_log",
                "dismissed_nudges",
                "jobs",
            )
        }
        assert after_counts == before_counts

        assert ctx["prospect_work"]["due_total"] == 4
        assert ctx["prospect_work"]["overdue_total"] == 1
        assert ctx["prospect_work"]["held_total"] == 0

        prospect_cards = [c for c in ctx["on_deck"] if c["lane"] == "prospect"]
        assert [c["title"] for c in prospect_cards] == [
            "Cedar Bistro",
            "Alder Bakery <script>alert(1)</script>",
            "Not Fit Diner",
            "Linked Roasters",
        ]
        assert prospect_cards[0]["badge"] == "Overdue"
        assert f"Share dinner menu samples · due {yesterday}" == prospect_cards[0]["meta"]
        assert (
            prospect_cards[0]["url"]
            == f"/admin/studio/prospects/review-work?review=due&prospect_id={p_overdue}"
        )
        assert prospect_cards[0]["action"] == "Review"
        assert prospect_cards[0]["key"] is None
        assert prospect_cards[1]["badge"] == "Due today"
        assert "Tomorrow Cafe" not in html
        assert "Done Kitchen" not in html
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "Inbox clear, nothing owed" not in html
        assert "Deck clear" not in html
        assert "data-deck-readonly" in html
        assert "4 due prospects" in html
        assert "/admin/studio/prospects/follow-ups?filter=due" in html
        assert "/admin/studio/prospects/follow-ups?filter=held" in html

        # Direct review link lands on that exact prospect in the due queue.
        review = admin_client.get(prospect_cards[0]["url"])
        assert review.status_code == 200
        assert "Cedar Bistro" in review.text
    finally:
        _drop_prospects(pids)
        if client_id is not None:
            _drop_client(client_id)


@pytest.mark.integration
def test_home_keeps_8_card_cap_while_counting_all_due_prospects_even_when_deck_is_full(
    admin_client, pinned_clock
):
    """Both cap cases: (1) 10 due prospects cap at 8 cards while showing 10 due,
    and (2) 8 higher-priority cards fill the deck so 0 prospect cards fit yet
    the independent due count still reports all eligible due prospects."""
    today = pinned_clock
    pids: list[int] = []
    inquiry_ids: list[int] = []
    client_id = None
    try:
        for i in range(10):
            due = (today - dt.timedelta(days=10 - i)).isoformat()
            _insert_prospect(pids, f"Cap Bistro {i:02d}", due_date=due, task_title=f"Call {i:02d}")

        resp = admin_client.get("/admin/home")
        ctx = resp.context
        assert len(ctx["on_deck"]) == 8
        assert ctx["prospect_work"]["due_total"] == 10
        assert "10 due prospects" in resp.text

        # Now flood money + reply lanes with 8 higher-priority items so 0 prospect cards fit.
        client_id = db.run("INSERT INTO clients (name) VALUES (?)", ("Flood Client",))
        project_id = db.run(
            "INSERT INTO projects (client_id, title) VALUES (?, 'Flood Shoot')", (client_id,)
        )
        for i in range(4):
            db.run(
                """INSERT INTO invoices (project_id, slug, title, total_cents, status, due_date)
                   VALUES (?, ?, ?, 50000, 'sent', ?)""",
                (
                    project_id,
                    f"flood-inv-{i}",
                    f"Flood Invoice {i}",
                    (today - dt.timedelta(days=5)).isoformat(),
                ),
            )
        for i in range(4):
            inquiry_ids.append(
                db.run(
                    """INSERT INTO inquiries (name, email, message, created_at)
                       VALUES (?, ?, 'flood', datetime('now', '-500 days'))""",
                    (f"Flood Lead {i}", f"flood-{i}@example.com"),
                )
            )

        filled = admin_client.get("/admin/home")
        filled_ctx = filled.context
        assert len(filled_ctx["on_deck"]) == 8
        assert [c for c in filled_ctx["on_deck"] if c["lane"] == "prospect"] == []
        assert filled_ctx["prospect_work"]["due_total"] == 10
        assert "10 due prospects" in filled.text
    finally:
        for inq_id in inquiry_ids:
            db.run("DELETE FROM inquiries WHERE id=?", (inq_id,))
        if client_id is not None:
            _drop_client(client_id)
        _drop_prospects(pids)


@pytest.mark.integration
def test_home_excludes_held_prospects_surfaces_partial_restrictions_and_leap_day(
    admin_client, monkeypatch
):
    """Held prospects (stopped, active pause, all channels blocked, linked-client
    hold) stay out of the due count and On deck with their own held link; expired
    pauses and partial channel restrictions appear with an honest note; leap day
    boundaries hold."""
    leap_day = dt.date(2028, 2, 29)
    monkeypatch.setattr(studio, "_today", lambda: leap_day)
    prev_day = "2028-02-28"
    day_iso = "2028-02-29"
    next_day = "2028-03-01"

    pids: list[int] = []
    client_id = None
    try:
        p_partial, _ = _insert_prospect(
            pids, "Partial Cafe", due_date=prev_day, task_title="Follow up menu"
        )
        p_expired, _ = _insert_prospect(
            pids, "Expired Pause Bistro", due_date=day_iso, task_title="Check back in"
        )
        p_stopped, _ = _insert_prospect(
            pids, "Stopped Diner", due_date=prev_day, task_title="Do not show"
        )
        p_paused, _ = _insert_prospect(
            pids, "Paused Bakery", due_date=prev_day, task_title="Still paused"
        )
        p_all_blocked, _ = _insert_prospect(
            pids, "All Blocked Bar", due_date=prev_day, task_title="Blocked"
        )
        p_linked_held, t_linked_held = _insert_prospect(
            pids, "Linked Kitchen A", due_date=prev_day, task_title="Linked"
        )
        p_linked_stop, _ = _insert_prospect(pids, "Linked Kitchen B")
        _insert_prospect(pids, "March Cafe", due_date=next_day, task_title="Future")

        # Partial exclusion: email blocked (eligible, must surface restriction).
        _insert_pref(p_partial, email_blocked=1, reason="No email")
        # Expired pause: snoozed_until < leap_day -> eligible again.
        _insert_pref(p_expired, mode="snoozed", snoozed_until=prev_day, reason="Short pause")
        # Stopped -> held.
        _insert_pref(p_stopped, mode="stopped", reason="Asked not to contact")
        # Active pause through today -> held.
        _insert_pref(p_paused, mode="snoozed", snoozed_until=day_iso, reason="Paused today")
        # All 3 channels blocked -> held.
        _insert_pref(
            p_all_blocked,
            email_blocked=1,
            sms_blocked=1,
            call_blocked=1,
            reason="All channels off",
        )
        # Linked-client hold: B is stopped and both A and B hand off to the same client.
        client_id = db.run("INSERT INTO clients (name) VALUES (?)", ("Shared Group",))
        project_id = db.run(
            "INSERT INTO projects (client_id, title) VALUES (?, 'Group Shoot')", (client_id,)
        )
        _insert_handoff(
            p_linked_held,
            client_id,
            project_id,
            operation_key="home-test-handoff-link-a",
            task_id=t_linked_held,
            task_disposition="keep",
        )
        _insert_handoff(
            p_linked_stop,
            client_id,
            project_id,
            operation_key="home-test-handoff-link-b",
        )
        _insert_pref(p_linked_stop, mode="stopped", reason="Group stop")

        resp = admin_client.get("/admin/home")
        ctx = resp.context
        html = resp.text

        assert ctx["prospect_work"]["due_total"] == 2
        assert ctx["prospect_work"]["overdue_total"] == 1
        assert ctx["prospect_work"]["held_total"] == 5

        cards = [c for c in ctx["on_deck"] if c["lane"] == "prospect"]
        assert [(c["title"], c["badge"]) for c in cards] == [
            ("Partial Cafe", "Overdue"),
            ("Expired Pause Bistro", "Due today"),
        ]
        assert "Excluded: email" in cards[0]["note"]
        assert "no consent implied" in cards[0]["note"]
        assert "Excluded: email" in html
        assert "On hold (5)" in html
        for hidden in (
            "Stopped Diner",
            "Paused Bakery",
            "All Blocked Bar",
            "Linked Kitchen A",
            "March Cafe",
        ):
            assert hidden not in html
    finally:
        _drop_prospects(pids)
        if client_id is not None:
            _drop_client(client_id)


@pytest.mark.integration
def test_home_reads_studio_today_once_including_prospect_queue(monkeypatch):
    """_home_context promises one studio clock per page; _queue_rows accepts the
    bound day so neither due nor held prospect reads call studio._today() again."""
    pids: list[int] = []
    calls = 0
    pinned = dt.date(2027, 4, 15)

    def one_shot_today() -> dt.date:
        nonlocal calls
        calls += 1
        assert calls == 1, "studio._today() was read more than once in _home_context()"
        return pinned

    try:
        p_due, _ = _insert_prospect(
            pids, "Clock Once Cafe", due_date="2027-04-15", task_title="Check in"
        )
        p_held, _ = _insert_prospect(
            pids, "Clock Once Held", due_date="2027-04-15", task_title="Paused"
        )
        _insert_pref(p_held, mode="stopped", reason="Hold")

        monkeypatch.setattr(studio, "_today", one_shot_today)
        ctx = home_context._home_context()

        assert calls == 1
        assert ctx["prospect_work"]["due_total"] == 1
        assert ctx["prospect_work"]["held_total"] == 1

        # Explicit today= overrides studio._today() directly on _queue_rows.
        monkeypatch.setattr(studio, "_today", lambda: dt.date(2027, 4, 14))
        assert [r["id"] for r in prospect_followups._queue_rows("due", "", today="2027-04-15")] == [
            p_due
        ]
        assert prospect_followups._queue_rows("due", "", today="2027-04-14") == []
    finally:
        _drop_prospects(pids)


@pytest.mark.integration
def test_home_hides_zero_due_link_when_only_held_prospects_exist(admin_client, pinned_clock):
    """With only held prospects, Home shows the On hold link and hides '0 due prospects'."""
    pids: list[int] = []
    try:
        p_held, _ = _insert_prospect(
            pids, "Held Only Bistro", due_date=pinned_clock.isoformat(), task_title="Paused task"
        )
        _insert_pref(p_held, mode="stopped", reason="Do not contact")

        resp = admin_client.get("/admin/home")
        assert resp.status_code == 200
        ctx = resp.context
        html = resp.text

        assert ctx["prospect_work"]["due_total"] == 0
        assert ctx["prospect_work"]["held_total"] == 1
        assert "On hold (1)" in html
        assert "/admin/studio/prospects/follow-ups?filter=held" in html
        assert "0 due prospect" not in html
        assert "Held Only Bistro" not in html
    finally:
        _drop_prospects(pids)


@pytest.mark.integration
def test_home_overlapping_replies_and_tasks_have_one_card_and_two_truthful_counts(
    admin_client, pinned_clock
):
    today = pinned_clock.isoformat()
    tomorrow = (pinned_clock + dt.timedelta(days=1)).isoformat()
    yesterday = (pinned_clock - dt.timedelta(days=1)).isoformat()
    pids = []

    def received(pid, day):
        db.run(
            """INSERT INTO prospect_contact_events
               (prospect_id,operation_key,request_digest,channel,direction,outcome,occurred_on,notes)
               VALUES (?,lower(hex(randomblob(16))),'fixture','email','in','reply_received',?,'Body stays private')""",
            (pid, day),
        )

    try:
        both, _ = _insert_prospect(pids, "Cedar Homes", due_date=today)
        upcoming, _ = _insert_prospect(pids, "Evening Studio", due_date=tomorrow)
        oldest, _ = _insert_prospect(pids, "Ridge Bistro")
        held, _ = _insert_prospect(pids, "Held Portraits")
        for pid in (both, upcoming, held):
            received(pid, today)
        received(oldest, yesterday)
        _insert_pref(held, mode="stopped")
        _insert_pref(upcoming, email_blocked=1)
        before = db.one("SELECT COUNT(*) FROM audit_log")[0]
        page = admin_client.get("/admin/home")
        work = page.context["prospect_work"]
        assert (work["due_total"], work["reply_total"], work["held_total"]) == (1, 3, 1)
        assert "3 prospect replies to review" in page.text
        assert "Body stays private" not in page.text
        rows = admin_client.get(work["reply_url"]).context["prospects"]
        assert [row["id"] for row in rows] == [oldest, both, upcoming]
        cards = [row for row in page.context["on_deck"] if row["lane"] == "prospect"]
        assert [r["title"] for r in cards] == ["Cedar Homes", "Ridge Bistro", "Evening Studio"]
        assert "Reply received" in cards[0]["meta"] and "due " + today in cards[0]["meta"]
        assert cards[0]["url"].endswith(f"?review=due&prospect_id={both}")
        assert cards[1]["url"].endswith(f"?review=replies&prospect_id={oldest}")
        assert "email" in cards[2]["note"] and tomorrow in cards[2]["meta"]
        assert all(not r["key"] and r["action"] == "Review" for r in cards)
        assert admin_client.get(cards[2]["url"]).context["prospect_id"] == upcoming
        assert not db.one("SELECT 1 FROM tasks WHERE prospect_id=? AND done=1", (both,))
        assert db.one("SELECT COUNT(*) FROM audit_log")[0] == before
    finally:
        for pid in pids:
            db.run("DELETE FROM prospect_contact_events WHERE prospect_id=?", (pid,))
        _drop_prospects(pids)


@pytest.mark.integration
def test_home_reply_without_a_due_task_prevents_a_false_clear_state(admin_client, pinned_clock):
    pids = []
    try:
        pid, _ = _insert_prospect(pids, "Cove Realty")
        for direction, outcome in (("in", "conversation"), ("out", "sent")):
            db.run(
                """INSERT INTO prospect_contact_events
                   (prospect_id,operation_key,request_digest,channel,direction,outcome,occurred_on,notes)
                   VALUES (?,lower(hex(randomblob(16))),'fixture','sms',?,?,?,'')""",
                (pid, direction, outcome, pinned_clock.isoformat()),
            )
            page = admin_client.get("/admin/home")
            assert page.context["prospect_work"]["due_total"] == 0
            if direction == "in":
                assert "1 prospect reply to review" in page.text
                assert "Inbox clear, nothing owed" not in page.text
                assert "Deck clear" not in page.text and "Cove Realty" in page.text
            else:
                assert page.context["prospect_work"]["reply_total"] == 0
                assert "Cove Realty" not in page.text
    finally:
        for pid in pids:
            db.run("DELETE FROM prospect_contact_events WHERE prospect_id=?", (pid,))
        _drop_prospects(pids)
