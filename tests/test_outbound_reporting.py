"""Reconcile the admin report against isolated SQLite ledgers with no workers."""

import datetime as dt
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app import config, db, ratelimit
from app.admin import studio
from app.main import app

pytestmark = pytest.mark.integration
URL = "/admin/reports?range=month"


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "outbound.db")
    monkeypatch.setattr(config, "TIMEZONE", "America/New_York")
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2037, 3, 20))
    db.migrate()
    ratelimit._hits.clear()
    client = TestClient(app)
    assert client.post("/admin/login", data={"password": config.ADMIN_PASSWORD}).status_code == 200
    yield client
    client.close()


def prospect(name):
    return db.run(
        """INSERT INTO prospects (business,source,business_key,contact_key)
           VALUES (?, 'Later edit', ?, '')""",
        (name, name.casefold()),
    )


def contact(pid, direction, outcome, channel="call", day="2037-03-01"):
    return db.run(
        """INSERT INTO prospect_contact_events
           (prospect_id,operation_key,request_digest,channel,direction,outcome,occurred_on,notes)
           VALUES (?,?,'fixture',?,?,?,?,'Private note')""",
        (pid, uuid.uuid4().hex, channel, direction, outcome, day),
    )


def test_empty_and_invalid_filters_do_not_expose_details(admin):
    assert TestClient(app).get(URL, follow_redirects=False).status_code != 200
    response = admin.get(URL + "&outbound=other&channel=call")
    report = response.context["outbound"]
    assert report["metric"] == report["channel"] == ""
    assert report["outgoing"] == report["replies"] == report["handoffs"] == 0
    assert "No outbound activity" in response.text
    assert 'id="outbound-detail"' not in response.text
    assert "No matching records" in admin.get(URL + "&outbound=replies&channel=email").text


def test_contact_dates_channels_distinct_reach_and_direction(admin):
    a, b = prospect("Agents <West>"), prospect("Broker")
    contact(a, "out", "sent", "email", "2037-02-28")
    first = contact(a, "out", "sent", "email")
    second = contact(a, "out", "conversation")
    last = contact(b, "out", "voicemail", day="2037-03-31")
    contact(b, "out", "no_answer", day="2037-04-01")
    contact(a, "in", "other")
    contact(a, "in", "conversation")
    decline = contact(a, "in", "not_interested", "email")
    answer = contact(b, "in", "reply_received", "email")
    contact(b, "in", "reply_received", "email", "2037-04-01")

    response = admin.get(URL + "&outbound=outgoing")
    o = response.context["outbound"]
    assert (o["outgoing"], o["prospects"], o["replies"], o["declined"]) == (3, 2, 3, 1)
    assert [r["id"] for r in o["rows"]] == [last, second, first]
    assert "Agents &lt;West&gt;" in response.text and "Private note" not in response.text
    assert response.context["leads_total"] == 0
    assert o["by_channel"]["email"]["replies"] == 2
    assert o["by_channel"]["call"]["outgoing"] == 2
    response = admin.get(URL + "&outbound=replies&channel=email")
    o = response.context["outbound"]
    assert o["count"] == 2
    assert [r["id"] for r in o["rows"]] == [answer, decline]
    assert (
        f"/prospects/{a}?history=contact&amp;history_channel=email#prospect-history"
        in response.text
    )
    assert "Includes 1 “Not interested”" in response.text
    assert admin.get("/admin/reports?range=quarter").context["outbound"]["outgoing"] == 4


def test_handoffs_count_links_and_distinct_projects_on_local_days(admin):
    cid = db.run("INSERT INTO clients (name) VALUES ('Seller')")
    job = db.run("INSERT INTO projects (client_id,title) VALUES (?, 'Listing photos')", (cid,))
    # March starts in EST and ends in EDT.
    for n, instant in enumerate(
        ("2037-03-01 04:59:59", "2037-03-01 05:00:00", "2037-04-01 03:59:59", "2037-04-01 04:00:00")
    ):
        pid = prospect(f"Agent {n}")
        db.run(
            """INSERT INTO prospect_handoffs
               (prospect_id,client_id,project_id,operation_key,request_digest,prospect_snapshot,
                photography_need,task_disposition,created_at)
               VALUES (?,?,?,?,'fixture',?,'Photos','none',?)""",
            (
                pid,
                cid,
                job,
                uuid.uuid4().hex,
                json.dumps({"source": "Open <house>", "notes": "Private info"} if n == 1 else {}),
                instant,
            ),
        )
        for _ in range(3):
            contact(pid, "out", "attempted")
    response = admin.get(URL + "&outbound=handoffs&channel=sms")
    o = response.context["outbound"]
    assert (o["handoffs"], o["projects"], o["outgoing"]) == (2, 1, 12)
    assert [r["business"] for r in o["rows"]] == ["Agent 2", "Agent 1"]
    assert o["channel"] == ""
    assert "Mar 31, 2037" in response.text
    assert "Source at handoff · Open &lt;house&gt;" in response.text
    assert "Source at handoff · Unknown" in response.text
    assert "Later edit" not in response.text and "Private info" not in response.text
    assert f"/admin/studio/projects/{job}" in response.text
    assert "?history=handoff#prospect-history" in response.text


def test_paging_preserves_scope_and_breaks_date_ties_by_id(admin):
    pid = prospect("Agency")
    ids = [contact(pid, "out", "attempted") for _ in range(27)]
    contact(pid, "out", "sent", "sms")
    url = URL + "&outbound=outgoing&channel=call"
    first = admin.get(url + "&offset=-25")
    assert "range=month&amp;outbound=outgoing&amp;channel=call&amp;offset=25" in first.text
    second = admin.get(url + "&offset=25")
    rows = first.context["outbound"]["rows"] + second.context["outbound"]["rows"]
    assert [r["id"] for r in rows] == ids[::-1]
    assert admin.get(url + "&offset=999999").context["outbound"]["offset"] == 25


def test_today_is_independent_of_range_and_does_not_complete_tasks(admin):
    active, held = prospect("Available"), prospect("Paused")
    for pid in (active, held):
        db.run(
            "INSERT INTO tasks(prospect_id,title,due_date) VALUES (?, 'Review','2037-03-20')",
            (pid,),
        )
    db.run(
        """INSERT INTO prospect_outreach_preferences
              (prospect_id,mode,reason,version,last_command_digest)
              VALUES (?, 'stopped', 'Fixture', 1, 'fixture')""",
        (held,),
    )
    response = admin.get("/admin/reports?range=lastyear")
    work = response.context["prospect_work"]
    assert work["due_total"] == work["held_total"] == 1
    assert work["due_url"] in response.text and work["held_url"] in response.text
    assert (
        db.one("SELECT COUNT(*) AS n FROM tasks WHERE done=0 AND prospect_id IS NOT NULL")["n"] == 2
    )
    assert db.one("SELECT COUNT(*) AS n FROM prospect_contact_events")["n"] == 0
