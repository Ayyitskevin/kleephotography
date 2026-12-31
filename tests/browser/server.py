"""Disposable loopback server for browser tests; never load operator data or workers."""

import argparse
import datetime as dt
import os
import secrets
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
DAY = dt.date(2037, 4, 15)
PASSWORD = "test-pw"  # pragma: allowlist secret (synthetic fixture only)


def deny_connection(*args, **kwargs):
    raise RuntimeError("Browser fixture server must not make outbound connections")


def run(*, check=False):
    scratch = ROOT / ".browser-tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="run-", dir=scratch) as data:
        # Do this before importing app/config, including for a developer with a live .env.
        for key in list(os.environ):
            if key.startswith("MISE_"):
                del os.environ[key]
        os.environ.update(
            MISE_ENV_FILE="/nonexistent",
            MISE_DATA_DIR=data,
            MISE_SECRET_KEY=secrets.token_hex(32),
            MISE_ADMIN_PASSWORD=PASSWORD,
            MISE_BASE_URL="http://127.0.0.1:8765",
            MISE_PORT="8765",
            MISE_TIMEZONE="America/New_York",
            MISE_RL_ADMIN="10000",
        )
        sys.path.insert(0, str(ROOT))
        # Browser routes are real; only the studio day and infrastructure are fixtures.
        from app import config, db
        from app.admin import studio
        from app.main import _require_secret_key, app

        studio._today = lambda: DAY
        _require_secret_key()
        assert config.DB_PATH.parent == Path(data)
        db.migrate()
        listing = db.run("INSERT INTO event_types(slug,name) VALUES ('re-repeat','Listing photos')")
        db.run(
            """INSERT INTO bookings
               (token,event_type_id,name,email,start_utc,end_utc,status)
               VALUES (?,?,'Demo agent','unlinked@fixture.example',
                       '2037-04-17 00:00:00','2037-04-17 01:00:00','confirmed')""",
            (secrets.token_hex(16), listing),
        )
        for viewport in ("desktop", "mobile"):
            for name in (
                "Café & Bar A",
                "Café & Bar B",
                "Stale Bistro",
                "Keyboard Bistro",
                "Navigation Café A",
                "Navigation Café B",
                "Navigation Café C",
            ):
                business = f"{viewport} {name}"
                pid = db.run(
                    "INSERT INTO prospects (business,source,qualification,business_key,contact_key) "
                    "VALUES (?, 'Synthetic browser fixture', 'potential_fit', ?, '')",
                    (business, business.casefold()),
                )
                db.run(
                    "INSERT INTO tasks (title,due_date,prospect_id) VALUES (?, ?, ?)",
                    (f"Review {business}", DAY.isoformat(), pid),
                )

            for index, name in enumerate(
                (
                    "Handoff Café & Bar",
                    "Reuse Handoff Bistro",
                    "Held Handoff Bistro",
                    "Keyboard Handoff Bistro",
                ),
                start=1,
            ):
                business = f"{viewport} {name}"
                email = f"{viewport}-handoff-{index}@fixture.example"
                pid = db.run(
                    "INSERT INTO prospects "
                    "(business,contact_name,email,source,qualification,notes,business_key,contact_key) "
                    "VALUES (?, ?, ?, 'Synthetic browser fixture', 'potential_fit', ?, ?, ?)",
                    (
                        business,
                        f"{viewport} Fixture Contact {index}",
                        email,
                        "Synthetic photography research; no outreach has been recorded.",
                        business.casefold(),
                        f"{viewport} fixture contact {index}",
                    ),
                )
                db.run(
                    "INSERT INTO tasks (title,due_date,prospect_id) VALUES (?, ?, ?)",
                    (f"Review {business}", DAY.isoformat(), pid),
                )
                if name == "Reuse Handoff Bistro":
                    client_id = db.run(
                        "INSERT INTO clients (name,company,email,notes) VALUES (?, ?, ?, ?)",
                        (
                            f"{viewport} Existing contact",
                            f"{viewport} Existing Studio",
                            email,
                            "Original existing client notes",
                        ),
                    )
                    project_id = db.run(
                        "INSERT INTO projects (client_id,title,status,shoot_date,notes,created_at,stage_changed_at) "
                        "VALUES (?, ?, 'consultation_call', '2037-05-01', ?, "
                        "datetime('now','-30 days'),datetime('now','-12 days'))",
                        (
                            client_id,
                            f"{viewport} Existing opportunity",
                            "Original existing project brief",
                        ),
                    )

                    db.run(
                        """INSERT INTO emails_log(project_id,doc_kind,to_email,subject,created_at)
                           VALUES (?, 'other', ?, 'Session planning', '2037-03-01 01:00:00')""",
                        (project_id, email),
                    )

                    # This is a recorded attempt only. No mail integration is enabled.
                    gallery_id = db.run(
                        """INSERT INTO galleries (slug, title, pin, project_id, client_id)
                           VALUES (?, 'Second visit', '', ?, ?)""",
                        (f"{viewport}-additional", project_id, client_id),
                    )
                    db.run(
                        """INSERT INTO gallery_mail_attempts
                           (submission_id, gallery_id, project_id, client_id, kind, outcome, started_at)
                           VALUES (lower(hex(randomblob(16))), ?, ?, ?, 'proofing', 'unknown',
                                   '2037-04-15 01:00:00')""",
                        (gallery_id, project_id, client_id),
                    )

                    for instant in ("2099-05-08 14:00:00", "2099-05-08 23:00:00"):
                        db.run(
                            """INSERT INTO bookings
                               (token,event_type_id,name,email,client_id,project_id,start_utc,end_utc,status)
                               VALUES (?,?,?,?,?,?,?,datetime(?, '+1 hour'),'confirmed')""",
                            (
                                secrets.token_hex(16),
                                listing,
                                viewport,
                                email,
                                client_id,
                                project_id,
                                instant,
                                instant,
                            ),
                        )

        # Archived fixtures let us exercise the manual draft editor without
        # adding work to the live queues used by other browser journeys.
        for iid, service in ((901, "Real Estate"), (902, "Portraits")):
            db.run(
                """INSERT INTO inquiries(id,kind,name,email,service,message,shoot_date,dismissed_at)
                   VALUES (?, 'contact', ?, ?, ?, 'Example inquiry', '2037-05-02', datetime('now'))""",
                (iid, f"Example {service}", f"example-{iid}@fixture.example", service),
            )

        with (
            patch.object(socket.socket, "connect", deny_connection),
            patch.object(socket.socket, "connect_ex", deny_connection),
        ):
            if check:
                from fastapi.testclient import TestClient

                # No context manager: application lifespan workers stay off, as in browser mode.
                with_client = TestClient(app)
                try:
                    assert with_client.get("/admin/login").status_code == 200
                    assert (
                        with_client.post("/admin/login", data={"password": PASSWORD}).status_code
                        == 200
                    )
                    page = with_client.get("/admin/studio/prospects/follow-ups")
                    assert page.status_code == 200 and "desktop Café &amp; Bar A" in page.text
                    assert db.one("SELECT COUNT(*) n FROM prospects")["n"] == 22
                    assert db.one("SELECT COUNT(*) n FROM tasks")["n"] == 22
                    assert db.one("SELECT COUNT(*) n FROM clients")["n"] == 2
                    assert db.one("SELECT COUNT(*) n FROM projects")["n"] == 2
                    assert db.one("SELECT COUNT(*) n FROM prospect_handoffs")["n"] == 0
                    assert db.one("SELECT COUNT(*) n FROM prospect_contact_events")["n"] == 0
                    print("Browser fixtures and real login/queue routes passed; workers off.")
                finally:
                    with_client.close()
            else:
                import uvicorn

                # Migration/fixtures ran above. Disable jobs and scheduled provider work.
                uvicorn.run(app, host="127.0.0.1", port=8765, lifespan="off")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate fixtures without a socket")
    run(check=parser.parse_args().check)
