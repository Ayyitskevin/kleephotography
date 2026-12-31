"""The studio must never assemble a completed selection from different visitors."""

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin import studio_context
from app.main import app
from app.public.gallery import _proof_status_for_visitor

pytestmark = pytest.mark.integration


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "proof.db")
    db.migrate()
    with TestClient(app, client=("192.0.2.46", 50000)) as client:
        login = client.post(
            "/admin/login", data={"password": config.ADMIN_PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        yield client


@pytest.fixture
def project(admin):
    cid = db.run("INSERT INTO clients (name) VALUES ('Proof client')")
    return db.run("INSERT INTO projects (client_id, title) VALUES (?, 'Shoot')", (cid,))


def _gallery(project, slug):
    gid = db.run(
        "INSERT INTO galleries (slug,title,pin,project_id,published) VALUES (?,?,?,?,1)",
        (slug, slug, "1234", project),
    )
    visitors = [
        db.run("INSERT INTO visitors (gallery_id,token) VALUES (?,?)", (gid, f"{slug}-{n}"))
        for n in range(2)
    ]
    return gid, *visitors


def _section(gid, name, target):
    return db.run(
        "INSERT INTO sections (gallery_id,name,proof_target) VALUES (?,?,?)",
        (gid, name, target),
    )


def _pick(gid, section, visitor, count):
    for index in range(count):
        name = f"{visitor}-{section}-{index}.jpg"
        aid = db.run(
            """INSERT INTO assets (gallery_id,section_id,kind,filename,stored,status)
               VALUES (?,?,'photo',?,?,'ready')""",
            (gid, section, name, name),
        )
        db.run("INSERT INTO favorites (visitor_id,asset_id) VALUES (?,?)", (visitor, aid))


def _card(admin, gid):
    cards = admin.get("/admin/galleries").context["cards"]
    return next(c for c in cards if c["id"] == gid)


def test_split_chapters_wait_for_one_complete_reviewer(admin, project):
    gid, first, second = _gallery(project, "Split")
    hero = _section(gid, "Hero", 6)
    food = _section(gid, "Food", 4)
    _pick(gid, hero, first, 6)
    _pick(gid, food, second, 4)
    assert _proof_status_for_visitor(gid, first)["remaining"] == 4
    assert _proof_status_for_visitor(gid, second)["remaining"] == 6
    card = _card(admin, gid)
    assert card["status"] == "Proofing"
    assert card["favs"] == 10
    gallery = f"/admin/galleries/{gid}"
    assert len(admin.get(gallery + "/favorites.txt").text.splitlines()) == 10
    detail = admin.get(gallery)
    assert "reviewer closest to finishing" in detail.text
    assert "6 / 6 ready" in detail.text and "0 / 4 picked" in detail.text
    waiting = admin.get("/admin/studio/activity").context["proofing_waiting"]
    assert [(w["gallery_id"], w["n_chapters"], w["remaining"]) for w in waiting] == [(gid, 1, 4)]

    _pick(gid, food, first, 4)
    assert _proof_status_for_visitor(gid, first)["complete"]
    assert not _proof_status_for_visitor(gid, second)["complete"]
    assert not studio_context._ctx_proofing()
    assert _card(admin, gid)["status"] == "Delivered"


def test_split_single_target_and_sibling_gallery_keep_their_own_links(admin, project):
    gid, first, second = _gallery(project, "Portraits")
    chapter = _section(gid, "Selects", 10)
    _pick(gid, chapter, first, 6)
    _pick(gid, chapter, second, 4)
    other, _, _ = _gallery(project, "Team")
    _section(other, "Team", 3)
    _section(other, "Extras", 0)
    activity = admin.get("/admin/studio/activity")
    waiting = activity.context["proofing_waiting"]
    assert {w["gallery_id"]: w["remaining"] for w in waiting} == {gid: 4, other: 3}
    strip = activity.text.split('aria-label="Proofing waiting"', 1)[1].split("</section>", 1)[0]
    for gallery_id, title in ((gid, "Portraits"), (other, "Team")):
        assert f'href="/admin/galleries/{gallery_id}"' in strip
        assert f"<span>{title}</span>" in strip
    assert "6 / 10 picked" in admin.get(f"/admin/galleries/{gid}").text
    assert _card(admin, other)["status"] == "Proofing"
    db.run("UPDATE galleries SET expires_at='2000-01-01' WHERE id=?", (other,))
    assert _card(admin, other)["status"] == "Expiring"


def test_lowered_target_caps_each_reviewer_before_tie_break(admin, project):
    gid, first, second = _gallery(project, "Tie")
    a = _section(gid, "First", 2)
    b = _section(gid, "Second", 4)
    _pick(gid, b, second, 4)
    _pick(gid, a, first, 2)
    db.run("UPDATE sections SET proof_target=2 WHERE id=?", (b,))
    detail = admin.get(f"/admin/galleries/{gid}")
    assert detail.context["section_picks"] == {a: 2, b: 0}
    assert studio_context._ctx_proofing()[0]["remaining"] == 2
    db.run("DELETE FROM favorites WHERE visitor_id=?", (first,))
    assert admin.get(f"/admin/galleries/{gid}").context["section_picks"] == {a: 0, b: 2}
