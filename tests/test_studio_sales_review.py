"""The sales queue is advisory: never a promise of engagement or a send task."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin.studio_context import _sales_review
from app.main import app
from tests.test_project_workflows import studio as studio
from tests.test_project_workflows import visit


def opportunity(pid, age, status="proposal_sent", value=0):
    return {
        "id": pid,
        "days_quiet": age,
        "status": status,
        "value_cents": value,
    }


@pytest.mark.unit
def test_queue_excludes_booked_recent_and_unknown_age_opportunities():
    rows = [
        opportunity(1, 40, "retainer_paid"),
        opportunity(2, 40, "project_closed"),
        opportunity(3, 40, "contract_signed"),
        opportunity(4, 6),
        opportunity(5, None),
        opportunity(6, 7),
    ]
    result = _sales_review(rows)
    assert [r["project"]["id"] for r in result["sales_review"]] == [6]
    assert result["sales_review_total"] == 1


@pytest.mark.unit
def test_oldest_first_value_breaks_ties_and_limit_preserves_total():
    rows = [opportunity(i, 8, value=100) for i in range(1, 8)]
    rows += [opportunity(8, 8, value=200), opportunity(9, 9, value=None)]
    result = _sales_review(reversed(rows))
    assert [r["project"]["id"] for r in result["sales_review"]] == [9, 8, 1, 2, 3]
    assert result["sales_review_total"] == 9


@pytest.mark.integration
def test_queue_is_private_read_only_and_updates_with_the_board():
    cid = db.run("INSERT INTO clients (name) VALUES (?)", ("Synthetic sales review",))
    pid = db.run(
        """INSERT INTO projects (client_id, title, created_at, stage_changed_at)
           VALUES (?, ?, datetime('now','-20 days'), datetime('now','-20 days'))""",
        (cid, "<Sales review fixture>"),
    )
    # No lifespan: these route checks need SQLite, not background job/sender threads.
    client = TestClient(app)
    try:
        assert client.get("/admin/studio", follow_redirects=False).status_code == 303
        client.post("/admin/login", data={"password": config.ADMIN_PASSWORD})
        before = tuple(db.one("SELECT * FROM projects WHERE id=?", (pid,)))
        response = client.get("/admin/studio")
        assert response.status_code == 200
        queue = response.text.split('id="sales-review-title"', 1)[1].split("</section>", 1)[0]
        assert "&lt;Sales review fixture&gt;" in queue
        assert "No client activity recorded" in queue
        assert "since stage entry / creation" in queue
        assert "Value not recorded" in queue
        assert tuple(db.one("SELECT * FROM projects WHERE id=?", (pid,))) == before
        assert 'id="sales-review-title"' not in client.get("/").text
        response = client.post(
            f"/admin/studio/projects/{pid}/status",
            data={"status": "consultation_call"},
            headers={"HX-Request": "true"},
        )
        assert response.status_code == 200
        queue = response.text.split('id="sales-review-title"', 1)[1].split("</section>", 1)[0]
        # The existing fallback clock resets on the move; the refreshed queue
        # must remove the row rather than leaving a stale follow-up suggestion.
        assert "Sales review fixture" not in queue
    finally:
        client.close()
        db.run("DELETE FROM audit_log WHERE entity_type='project' AND entity_id=?", (pid,))
        db.run("DELETE FROM projects WHERE id=?", (pid,))
        db.run("DELETE FROM clients WHERE id=?", (cid,))


REVIEW = "/admin/studio/sales-review"


@pytest.mark.integration
def test_review_all_retains_board_order_filters_before_paging_and_clamps(studio):
    s = studio
    db.run("UPDATE clients SET company='Agency & Co.' WHERE id=?", (s.cid,))
    for n in range(25):
        db.run(
            """INSERT INTO projects(client_id,title,status,created_at,stage_changed_at,notes)
               VALUES (?, ?, ?, datetime('now','-18 days'),datetime('now','-18 days'),'private brief')""",
            (s.cid, f"Lane <{n}>", "proposal_sent" if n > 20 else "inquiry_received"),
        )
    board = s.web.get("/admin/studio")
    assert board.context["sales_review_total"] == 25
    assert len(board.context["sales_review"]) == 5 and f'href="{REVIEW}"' in board.text
    first = s.web.get(REVIEW)
    assert first.context["total"] == 25 and len(first.context["opportunities"]) == 20
    assert first.context["opportunities"][:5] == board.context["sales_review"]
    assert "private brief" not in first.text and "No client activity recorded" in first.text
    query = {"q": "agency & CO.", "stage": "inquiry_received"}
    second = s.web.get(REVIEW, params=dict(query, page=99))
    assert second.context["page"] == 2 and second.context["total"] == 21
    assert len(second.context["opportunities"]) == 1 and "Lane &lt;20&gt;" in second.text
    assert "agency%20%26%20CO." in second.text and "stage=inquiry_received" in second.text
    proposals = s.web.get(REVIEW, params={"q": "MoRgAn", "stage": "proposal_sent", "page": 2})
    assert proposals.context["page"] == 1 and proposals.context["total"] == 4
    assert "Lane &lt;24&gt;" in proposals.text
    assert "Morgan · Agency &amp; Co." in proposals.text
    exact = s.web.get(REVIEW, params={"q": "<23>"})
    assert exact.context["total"] == 1 and "Lane &lt;23&gt;" in exact.text
    assert s.web.get(REVIEW, params={"q": "private brief"}).context["total"] == 0
    assert s.web.get(REVIEW, params={"stage": "unknown"}).status_code == 400
    assert not db.one("SELECT 1 FROM tasks")
    assert not db.one("SELECT 1 FROM audit_log")


@pytest.mark.integration
def test_each_review_row_tracks_its_own_next_task_and_confirmed_visit(studio):
    s = studio
    db.run("UPDATE projects SET stage_changed_at=datetime('now','-21 days')")
    visit(s, start="2099-04-02 02:00:00")
    visit(s, status="cancelled", pid=s.b)
    visit(s, status="pending_payment", pid=s.b)
    other = db.run("INSERT INTO clients(name) VALUES ('Morgan')")
    visit(s, cid=other, pid=s.b)
    db.run("INSERT INTO tasks(title,project_id) VALUES ('Undated',?)", (s.a,))
    db.run("INSERT INTO tasks(title,project_id,done) VALUES ('Old reminder',?,1)", (s.b,))
    tid = db.run(
        "INSERT INTO tasks(title,project_id,due_date) VALUES ('Ask about fence',?,'2034-01-03')",
        (s.a,),
    )
    page = s.web.get(REVIEW)
    assert page.text.count("Apr 1, 2099 · 10:00 PM EDT") == 1
    assert page.text.count("No open project task") == 1
    assert "Ask about fence" in page.text and "Old reminder" not in page.text
    assert f'href="/admin/tasks?project_id={s.a}#task-{tid}"' in page.text
    assert f'href="/admin/tasks?project_id={s.b}"' in page.text
    assert page.text.count("No upcoming confirmed visit") == 1
    assert not db.one("SELECT 1 FROM messages") and not db.one("SELECT 1 FROM jobs")
    assert not db.one("SELECT 1 FROM project_workflows")


@pytest.mark.integration
def test_client_hold_excludes_every_listing_and_preserves_other_clients(studio):
    s = studio
    prospect = db.run("""INSERT INTO prospects(business,source,qualification,business_key,contact_key)
                         VALUES ('Agency','Test','potential_fit','agency','')""")
    db.run(
        """INSERT INTO prospect_handoffs
            (prospect_id,client_id,project_id,operation_key,request_digest,prospect_snapshot,photography_need,task_disposition)
            VALUES (?,?,?,lower(hex(randomblob(16))),'test','{}','Listing','none')""",
        (prospect, s.cid, s.a),
    )
    db.run(
        """INSERT INTO prospect_outreach_preferences(prospect_id,mode,reason,version,last_command_digest)
              VALUES (?,'stopped','synthetic',1,'test')""",
        (prospect,),
    )
    other = db.run("INSERT INTO clients(name) VALUES ('Morgan')")
    db.run("INSERT INTO projects(client_id,title) VALUES (?, 'Different client')", (other,))
    db.run("UPDATE projects SET stage_changed_at=datetime('now','-24 days')")
    result = s.web.get(REVIEW)
    assert result.context["total"] == 1 and "Different client" in result.text
    assert "River House" not in result.text and "Hill House" not in result.text
    s.web.cookies.clear()
    assert s.web.get(REVIEW).status_code == 303
