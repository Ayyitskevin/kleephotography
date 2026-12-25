"""Adding a take does not resend every earlier number."""

import pytest
from fastapi.testclient import TestClient

from app import config, db, security
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "deltas.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.50", 50000)) as http:
        yield http


def test_an_added_take_leaves_earlier_numbers_alone(client):
    gid = db.run(
        "INSERT INTO galleries (slug, title, pin, published) VALUES ('delta', 'Delta', '1234', 1)"
    )
    ids = [
        db.run(
            """INSERT INTO assets (gallery_id, kind, filename, stored, status)
               VALUES (?, 'photo', ?, ?, 'ready')""",
            (gid, f"{n}.jpg", f"{n}.jpg"),
        )
        for n in range(3)
    ]
    token = "delta-visitor"
    db.run("INSERT INTO visitors (gallery_id, token) VALUES (?,?)", (gid, token))
    client.cookies.set(security.visitor_cookie_name(gid), security.sign(token))

    first = client.post(f"/g/delta/fav/{ids[0]}")
    client.post(f"/g/delta/fav/{ids[1]}")
    third = client.post(f"/g/delta/fav/{ids[2]}")
    assert third.status_code == 200
    assert third.text.startswith(f'<span id="take-{ids[2]}"')
    assert ">3</span>" in third.text
    assert "3 takes circled" in third.text
    assert f'id="take-{ids[0]}" hx-swap-oob' not in third.text
    assert f'id="take-{ids[1]}" hx-swap-oob' not in third.text
    assert "hx-swap-oob" not in first.text.split("sr-export-count")[0]

    removed = client.post(f"/g/delta/fav/{ids[0]}")
    assert f'id="take-{ids[1]}" hx-swap-oob="outerHTML"' in removed.text
    assert f'id="take-{ids[2]}" hx-swap-oob="outerHTML"' in removed.text
    assert ">1</span>" in removed.text and ">2</span>" in removed.text
    assert "2 takes circled" in removed.text
