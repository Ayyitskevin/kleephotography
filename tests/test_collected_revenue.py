"""Collected cash is one number on every admin surface.

Invoice payments (`payments`) and pay-to-book reservations (`booking_payments`)
are both cash the studio collected. Home, Financials, Reports and both CSVs
read them through app/admin/common.py, bucketed on the operator's wall clock.
Each test seeds a payment at 02:30 UTC on 1 Aug 2026, which is 22:30 on
31 July in New York, and asserts that every surface books it in July.
"""

import csv
import datetime as dt
import io
import os
import re
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin import common, studio
from app.main import app

pytestmark = pytest.mark.integration

_LATE_UTC = "2026-08-01 02:30:00"
_JULY = ("2026-07-01", "2026-08-01")
_INVOICE_CENTS = 12_345_600
_BOOKING_CENTS = 6_543_200


@pytest.fixture
def new_york(monkeypatch):
    prev = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    assert dt.datetime(2026, 7, 31, 22, 30).astimezone(dt.UTC).strftime("%F %T") == _LATE_UTC
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2026, 7, 31))
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = prev
        time.tzset()


@pytest.fixture
def admin():
    with TestClient(app) as c:
        r = c.post("/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False)
        assert r.status_code == 303
        yield c


@contextmanager
def _invoice_payment(cents: int):
    cid = db.run("INSERT INTO clients (name) VALUES (?)", ("Evening Invoice Co",))
    pid = db.run("INSERT INTO projects (client_id, title) VALUES (?,?)", (cid, "Evening Job"))
    iid = db.run(
        """INSERT INTO invoices (project_id, slug, title, line_items, total_cents, status,
           created_at) VALUES (?,?,?,?,?,?,?)""",
        (pid, "evening-invoice", "Evening Job", "[]", cents, "paid", _LATE_UTC),
    )
    db.run(
        """INSERT INTO payments (invoice_id, stripe_event_id, amount_cents, kind, created_at)
           VALUES (?,?,?,?,?)""",
        (iid, "evt_evening_invoice", cents, "full", _LATE_UTC),
    )
    try:
        yield iid
    finally:
        db.run("DELETE FROM payments WHERE invoice_id=?", (iid,))
        db.run("DELETE FROM invoices WHERE id=?", (iid,))
        db.run("DELETE FROM projects WHERE id=?", (pid,))
        db.run("DELETE FROM clients WHERE id=?", (cid,))


@contextmanager
def _booking_payment(cents: int):
    eid = db.run(
        "INSERT INTO event_types (slug, name, duration_min) VALUES (?,?,?)",
        ("evening-tasting", "Evening Tasting", 60),
    )
    bid = db.run(
        """INSERT INTO bookings (token, event_type_id, name, email, start_utc, end_utc, status)
           VALUES (?,?,?,?,?,?,'confirmed')""",
        (
            "evening-booking",
            eid,
            "Evening Booker",
            "booker@example.com",
            "2026-08-10 15:00:00",
            "2026-08-10 16:00:00",
        ),
    )
    db.run(
        """INSERT INTO booking_payments (booking_id, stripe_event_id, amount_cents, created_at)
           VALUES (?,?,?,?)""",
        (bid, "evt_evening_booking", cents, _LATE_UTC),
    )
    try:
        yield bid
    finally:
        db.run("DELETE FROM booking_payments WHERE booking_id=?", (bid,))
        db.run("DELETE FROM bookings WHERE id=?", (bid,))
        db.run("DELETE FROM event_types WHERE id=?", (eid,))


def _cents(text: str) -> int:
    return round(float(text.replace("$", "").replace(",", "")) * 100)


def _collected_card(page: str) -> int:
    m = re.search(r'fin-card-label">Collected</span>\s*<div class="fin-card-val">([^<]+)<', page)
    assert m, "Collected card missing from /admin/financials"
    return _cents(m.group(1))


def _kpi(page: str, label: str) -> str:
    m = re.search(rf'kpi-label">{label}</span>\s*<div class="kpi-val">([^<]+)<', page)
    assert m, f"{label} KPI missing from /admin/reports"
    return m.group(1)


def _chart_bar(page: str, label: str) -> int:
    m = re.search(rf'title="{label}: \$([0-9.]+)"', page)
    assert m, f"no {label} bar on the Reports chart"
    return _cents(m.group(1))


def _ledger_rows(page: str) -> list[list[str]]:
    body = page.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return [
        [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", tr)]
        for tr in re.findall(r"<tr>(.*?)</tr>", body, re.S)
    ]


def _income_rows(body: str) -> list[list[str]]:
    rows = list(csv.reader(io.StringIO(body)))
    assert rows[0] == [
        "date",
        "client",
        "invoice",
        "service",
        "amount_usd",
        "sales_tax_usd",
        "status",
    ]
    return rows[1:]


def _revenue_months(body: str) -> dict[str, int]:
    rows = list(csv.reader(io.StringIO(body)))
    assert rows[0] == ["month", "collected_usd"]
    return {r[0]: _cents(r[1]) for r in rows[1:]}


def _surfaces(admin) -> dict:
    fin = admin.get("/admin/financials?range=month").text
    rep = admin.get("/admin/reports?range=month").text
    return {
        "card": _collected_card(fin),
        "ledger": _ledger_rows(fin),
        "income": _income_rows(admin.get("/admin/financials/income.csv?range=month").text),
        "kpi": _cents(_kpi(rep, "Revenue")),
        "bookings": int(_kpi(rep, "Bookings")),
        "leads": int(_kpi(rep, "New leads")),
        "bar": _chart_bar(rep, "Jul 26"),
        "months": _revenue_months(admin.get("/admin/reports/revenue.csv").text),
        "by_month": common.collected_by_month(),
        "in_range": common.collected_in_range(*_JULY),
    }


def _assert_booked_in_july(before: dict, after: dict, cents: int) -> None:
    assert after["card"] - before["card"] == cents
    assert after["kpi"] - before["kpi"] == cents
    assert after["bar"] - before["bar"] == cents
    assert after["months"]["2026-07"] - before["months"].get("2026-07", 0) == cents
    assert after["months"].get("2026-08", 0) == before["months"].get("2026-08", 0)
    july_before = before["by_month"].get("2026-07", common.NO_CASH)
    assert after["by_month"]["2026-07"] == {
        "cents": july_before["cents"] + cents,
        "n": july_before["n"] + 1,
    }
    assert after["in_range"] == {
        "cents": before["in_range"]["cents"] + cents,
        "n": before["in_range"]["n"] + 1,
    }


def _paid_csv_cents(rows: list[list[str]]) -> int:
    return sum(_cents(r[4]) for r in rows if r[6] == "Paid")


def test_a_late_evening_invoice_payment_lands_in_july_everywhere(admin, new_york):
    before = _surfaces(admin)
    with _invoice_payment(_INVOICE_CENTS) as iid:
        after = _surfaces(admin)
        page = admin.get("/admin/financials?range=month").text
    _assert_booked_in_july(before, after, _INVOICE_CENTS)
    inv = f"#{iid:04d}"
    assert ["07-31", "Evening Invoice Co", inv, "Evening Job"] in [r[:4] for r in after["ledger"]]
    assert f'href="/admin/studio/invoices/{iid}">Receipt</a>' in page
    assert [
        "2026-07-31",
        "Evening Invoice Co",
        inv,
        "Evening Job",
        f"{_INVOICE_CENTS / 100:.2f}",
        "0.00",
        "Paid",
    ] in after["income"]


def test_a_booking_payment_is_collected_cash_on_every_surface(admin, new_york):
    before = _surfaces(admin)
    with _booking_payment(_BOOKING_CENTS) as bid:
        after = _surfaces(admin)
    _assert_booked_in_july(before, after, _BOOKING_CENTS)
    ref = f"BK-{bid:04d}"
    row = next(r for r in after["ledger"] if r[2] == ref)
    assert row[:4] == ["07-31", "Evening Booker", ref, "Evening Tasting"]
    assert row[8] == "Paid" and row[9] == "", "a booking has no invoice page to link to"
    assert [
        "2026-07-31",
        "Evening Booker",
        ref,
        "Evening Tasting",
        f"{_BOOKING_CENTS / 100:.2f}",
        "0.00",
        "Paid",
    ] in after["income"]


def test_reports_counts_late_evening_bookings_and_leads_in_july(admin, new_york):
    """Booked value and new leads compare against the same studio-clock bounds
    as revenue, so a 22:30 invoice or inquiry counts in the month it happened."""
    before = _surfaces(admin)
    iid = db.run(
        "INSERT INTO inquiries (name, email, message, created_at) VALUES (?,?,?,?)",
        ("Evening Lead", "lead@example.com", "late ask", _LATE_UTC),
    )
    try:
        with _invoice_payment(_INVOICE_CENTS):
            after = _surfaces(admin)
    finally:
        db.run("DELETE FROM inquiries WHERE id=?", (iid,))
    assert after["bookings"] - before["bookings"] == 1
    assert after["leads"] - before["leads"] == 1


def test_the_income_export_reconciles_with_the_collected_card(admin, new_york):
    """The accountant totals the Paid rows. That total must be the card's figure."""
    with _invoice_payment(_INVOICE_CENTS), _booking_payment(_BOOKING_CENTS):
        now = _surfaces(admin)
    assert _paid_csv_cents(now["income"]) == now["card"] == now["in_range"]["cents"]
    assert now["kpi"] == round(now["card"] / 100) * 100
