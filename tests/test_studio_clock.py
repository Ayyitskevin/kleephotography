"""Every studio date judgement reads studio._today(), the one monkeypatchable clock.

Each test pins the clock to early 2020, years behind the real one, and seeds a
row whose outcome flips between the two: what the pinned clock calls live, the
real clock calls long expired. A module still reading the host clock (or
SQLite's own 'now') fails here instead of drifting from the dashboard.
"""

import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from app import config, db, gallery_reminders, mailer, review_requests
from app.admin import studio
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def pin(monkeypatch):
    def _pin(day: dt.date) -> None:
        monkeypatch.setattr(studio, "_today", lambda: day)

    return _pin


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, **kw: sent.append((to, subject)))
    return sent


@pytest.fixture
def admin():
    with TestClient(app) as c:
        r = c.post("/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False)
        assert r.status_code == 303
        yield c


@pytest.fixture(autouse=True)
def _clean():
    yield
    db.run("DELETE FROM galleries WHERE slug LIKE 'clock-%' OR title LIKE 'Clock %'")
    db.run("DELETE FROM clients WHERE name LIKE 'Clock %'")
    db.run("DELETE FROM press WHERE outlet LIKE 'Clock %'")


def _client(name: str, email: str) -> int:
    return db.run("INSERT INTO clients (name, email) VALUES (?,?)", (name, email))


def test_public_gallery_expiry_follows_the_studio_clock(pin):
    db.run(
        "INSERT INTO galleries (slug, title, pin, published, expires_at) VALUES (?,?,?,1,?)",
        ("clock-exp", "Clock Expiry", "1234", "2020-01-02"),
    )
    client = TestClient(app)
    pin(dt.date(2020, 1, 1))
    assert client.get("/g/clock-exp").status_code == 200
    pin(dt.date(2020, 1, 3))
    assert client.get("/g/clock-exp").status_code == 410


def test_expiry_reminder_follows_the_studio_clock(pin, outbox):
    cid = _client("Clock Remind", "clock-remind@example.com")
    gid = db.run(
        """INSERT INTO galleries (slug, title, pin, published, client_id, expires_at)
           VALUES (?,?,?,1,?,?)""",
        ("clock-remind", "Clock Remind", "1234", cid, "2020-01-03"),
    )
    pin(dt.date(2020, 1, 1))
    gallery_reminders.sweep()
    mine = [s for s in outbox if s[0] == "clock-remind@example.com"]
    assert mine == [("clock-remind@example.com", 'Your gallery "Clock Remind" expires in 2 days')]
    assert db.one("SELECT reminded_expiry FROM galleries WHERE id=?", (gid,))["reminded_expiry"]


def test_review_ask_follows_the_studio_clock(pin, outbox, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_REVIEW_URL", "https://g.page/r/clock/review")
    cid = _client("Clock Review", "clock-review@example.com")
    db.run(
        """INSERT INTO galleries (slug, title, pin, published, client_id, expires_at, created_at)
           VALUES (?,?,?,1,?,?,?)""",
        ("clock-review", "Clock Review", "1234", cid, "2020-02-01", "2020-01-01 12:00:00"),
    )
    pin(dt.date(2020, 1, 10))
    review_requests.sweep()
    assert [s[0] for s in outbox if s[0] == "clock-review@example.com"] == [
        "clock-review@example.com"
    ]


def test_transfers_page_counts_days_on_the_studio_clock(admin, pin):
    gid = db.run(
        """INSERT INTO galleries (slug, title, pin, type, published, expires_at)
           VALUES (?,?,?,'drop',1,?)""",
        ("clock-drop", "Clock Drop", "1234", "2020-01-05"),
    )
    pin(dt.date(2020, 1, 1))
    page = admin.get("/admin/transfers").text
    meta = re.search(
        rf'/admin/galleries/{gid}">Clock Drop</a>.*?tr-card-meta muted">([^<]+)<', page, re.S
    )
    assert meta and meta.group(1).endswith("expires in 4 days")


def test_new_transfer_expiry_counts_from_the_studio_clock(admin, pin):
    pin(dt.date(2020, 1, 1))
    r = admin.post(
        "/admin/transfers",
        data={"title": "Clock Made", "expires_days": "7"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    row = db.one("SELECT expires_at FROM galleries WHERE title='Clock Made'")
    assert row["expires_at"] == "2020-01-08"


def test_expiring_galleries_api_reads_the_studio_clock(pin, monkeypatch):
    monkeypatch.setattr(config, "SHOTS_TOKEN", "clock-token")
    db.run(
        "INSERT INTO galleries (slug, title, pin, published, expires_at) VALUES (?,?,?,1,?)",
        ("clock-api", "Clock Api", "1234", "2020-01-05"),
    )
    pin(dt.date(2020, 1, 1))
    body = (
        TestClient(app)
        .get("/api/galleries/expiring?days=7", headers={"Authorization": "Bearer clock-token"})
        .json()
    )
    assert body["today"] == "2020-01-01"
    assert "clock-api" in [g["slug"] for g in body["galleries"]]


def test_recent_press_api_reads_the_studio_clock_on_both_ends(pin, monkeypatch):
    """The window's far end was SQLite's own 'now', so a hit dated after the
    pinned day still counted as already published."""
    monkeypatch.setattr(config, "SHOTS_TOKEN", "clock-token")
    for outlet, published in (("Clock Past", "2020-01-05"), ("Clock Future", "2020-01-12")):
        db.run(
            "INSERT INTO press (outlet, title, publish_date, channel) VALUES (?,?,?,'web')",
            (outlet, outlet, published),
        )
    pin(dt.date(2020, 1, 10))
    body = (
        TestClient(app)
        .get("/api/press/recent?days=30", headers={"Authorization": "Bearer clock-token"})
        .json()
    )
    assert body["since"] == "2019-12-11"
    outlets = {h["outlet"] for h in body["hits"]}
    assert "Clock Past" in outlets and "Clock Future" not in outlets
