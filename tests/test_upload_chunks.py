"""Chunked gallery uploads survive a dropped connection and a full disk.

The legacy POST /upload route stays for scripts. The admin page can recover
the staged prefix and retry both chunk writes and completion.
"""

import asyncio
import errno
import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from app import config, db, jobs
from app.admin import uploads
from app.main import app
from tests.jobtest import freeze_job_pool

pytestmark = pytest.mark.integration

_CHUNK = uploads.CHUNK_BYTES


@pytest.fixture
def admin(monkeypatch):
    # Stage real durable jobs, but don't run codecs on synthetic payloads.
    freeze_job_pool(monkeypatch)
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


def _revision(gallery):
    return db.one("SELECT content_rev FROM galleries WHERE id=?", (gallery,))["content_rev"]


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
    part = config.DATA_DIR / "tmp_uploads" / f"{upload_id}.part"
    staged = part.stat()
    done = admin.post(f"/admin/galleries/{gallery}/uploads/{upload_id}/complete")
    assert done.status_code == 200
    assert done.json()["accepted"] == 1
    rows = _assets(gallery)
    assert len(rows) == 1
    assert rows[0]["filename"] == "frame.jpg"
    assert rows[0]["bytes"] == len(payload)
    stored = config.MEDIA_DIR / str(gallery) / "original" / rows[0]["stored"]
    assert stored.read_bytes() == payload
    assert os.path.samestat(staged, stored.stat())  # no second full-size copy
    assert not part.exists()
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


def test_resume_digest_and_exact_replays_only(admin, gallery):
    upload_id = _init(admin, gallery, size=6).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    assert admin.get(url).json()["sha256"] == hashlib.sha256(b"").hexdigest()
    headers = {"X-Chunk-SHA256": hashlib.sha256(b"ab").hexdigest()}
    assert admin.put(url, content=b"xy", headers=headers).status_code == 409
    assert admin.put(url, content=b"ab", headers={"X-Chunk-SHA256": "bad"}).status_code == 400
    assert admin.get(url).json()["received"] == 0
    assert admin.put(url, content=b"ab", headers=headers).status_code == 200
    assert _put(admin, gallery, upload_id, 2, b"cd").status_code == 200
    assert _put(admin, gallery, upload_id, 0, b"ab").json() == {"received": 4}
    for offset, data in [(-1, b"x"), (0, b"xy"), (2, b"cc"), (3, b"de"), (4, b"efg")]:
        assert _put(admin, gallery, upload_id, offset, data).status_code == 409
    assert admin.get(url).json() == {
        "received": 4,
        "complete": False,
        "chunk_bytes": _CHUNK,
        "sha256": hashlib.sha256(b"abcd").hexdigest(),
    }
    other = f"/admin/galleries/{gallery + 1}/uploads/{upload_id}"
    assert admin.get(other).status_code == 404
    assert admin.put(other, content=b"ab").status_code == 404
    assert admin.post(other + "/complete").status_code == 404


@pytest.mark.parametrize("headers", [[], [(b"content-length", b"1")]])
def test_chunk_stream_stops_at_limit_even_without_honest_length(headers, monkeypatch):
    monkeypatch.setattr(uploads, "CHUNK_BYTES", 4)

    async def stream():
        yield {"type": "http.request", "body": b"1234", "more_body": True}
        yield {"type": "http.request", "body": b"5", "more_body": True}
        pytest.fail("read past the first over-limit frame")

    request = Request({"type": "http", "headers": headers}, receive=stream().__anext__)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(uploads.upload_chunk(1, "0" * 32, request))
    assert exc.value.status_code == 413


def test_concurrent_put_and_completion_have_one_effect(admin, gallery):
    upload_id = _init(admin, gallery, size=4).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    rev = _revision(gallery)
    start = Barrier(4, timeout=10)

    def race(data):
        start.wait()
        if data is None:
            return admin.post(url + "/complete")
        return admin.put(url, content=data)

    with ThreadPoolExecutor(4) as pool:
        writes = list(pool.map(race, [b"abcd", b"abcd", b"efgh", b"efgh"]))
        codes = [r.status_code for r in writes]
        assert codes in ([200, 200, 409, 409], [409, 409, 200, 200])
        winner = b"abcd" if codes[0] == 200 else b"efgh"
        results = list(pool.map(race, [None, winner, None, None]))
    assert [r.status_code for r in results] == [200] * 4
    assert results[1].json() == {"received": 4}
    assert admin.put(url, content=b"nope").status_code == 409
    assert admin.get(url).json() == {
        "received": 4,
        "complete": True,
        "chunk_bytes": _CHUNK,
        "sha256": hashlib.sha256(winner).hexdigest(),
    }
    assert len(_assets(gallery)) == 1
    assert _revision(gallery) == rev + 1
    staged = db.all_(
        "SELECT id FROM jobs WHERE json_extract(payload,'$.asset_id') IN "
        "(SELECT id FROM assets WHERE gallery_id=?)",
        (gallery,),
    )
    assert len(staged) == 1


def test_retry_after_commit_before_cleanup_and_expiring_receipt(admin, gallery, monkeypatch):
    upload_id = _init(admin, gallery, size=4).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    rev = _revision(gallery)
    assert admin.put(url, content=b"abcd").status_code == 200

    def interrupt(_job_ids):
        raise RuntimeError("interrupted after commit")

    monkeypatch.setattr(jobs, "dispatch", interrupt)
    with pytest.raises(RuntimeError, match="interrupted after commit"):
        uploads._complete_upload(gallery, upload_id)
    monkeypatch.setattr(uploads, "_free_gb", lambda: 0)
    assert admin.post(url + "/complete").json() == {"accepted": 1, "rejected": []}
    assert len(_assets(gallery)) == 1
    assert _revision(gallery) == rev + 1
    old = time.time() - 25 * 60 * 60
    for path in (config.DATA_DIR / "tmp_uploads").glob(f"{upload_id}.*"):
        os.utime(path, (old, old))
    assert admin.get(url).status_code == 404
    assert admin.post(url + "/complete").status_code == 404
    assert uploads.sweep() >= 1
    original = config.MEDIA_DIR / str(gallery) / "original" / _assets(gallery)[0]["stored"]
    assert original.read_bytes() == b"abcd"


def test_low_disk_and_deleted_section_leave_stage_intact(admin, gallery, monkeypatch):
    section = db.run("INSERT INTO sections (gallery_id, name) VALUES (?, 'Scene')", (gallery,))
    upload_id = _init(admin, gallery, size=4, section_id=section).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    rev = _revision(gallery)
    with monkeypatch.context() as low:
        low.setattr(uploads, "_free_gb", lambda: 0)
        assert admin.put(url, content=b"abcd").status_code == 507
        assert admin.get(url).json()["received"] == 0
    assert admin.put(url, content=b"abcd").status_code == 200
    with monkeypatch.context() as low:
        low.setattr(uploads, "_free_gb", lambda: 0)
        assert admin.post(url + "/complete").status_code == 507
    db.run("DELETE FROM sections WHERE id=?", (section,))
    assert admin.post(url + "/complete").status_code == 400
    assert admin.get(url).json()["sha256"] == hashlib.sha256(b"abcd").hexdigest()
    assert _assets(gallery) == []
    assert _revision(gallery) == rev
    assert not (config.MEDIA_DIR / str(gallery) / "original" / f"{upload_id}.jpg").exists()


def test_sweep_skips_inflight_commit_and_rollback_is_retryable(admin, gallery, monkeypatch):
    upload_id = _init(admin, gallery, size=4).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    assert admin.put(url, content=b"abcd").status_code == 200
    rev = _revision(gallery)
    entered, resume = Event(), Event()
    stage = jobs.stage

    def fail(con, kind, payload):
        stage(con, kind, payload)
        entered.set()
        assert resume.wait(10)
        raise RuntimeError("rollback")

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(jobs, "stage", fail)
        attempt = pool.submit(uploads._complete_upload, gallery, upload_id)
        try:
            assert entered.wait(10)
            patch.setattr(uploads, "_STALE_SECONDS", -1)
            assert uploads.sweep() == 0
        finally:
            resume.set()
        with pytest.raises(RuntimeError, match="rollback"):
            attempt.result()
    assert _assets(gallery) == []
    assert _revision(gallery) == rev
    assert not (config.MEDIA_DIR / str(gallery) / "original" / f"{upload_id}.jpg").exists()
    assert admin.get(url).json()["sha256"] == hashlib.sha256(b"abcd").hexdigest()
    assert admin.post(url + "/complete").status_code == 200
    assert _revision(gallery) == rev + 1


def test_disk_full_during_promotion_is_retryable(admin, gallery, monkeypatch):
    upload_id = _init(admin, gallery, size=4).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    assert admin.put(url, content=b"abcd").status_code == 200

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", full)
        assert admin.post(url + "/complete").status_code == 507
    assert _assets(gallery) == []
    assert admin.post(url + "/complete").status_code == 200


def test_failed_write_rolls_back_to_last_acknowledged_offset(admin, gallery, monkeypatch):
    upload_id = _init(admin, gallery, size=4).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    assert admin.put(url, content=b"ab").status_code == 200
    open_file = Path.open

    @contextmanager
    def fail_flush(path, mode="r", *args, **kwargs):
        with open_file(path, mode, *args, **kwargs) as stream:
            yield stream
        if mode == "ab" and path.name == f"{upload_id}.part":
            raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_flush)
        assert _put(admin, gallery, upload_id, 2, b"cd").status_code == 507
    assert admin.get(url).json()["sha256"] == hashlib.sha256(b"ab").hexdigest()
    assert _put(admin, gallery, upload_id, 2, b"cd").json() == {"received": 4}


def test_cross_device_copy_cleans_partial_destination(admin, gallery, monkeypatch):
    upload_id = _init(admin, gallery, name="take.mp4", size=4).json()["upload_id"]
    url = f"/admin/galleries/{gallery}/uploads/{upload_id}"
    assert admin.put(url, content=b"abcd").status_code == 200

    def different_mount(*args):
        raise OSError(errno.EXDEV, "different mount")

    def partial(src, dst):
        dst.write(src.read(2))
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(os, "link", different_mount)
    with monkeypatch.context() as patch:
        patch.setattr(uploads.shutil, "copyfileobj", partial)
        assert admin.post(url + "/complete").status_code == 507
    assert _assets(gallery) == []
    assert admin.post(url + "/complete").json() == {"accepted": 1, "rejected": []}
    assert admin.get(url).json()["sha256"] == hashlib.sha256(b"abcd").hexdigest()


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
    assert admin.get(f"/admin/galleries/{gallery}/uploads/{upload_id}").status_code == 404
    assert _put(admin, gallery, upload_id, 0, b"ab").status_code == 404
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
