"""Chunked gallery uploads survive a dropped connection and a full disk.

The legacy POST /upload route stays for scripts. These tests drive the three
chunk routes the admin page uses: init, one append per offset, then complete.
"""

import os
import time

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.admin import uploads
from app.main import app

pytestmark = pytest.mark.integration

_CHUNK = uploads.CHUNK_BYTES


@pytest.fixture
def admin():
    with TestClient(app) as client:
        response = client.post(
            "/admin/login",
            data={"password": config.ADMIN_PASSWORD},
            follow_redirects=False,
        )
        assert response.status_code == 303
        yield client


@pytest.fixture
def gallery(admin):
    admin.post(
        "/admin/galleries",
        data={"title": "Chunk Shoot", "client_name": ""},
        follow_redirects=False,
    )
    row = db.one("SELECT id FROM galleries WHERE title='Chunk Shoot' ORDER BY id DESC LIMIT 1")
    gid = row["id"]
    try:
        yield gid
    finally:
        db.run(
            "DELETE FROM jobs WHERE json_extract(payload,'$.asset_id') IN "
            "(SELECT id FROM assets WHERE gallery_id=?)",
            (gid,),
        )
        db.run("DELETE FROM assets WHERE gallery_id=?", (gid,))
        db.run("DELETE FROM sections WHERE gallery_id=?", (gid,))
        db.run("DELETE FROM galleries WHERE id=?", (gid,))
        root = config.DATA_DIR / "tmp_uploads"
        if root.is_dir():
            for path in root.iterdir():
                path.unlink(missing_ok=True)


def _init(admin, gallery, name="frame.jpg", size=100, section_id=None):
    body = {"filename": name, "size": size}
    if section_id is not None:
        body["section_id"] = section_id
    return admin.post(f"/admin/galleries/{gallery}/uploads/init", json=body)


def _put(admin, gallery, upload_id, offset, data):
    return admin.put(
        f"/admin/galleries/{gallery}/uploads/{upload_id}?offset={offset}",
        content=data,
    )


def _assets(gallery):
    return db.all_("SELECT filename, stored, bytes FROM assets WHERE gallery_id=?", (gallery,))


def test_three_chunks_land_as_one_original(admin, gallery):
    payload = b"a" * (_CHUNK * 2) + b"b" * (_CHUNK // 2)
    opened = _init(admin, gallery, size=len(payload))
    assert opened.status_code == 200
    upload_id = opened.json()["upload_id"]
    assert opened.json()["chunk_bytes"] == _CHUNK
    offset = 0
    while offset < len(payload):
        chunk = payload[offset : offset + _CHUNK]
        put = _put(admin, gallery, upload_id, offset, chunk)
        assert put.status_code == 200
        assert put.json()["received"] == offset + len(chunk)
        offset += len(chunk)
    done = admin.post(f"/admin/galleries/{gallery}/uploads/{upload_id}/complete")
    assert done.status_code == 200
    assert done.json()["accepted"] == 1
    rows = _assets(gallery)
    assert len(rows) == 1
    assert rows[0]["filename"] == "frame.jpg"
    assert rows[0]["bytes"] == len(payload)
    stored = config.MEDIA_DIR / str(gallery) / "original" / rows[0]["stored"]
    assert stored.read_bytes() == payload
    assert list((config.DATA_DIR / "tmp_uploads").glob(f"{upload_id}.*")) == []
    job = db.one(
        "SELECT kind FROM jobs WHERE json_extract(payload,'$.asset_id')="
        "(SELECT id FROM assets WHERE gallery_id=?)",
        (gallery,),
    )
    assert job["kind"] == "image_derivatives"


def test_a_replayed_chunk_does_not_change_the_staged_file(admin, gallery):
    opened = _init(admin, gallery, size=4)
    upload_id = opened.json()["upload_id"]
    first = _put(admin, gallery, upload_id, 0, b"abcd")
    replay = _put(admin, gallery, upload_id, 0, b"abcd")
    assert first.status_code == replay.status_code == 200
    assert replay.json()["received"] == 4
    part = config.DATA_DIR / "tmp_uploads" / f"{upload_id}.part"
    assert part.read_bytes() == b"abcd"


def test_a_chunk_at_the_wrong_offset_is_refused(admin, gallery):
    opened = _init(admin, gallery, size=4)
    upload_id = opened.json()["upload_id"]
    refused = _put(admin, gallery, upload_id, 2, b"ab")
    assert refused.status_code == 409
    part = config.DATA_DIR / "tmp_uploads" / f"{upload_id}.part"
    assert part.read_bytes() == b""
    assert _assets(gallery) == []
    done = admin.post(f"/admin/galleries/{gallery}/uploads/{upload_id}/complete")
    assert done.status_code == 409
    assert _assets(gallery) == []


def test_init_refuses_a_full_disk_and_an_unknown_section(admin, gallery, monkeypatch):
    monkeypatch.setattr(uploads, "_free_gb", lambda: 0)
    refused = _init(admin, gallery, size=10)
    assert refused.status_code == 507
    assert list((config.DATA_DIR / "tmp_uploads").glob("*")) == []
    monkeypatch.setattr(uploads, "_free_gb", lambda: 10**9)
    unknown = _init(admin, gallery, size=10, section_id=999999)
    assert unknown.status_code == 400
    assert _assets(gallery) == []


def test_the_gallery_page_offers_the_drop_zone(admin, gallery):
    page = admin.get(f"/admin/galleries/{gallery}").text
    assert "data-drop" in page
    assert "/static/uploader.js" in page


def test_sweep_drops_a_staged_upload_that_has_gone_quiet(admin, gallery):
    opened = _init(admin, gallery, size=4)
    upload_id = opened.json()["upload_id"]
    root = config.DATA_DIR / "tmp_uploads"
    old = time.time() - 25 * 60 * 60
    for path in root.glob(f"{upload_id}.*"):
        os.utime(path, (old, old))
    fresh = _init(admin, gallery, name="keep.jpg", size=2)
    fresh_id = fresh.json()["upload_id"]
    assert uploads.sweep() == 2
    assert list(root.glob(f"{upload_id}.*")) == []
    assert list(root.glob(f"{fresh_id}.*"))
    _put(admin, gallery, fresh_id, 0, b"xy")
    for path in root.glob(f"{fresh_id}.json"):
        os.utime(path, (old, old))
    assert uploads.sweep() == 0
    assert (root / f"{fresh_id}.part").read_bytes() == b"xy"
