"""Inquiry art follows the requested specialty, and a referral link carries no gallery title."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

pytestmark = pytest.mark.integration


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "specialty.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.49", 50000)) as http:
        yield http


def _frame(tag, stored):
    gid = db.run(
        "INSERT INTO galleries (slug, title, pin) VALUES (?, ?, '1234')",
        (f"gal-{stored}", stored),
    )
    return db.run(
        """INSERT INTO assets
           (gallery_id, kind, filename, stored, status, portfolio, portfolio_tag)
           VALUES (?, 'photo', ?, ?, 'ready', 1, ?)""",
        (gid, stored, stored, tag),
    )


def test_a_specialty_request_uses_only_its_own_frame(client):
    food = _frame("fb/menu", "food.jpg")
    estate = _frame("re/exterior", "estate.jpg")
    page = client.get("/contact?service=Real+Estate")
    assert f"/site/img/{estate}" in page.text
    assert f"/site/img/{food}" not in page.text
    assert "Listing / property scope" in page.text


def test_a_specialty_without_work_borrows_no_other_frame(client):
    _frame("fb/menu", "food.jpg")
    page = client.get("/contact?service=Portraits")
    assert "contact-photo" not in page.text
    assert "Subject / team scope" in page.text


def test_reserve_and_delivery_questions_stay_separate(client):
    db.run(
        "INSERT INTO galleries (slug, title, pin) VALUES ('private-reel', 'Private Dinner', '1234')"
    )
    reserve = client.get("/contact?prefill=reserve_shoot")
    assert "reserve a shoot" in reserve.text
    assert "Private Dinner" not in reserve.text
    assert "gallery delivery" not in reserve.text
    question = client.get("/contact?prefill=gallery_question&g=private-reel")
    assert "Private Dinner" in question.text
    assert "gallery delivery" in question.text
    missing = client.get("/contact?prefill=gallery_question&g=missing")
    assert "gallery delivery" not in missing.text


def test_gallery_referral_links_omit_the_title():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "templates" / "public"
    gallery = (root / "gallery.html").read_text()
    assert 'href="/contact?prefill=reserve_shoot"' in gallery
    assert "g.title" not in gallery.split("Reserve a shoot")[0].split("sr-prospect")[-1]
    assert "prefill=gallery_question&amp;g={{ g.slug | urlencode }}" in gallery
