"""The admin workspace uses explicit project relationships and confirmed bookings."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin import studio
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "workspace.db")
    monkeypatch.setattr(config, "TIMEZONE", "America/New_York")
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2026, 12, 30))
    db.migrate()
    cid = db.run("INSERT INTO clients(name,email) VALUES ('Agent','agent@example.test')")
    pid = db.run(
        "INSERT INTO projects(client_id,title,shoot_date) VALUES (?,'Oak Street','2031-07-01')",
        (cid,),
    )
    et = db.run("INSERT INTO event_types(slug,name) VALUES ('re-workspace','Listing stills')")
    client = TestClient(app, client=("192.0.2.54", 50000))
    url = f"/admin/studio/projects/{pid}"
    assert client.get(url, follow_redirects=False).status_code in (302, 303, 401, 403)
    assert (
        client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        ).status_code
        == 303
    )
    yield client, url, cid, pid, et
    client.close()


def _booking(cid, pid, et, address, day, status="confirmed"):
    return db.run(
        """INSERT INTO bookings
         (client_id,project_id,event_type_id,venue_address,status,start_utc,end_utc,token,name,email,
          dish_count,parking_notes,onsite_contact,style_refs,notes)
         VALUES (?,?,?,?,?,?,?,lower(hex(randomblob(16))),'Agent','agent@example.test',
         '3 bedrooms','Side gate','Ask Sam','<b>Reference</b>','Exterior first')""",
        (cid, pid, et, address, status, day + " 13:00:00", day + " 15:00:00"),
    )


def test_workspace_separates_project_date_from_confirmed_booking(job):
    client, url, cid, pid, et = job
    other = db.run("INSERT INTO clients(name) VALUES ('Other agent')")
    _booking(cid, pid, et, "Cancelled house", "2099-06-01", "cancelled")
    _booking(cid, pid, et, "Pending house", "2099-06-02", "pending_payment")
    _booking(other, pid, et, "Other client house", "2099-06-03")
    _booking(cid, None, et, "Unlinked house", "2099-06-04")
    page = client.get(url)
    assert page.status_code == 200
    assert "Project date" in page.text and "2031-07-01" in page.text
    assert "No upcoming confirmed booking" in page.text
    assert not page.context["workspace"]["visits"]
    assert all(
        a not in page.text
        for a in ("Cancelled house", "Pending house", "Other client house", "Unlinked house")
    )


def test_visit_order_local_display_and_intake(job):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "Later house", "2099-09-03")
    first = _booking(cid, pid, et, "First house", "2099-07-01")
    _booking(None, pid, et, "Previous house", "2020-01-01")
    page = client.get(url)
    assert [v["venue_address"] for v in page.context["workspace"]["visits"]] == [
        "First house",
        "Later house",
    ]
    assert "Previous house" in page.text and "Last booking" in page.text
    assert "9:00 AM EDT" in page.text
    assert "Size &amp; rooms" in page.text and "3 bedrooms" in page.text
    assert "Side gate" in page.text and "Ask Sam" in page.text and "Exterior first" in page.text
    assert "&lt;b&gt;Reference&lt;/b&gt;" in page.text and "<b>Reference</b>" not in page.text
    assert db.one("SELECT token FROM bookings WHERE id=?", (first,))["token"] not in page.text
    assert page.context["workspace"]["action"]["url"] == "#project-shots"


def test_exact_conversation_and_task_links_without_side_effects(job):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "The house", "2099-07-01")
    iid = db.run(
        """INSERT INTO inquiries(name,email,message,converted_at,converted_client_id,converted_project_id)
        VALUES ('Agent','agent@example.test','Listing brief',datetime('now'),?,?)""",
        (cid, pid),
    )
    db.run("""INSERT INTO inquiries(name,email,message)
            VALUES ('Agent','agent@example.test','Private other job')""")
    db.run(
        """INSERT INTO messages(inquiry_id,direction,channel,body) VALUES (?,'in','sms','New access window')""",
        (iid,),
    )
    for title, due, done in [
        ("Later", None, 0),
        ("Done", "2026-01-01", 1),
        ("Check access", "2026-12-29", 0),
    ]:
        tid = db.run(
            "INSERT INTO tasks(project_id,title,due_date,done) VALUES (?,?,?,?)",
            (pid, title, due, done),
        )
    before = db.one("SELECT COUNT(*) FROM audit_log")[0]
    for _ in range(2):
        page = client.get(url)
        ws = page.context["workspace"]
        assert ws["task"]["total"] == 2 and ws["task"]["id"] == tid
        assert ws["action"]["url"] == f"/admin/tasks?project_id={pid}#task-{tid}"
        assert "Overdue" in page.text and "Check access" in page.text
        assert "Listing brief" in page.text and "New access window" in page.text
        assert "Private other job" not in page.text
        assert f"/admin/inbox?tab=archived&amp;sel={iid}" in page.text
    assert f'id="task-{tid}"' in client.get("/admin/tasks").text
    assert client.get(f"/admin/inbox?tab=archived&sel={iid}").context["active"]["id"] == iid
    assert db.one("SELECT COUNT(*) FROM audit_log")[0] == before
    assert db.one("SELECT COUNT(*) FROM messages")[0] == 1
    assert db.one("SELECT done FROM tasks WHERE id=?", (tid,))[0] == 0
    db.run("UPDATE inquiries SET converted_project_id=NULL WHERE id=?", (iid,))
    assert "Listing brief" not in client.get(url).text


def test_gallery_failures_take_priority_and_read_only_links_work_in_both_themes(job, monkeypatch):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "Listing", "2099-09-01")
    gallery = db.run(
        """INSERT INTO galleries(slug,title,pin,client_id)
        VALUES ('workspace-example','Review gallery','',?)""",
        (cid,),
    )
    db.run("UPDATE projects SET gallery_id=? WHERE id=?", (gallery, pid))
    db.run(
        """INSERT INTO assets(gallery_id,kind,filename,stored,status)
           VALUES (?,'photo','kitchen.jpg','kitchen.jpg','failed')""",
        (gallery,),
    )
    for enabled in (True, False):
        monkeypatch.setattr(config, "SCREENING_ROOM", enabled)
        page = client.get(url)
        assert page.context["workspace"]["action"] == {
            "label": "Review failed files",
            "url": f"/admin/galleries/{gallery}",
        }
        assert "Review failed files" in page.text
    assert db.one("SELECT status FROM assets WHERE gallery_id=?", (gallery,))[0] == "failed"


def test_home_keeps_two_confirmed_visits_and_deduplicates_the_project_date(job, monkeypatch):
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2099, 12, 30))
    client, url, cid, pid, et = job
    db.run("UPDATE projects SET shoot_date='2099-12-31' WHERE id=?", (pid,))
    daytime = _booking(cid, pid, et, "Daytime visit", "2099-12-31")
    twilight = _booking(None, pid, et, "", "2100-01-01")
    db.run(
        """UPDATE bookings SET start_utc='2100-01-01 00:00:00', end_utc='2100-01-01 01:00:00',
              notes='AERIAL PASS' WHERE id=?""",
        (twilight,),
    )
    page = client.get("/admin/home")
    assert page.context["confirmed_n"] == 2 and page.context["upcoming_n"] == 0
    cards = page.context["horizon_shoots"]
    assert [(c["day"], c["days_out"], c["aerial"]) for c in cards] == [
        (31, 1, False),
        (31, 1, True),
    ]
    assert [c["url"] for c in cards] == [f"{url}#visit-{daytime}", f"{url}#visit-{twilight}"]
    assert page.context["mini_cal"]["shoot_days"] == {31}
    assert "2 confirmed visits" in page.text and "7:00 PM EST" in page.text
    assert "Property address missing" in page.text
    assert "Side gate" not in page.text and "Ask Sam" not in page.text
    assert not db.one("SELECT 1 FROM jobs")


def test_home_does_not_infer_booking_or_aerial_from_other_rows(job):
    client, _, cid, pid, et = job
    db.run("UPDATE projects SET shoot_date='2026-12-31' WHERE id=?", (pid,))
    cancelled = _booking(cid, pid, et, "", "2026-12-31", "cancelled")
    db.run("UPDATE bookings SET notes='AERIAL PASS' WHERE id=?", (cancelled,))
    _booking(cid, pid, et, "", "2026-12-31", "pending_payment")
    _booking(cid, pid, et, "", "2027-01-06")
    _booking(cid, pid, et, "", "2027-01-13")
    _booking(cid, pid, et, "", "2027-01-14")
    page = client.get("/admin/home")
    assert page.context["confirmed_n"] == 2 and page.context["upcoming_n"] == 1
    cards = page.context["horizon_shoots"]
    assert [row["days_out"] for row in cards] == [1, 7]
    assert cards[0]["start_utc"] is None and not any(row["aerial"] for row in cards)
    assert "1 project date without a matching visit" in page.text
    assert "Aerial Pass" not in page.text


def test_home_unlinked_and_conflicting_bookings_have_distinct_review_destinations(job):
    client, url, cid, pid, et = job
    other = db.run("INSERT INTO clients(name) VALUES ('Other agent')")
    _booking(other, pid, et, "", "2026-12-30")
    unlinked = _booking(None, None, et, "", "2026-12-31")
    _booking(cid, None, et, "", "2027-01-01")
    page = client.get("/admin/home")
    rows = page.context["horizon_shoots"]
    assert page.context["confirmed_n"] == 3
    assert all(r["id"] is None and r["title"] == "Listing stills" for r in rows)
    assert [r["url"] for r in rows] == [
        "/admin/scheduling/bookings",
        f"/admin/scheduling/booking/{unlinked}/link",
        "/admin/scheduling/bookings",
    ]
    assert url not in [r["url"] for r in rows]
    assert page.context["mini_cal"]["shoot_days"] == {30, 31}


def test_home_boundaries_follow_studio_midnights_across_dst(job, monkeypatch):
    client, _, cid, pid, et = job
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2027, 3, 13))
    for start in (
        "2027-03-13 04:59:59",
        "2027-03-13 05:00:00",
        "2027-03-21 03:59:59",
        "2027-03-21 04:00:00",
        "2027-03-28 03:59:59",
        "2027-03-28 04:00:00",
    ):
        bid = _booking(cid, pid, et, "", start[:10])
        db.run(
            "UPDATE bookings SET start_utc=?,end_utc=datetime(?, '+1 hour') WHERE id=?",
            (start, start, bid),
        )
    page = client.get("/admin/home")
    assert page.context["confirmed_n"] == 4
    assert [r["days_out"] for r in page.context["horizon_shoots"]] == [0, 7]
    assert page.context["mini_cal"]["shoot_days"] == {12, 13, 20, 21, 27, 28}


def test_listing_intake_hints_are_per_visit_and_never_imply_clearance(job):
    client, url, cid, pid, et = job
    _booking(cid, pid, et, "Daytime listing", "2099-06-01")
    evening = _booking(None, pid, et, "  ", "2099-06-02")
    db.run(
        """UPDATE bookings SET onsite_contact='  ', parking_notes='', notes='Check the gate'
           WHERE id=?""",
        (evening,),
    )
    _booking(cid, pid, et, "", "2020-06-07")
    page = client.get(url)
    daytime, twilight = page.context["workspace"]["visits"]
    assert not daytime["missing_intake"]
    assert twilight["missing_intake"] == [
        "property address",
        "access or parking notes",
        "on-site contact",
    ]
    assert page.text.count("Not recorded for this visit") == 1
    assert "Check the gate" in page.text
    assert "Access confirmed" not in page.text
    assert not db.one("SELECT 1 FROM tasks")
    assert not db.one("SELECT 1 FROM jobs")
    db.run("UPDATE event_types SET slug='pl-portrait' WHERE id=?", (et,))
    portrait = client.get(url)
    assert "Not recorded for this visit" not in portrait.text
    assert "Property address" not in portrait.text


def test_calendar_shares_home_visits_without_double_counting_a_listing(job, monkeypatch):
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2099, 12, 30))
    client, url, cid, pid, et = job
    db.run("UPDATE projects SET shoot_date='2099-12-31' WHERE id=?", (pid,))
    daytime = _booking(cid, pid, et, "Daylight", "2099-12-31")
    late = _booking(None, pid, et, "Twilight", "2100-01-01")
    db.run(
        """UPDATE bookings SET start_utc='2100-01-01 00:00:00', end_utc='2100-01-01 01:00:00'
           WHERE id=?""",
        (late,),
    )
    _booking(cid, pid, et, "Cancelled", "2099-12-31", "cancelled")
    other = db.run(
        "INSERT INTO projects(client_id,title,shoot_date) VALUES (?,'Other property','2099-12-31')",
        (cid,),
    )
    grid = client.get("/admin/calendar?year=2099&month=12")
    events = next(c["events"] for c in grid.context["cells"] if c["day"] == 31)
    assert [r["url"] for r in events] == [
        f"{url}#visit-{daytime}",
        f"{url}#visit-{late}",
        f"/admin/studio/projects/{other}#job-heading",
    ]
    assert [r["label"][:5] for r in events[:2]] == ["08:00", "19:00"]
    assert "Project date · Other property" in events[2]["label"]
    assert "Side gate" not in grid.text and "Ask Sam" not in grid.text
    assert not client.get("/admin/calendar?year=2100&month=1").context["has_events"]
    assert len(client.get("/admin/home").context["horizon_shoots"]) == 3


def test_calendar_links_unassigned_visits_and_escapes_booking_names(job):
    client, _, cid, pid, et = job
    bid = _booking(None, None, et, "", "2026-12-30")
    db.run("UPDATE bookings SET name='Agent <example>' WHERE id=?", (bid,))
    grid = client.get("/admin/calendar")
    rows = next(c["events"] for c in grid.context["cells"] if c["day"] == 30)
    assert len(rows) == 1
    assert rows[0]["url"] == f"/admin/scheduling/booking/{bid}/link"
    assert "Agent &lt;example&gt;" in grid.text
    assert client.get(rows[0]["url"]).status_code == 200


def test_calendar_past_bookings_open_the_job_even_when_history_is_collapsed(job):
    client, url, cid, pid, et = job
    old = _booking(cid, pid, et, "Past", "2000-01-01")
    db.run("UPDATE bookings SET start_utc='2000-01-01T01:30:00Z' WHERE id=?", (old,))
    _booking(cid, pid, et, "More recent", "2001-01-01")
    grid = client.get("/admin/calendar?year=1999&month=12")
    entries = next(c["events"] for c in grid.context["cells"] if c["day"] == 31)
    assert [e["url"] for e in entries] == [url + "#job-heading"]
    assert entries[0]["label"].startswith("20:30 ")
    assert not client.get("/admin/calendar?year=2000&month=1").context["has_events"]


def test_activity_shows_recorded_stage_moves_with_id_ties_and_no_claim_of_delivery(job):
    client, url, _, pid, _ = job
    assert (
        client.post(
            url + "/status", data={"status": "consultation_call"}, follow_redirects=False
        ).status_code
        == 303
    )
    for _ in range(2):
        assert (
            client.post(
                url, data={"title": "Oak Street", "status": "proposal_sent"}, follow_redirects=False
            ).status_code
            == 303
        )
    db.run("UPDATE projects SET created_at='2034-01-01 01:00:00' WHERE id=?", (pid,))
    db.run("UPDATE audit_log SET created_at='2034-01-01 02:00:00' WHERE entity_id=?", (pid,))
    before = db.one("SELECT COUNT(*) n FROM audit_log")["n"]
    page = client.get(url)
    assert [event["text"] for event in page.context["timeline"]] == [
        "Stage changed from Intro call to Proposal",
        "Stage changed from Inquiry to Intro call",
    ]
    assert "Dec 31, 2033 · 9:00 PM EST" in page.text
    assert 'href="#project-activity"' in page.text
    assert 'id="project-activity"' in page.text
    assert db.one("SELECT COUNT(*) n FROM audit_log")["n"] == before
    assert not db.one("SELECT 1 FROM emails_log")


def test_activity_is_scoped_and_ignores_unknown_or_malformed_changes(job):
    client, url, cid, pid, _ = job
    db.run("UPDATE projects SET created_at='2031-02-04 00:00:00' WHERE id=?", (pid,))
    sibling = db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Other job')", (cid,))
    valid = '{"status":["session_planning","project_closed"]}'
    for kind, key, action, diff, day in (
        ("project", sibling, "stage_move", valid, "2031-02-05"),
        ("client", pid, "stage_move", valid, "2031-02-05"),
        ("project", pid, "update", valid, "2031-02-05"),
        ("project", pid, "stage_move", valid, "2031-02-03"),
        ("project", pid, "stage_move", None, "2031-02-05"),
        ("project", pid, "stage_move", "not-json", "2031-02-05"),
        ("project", pid, "stage_move", '["private"]', "2031-02-05"),
        ("project", pid, "stage_move", '{"status":[{},[]]}', "2031-02-05"),
        ("project", pid, "stage_move", '{"status":["archived","<private>"]}', "2031-02-05"),
        ("project", pid, "stage_move", '{"status":["archived","archived"]}', "2031-02-05"),
    ):
        db.run(
            """INSERT INTO audit_log(entity_type,entity_id,action,diff_json,created_at)
                  VALUES (?,?,?,?,?)""",
            (kind, key, action, diff, day + " 12:00:00"),
        )
    page = client.get(url)
    assert page.context["timeline"] == []
    assert "No activity recorded" in page.text and "&lt;private&gt;" not in page.text


def test_handoff_and_document_history_interleave_without_copying_prospect_notes(job):
    client, url, cid, pid, _ = job
    prospect = db.run("""INSERT INTO prospects(business,source,qualification,business_key,contact_key,notes)
                         VALUES ('Ridge <Agency>', 'Test', 'potential_fit', 'ridge', '', 'Private research')""")
    db.run(
        """INSERT INTO prospect_handoffs
       (prospect_id,client_id,project_id,operation_key,request_digest,prospect_snapshot,
        photography_need,task_disposition,created_at)
       VALUES (?,?,?,lower(hex(randomblob(16))),'test','{}','Listing','none','2034-01-01 01:00:00')""",
        (prospect, cid, pid),
    )
    for hour in ("00", "02"):
        db.run(
            """INSERT INTO emails_log(project_id,doc_kind,to_email,subject,created_at)
                  VALUES (?,'other','studio@example.test','Job question',?)""",
            (pid, f"2034-01-01 {hour}:00:00"),
        )
    page = client.get(url)
    first, middle, last = page.context["timeline"]
    assert [first["kind"], middle["kind"], last["kind"]] == ["email", "handoff", "email"]
    assert middle["url"] == f"/admin/studio/prospects/{prospect}/handoff"
    assert "Ridge &lt;Agency&gt;" in page.text and "Private research" not in page.text
    assert client.get(middle["url"]).status_code == 200
    assert [e["kind"] for e in client.get(f"/admin/studio/clients/{cid}").context["timeline"]] == [
        "email",
        "email",
    ]


def test_every_schedule_view_orders_offset_and_utc_visits_by_instant(job, monkeypatch):
    client, url, cid, pid, et = job
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2099, 5, 1))
    later = _booking(cid, pid, et, "Sunset", "2099-05-01")
    first = _booking(None, pid, et, "Morning", "2099-05-01")
    db.run(
        """UPDATE bookings SET start_utc='2099-05-01 23:00:00',
           end_utc='2099-05-02 00:00:00' WHERE id=?""",
        (later,),
    )
    db.run(
        """UPDATE bookings SET start_utc='2099-05-01T07:00:00-07:00',
           end_utc='2099-05-01T15:00:00Z' WHERE id=?""",
        (first,),
    )
    cards = client.get("/admin/home").context["horizon_shoots"]
    assert [c["url"] for c in cards] == [f"{url}#visit-{first}", f"{url}#visit-{later}"]
    workspace = client.get(url)
    assert [b["id"] for b in workspace.context["workspace"]["visits"]] == [first, later]
    assert "10:00 AM EDT" in workspace.text and "11:00 AM EDT" in workspace.text
    for suffix in ("", "/projects/new"):
        page = client.get(f"/admin/studio/clients/{cid}{suffix}")
        assert "May 1, 2099 · 10:00 AM EDT" in page.text and "1 more confirmed" in page.text
    assert db.one("SELECT start_utc FROM bookings WHERE id=?", (first,))[0].endswith("-07:00")
    assert not db.one("SELECT 1 FROM tasks")


def test_month_start_in_studio_includes_previous_evening_in_another_zone(job, monkeypatch):
    client, url, cid, pid, et = job
    monkeypatch.setattr(studio, "_today", lambda: dt.date(2099, 5, 1))
    bid = _booking(cid, pid, et, "After midnight", "2099-05-01")
    db.run("UPDATE projects SET shoot_date='2099-05-01' WHERE id=?", (pid,))
    db.run(
        """UPDATE bookings SET start_utc='2099-04-30T21:15:00-07:00',
           end_utc='2099-04-30T22:15:00-07:00' WHERE id=?""",
        (bid,),
    )
    april = client.get("/admin/calendar?year=2099&month=4")
    may = client.get("/admin/calendar?year=2099&month=5")
    assert not april.context["has_events"]
    events = next(c["events"] for c in may.context["cells"] if c["day"] == 1)
    assert len(events) == 1 and events[0]["url"] == f"{url}#visit-{bid}"
    assert events[0]["label"].startswith("00:15 ")
    home = client.get("/admin/home")
    assert home.context["confirmed_n"] == 1 and home.context["upcoming_n"] == 0
    assert "12:15 AM EDT" in home.text and "12:15 AM EDT" in client.get(url).text


def test_offset_visit_in_progress_and_last_visit_use_utc_for_comparisons(job):
    client, url, cid, pid, et = job
    bid = _booking(cid, pid, et, "Current", "2099-01-01")
    # Stored clock is deliberately ahead of UTC even though the shoot has begun.
    db.run(
        """UPDATE bookings SET start_utc=strftime('%Y-%m-%dT%H:%M:%S+10:00','now','+9 hours'),
              end_utc=strftime('%Y-%m-%dT%H:%M:%S+10:00','now','+11 hours') WHERE id=?""",
        (bid,),
    )
    assert "In progress" in client.get(url).text
    assert "In progress" in client.get(f"/admin/studio/clients/{cid}").text
    db.run(
        """UPDATE bookings SET start_utc=strftime('%Y-%m-%dT%H:%M:%S+10:00','now','+8 hours'),
              end_utc=strftime('%Y-%m-%dT%H:%M:%S+10:00','now','+9 hours') WHERE id=?""",
        (bid,),
    )
    view = client.get(url).context["workspace"]
    assert not view["visits"] and view["previous"]["id"] == bid
    assert "No upcoming confirmed booking" in client.get(f"/admin/studio/clients/{cid}").text
