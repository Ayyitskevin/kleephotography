import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import config, db, jobs, security
from ..imaging import PHOTO_EXTS, VIDEO_EXTS
from ..safe_path import path_within
from . import common

log = logging.getLogger("mise.admin.uploads")
router = APIRouter(prefix="/admin", dependencies=[Depends(security.require_admin)])

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")
_UPLOAD_ID = re.compile(r"^[0-9a-f]{32}$")
CHUNK_BYTES = 8 << 20
_STALE_SECONDS = 24 * 60 * 60


def _free_gb() -> float:
    return shutil.disk_usage(config.DATA_DIR).free / 1e9


def _cleanup_staged_uploads(originals: list[Path]) -> None:
    for original in originals:
        original.unlink(missing_ok=True)


@router.post("/galleries/{gallery_id}/upload")
async def upload(gallery_id: int, files: list[UploadFile], section_id: int | None = None):
    """Only the byte streaming stays on the loop — it IS the await.

    The database preflight, the disk-space stat, the directory creation and the
    whole commit block are blocking, and on the event loop they stall every other
    request. Uploads are the longest-running admin action there is, so this is
    the handler where that hurts most. Same split as the rest of the de-async
    sweep (the fence in tests/test_deasync.py now covers this module).
    """
    section_id, base = await run_in_threadpool(_upload_preflight, gallery_id, section_id)

    rejected: list[str] = []
    originals: list[Path] = []
    staged: list[tuple[str, str, str, int]] = []
    try:
        for f in files:
            name = _SAFE_NAME.sub("_", Path(f.filename or "upload").name)
            ext = Path(name).suffix.lower()
            if ext in PHOTO_EXTS:
                kind = "photo"
            elif ext in VIDEO_EXTS:
                kind = "video"
            else:
                rejected.append(name)
                continue
            stored = f"{uuid.uuid4().hex}{ext}"
            original = base / "original" / stored
            originals.append(original)
            size = await common.save_upload(f, original)
            staged.append((kind, name, stored, size))
    except Exception:
        await run_in_threadpool(_cleanup_staged_uploads, originals)
        raise

    return await run_in_threadpool(
        _commit_uploads, gallery_id, section_id, staged, originals, rejected
    )


def _upload_preflight(gallery_id: int, section_id: int | None) -> tuple[int | None, Path]:
    db.get_or_404("SELECT id FROM galleries WHERE id=?", (gallery_id,))
    # Preflight before creating media directories or copying upload bytes. The same
    # ownership check runs again inside the write transaction after all awaited
    # file saves, because a section id can be deleted and reused meanwhile.
    if section_id is not None and not db.one(
        "SELECT id FROM sections WHERE id=? AND gallery_id=?", (section_id, gallery_id)
    ):
        raise HTTPException(status_code=400, detail="unknown section")
    # Land new uploads in the gallery's first section (its display order) instead
    # of the catch-all "More" bucket that forces manual moving. Stays None when the
    # gallery has no custom sections — the clean default.
    if section_id is None:
        first = db.one(
            "SELECT id FROM sections WHERE gallery_id=? ORDER BY position, id LIMIT 1",
            (gallery_id,),
        )
        if first:
            section_id = first["id"]
    if _free_gb() < config.MIN_FREE_GB:
        raise HTTPException(status_code=507, detail="low disk space — upload refused")

    base = config.MEDIA_DIR / str(gallery_id)
    for sub in ("original", "web", "thumb"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    return section_id, base


def _commit_uploads(
    gallery_id: int,
    section_id: int | None,
    staged: list[tuple[str, str, str, int]],
    originals: list[Path],
    rejected: list[str],
) -> dict:
    accepted: list[int] = []
    job_ids: list[int] = []
    if staged:
        try:
            with db.tx() as con:
                if not con.execute("SELECT id FROM galleries WHERE id=?", (gallery_id,)).fetchone():
                    raise HTTPException(status_code=404, detail="unknown gallery")
                if (
                    section_id is not None
                    and not con.execute(
                        "SELECT id FROM sections WHERE id=? AND gallery_id=?",
                        (section_id, gallery_id),
                    ).fetchone()
                ):
                    raise HTTPException(status_code=400, detail="unknown section")
                for kind, name, stored, size in staged:
                    asset_id = con.execute(
                        "INSERT INTO assets "
                        "(gallery_id, section_id, kind, filename, stored, bytes) "
                        "VALUES (?,?,?,?,?,?)",
                        (gallery_id, section_id, kind, name, stored, size),
                    ).lastrowid
                    accepted.append(asset_id)
                    job_ids.append(
                        jobs.stage(
                            con,
                            "image_derivatives" if kind == "photo" else "video_transcode",
                            {"asset_id": asset_id},
                        )
                    )
                con.execute(
                    "UPDATE galleries SET content_rev=content_rev+1 WHERE id=?", (gallery_id,)
                )
        except Exception:
            _cleanup_staged_uploads(originals)
            raise
        jobs.dispatch(job_ids)
    log.info("gallery %s: %d accepted, %d rejected", gallery_id, len(accepted), len(rejected))
    return {"accepted": len(accepted), "rejected": rejected}


def _stage_root() -> Path:
    root = config.DATA_DIR / "tmp_uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _staged_paths(upload_id: str) -> tuple[Path, Path]:
    if not _UPLOAD_ID.fullmatch(upload_id or ""):
        raise HTTPException(status_code=404, detail="unknown upload")
    root = _stage_root()
    return path_within(root, f"{upload_id}.part"), path_within(root, f"{upload_id}.json")


@dataclass
class _Upload:
    meta: dict
    meta_path: Path
    part: Path
    original: Path
    complete: bool

    @property
    def path(self) -> Path:
        return self.original if self.complete else self.part


def _expired(meta_path: Path, part: Path) -> bool:
    cutoff = time.time() - _STALE_SECONDS
    return meta_path.stat().st_mtime < cutoff and (
        not part.exists() or part.stat().st_mtime < cutoff
    )


@contextmanager
def _disk_errors():
    try:
        yield
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise HTTPException(status_code=507, detail="low disk space — upload refused") from exc
        raise


@contextmanager
def _locked_upload(gallery_id: int, upload_id: str):
    """The metadata inode is stable until sweep, including across worker restarts."""
    part, meta_path = _staged_paths(upload_id)
    try:
        with _disk_errors(), meta_path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Stat by name after locking: sweep may have unlinked it while we waited.
            if _expired(meta_path, part):
                raise HTTPException(status_code=404, detail="unknown upload")
            meta = json.load(lock)
            if meta["gallery_id"] != gallery_id:
                raise HTTPException(status_code=404, detail="unknown upload")
            original = path_within(
                config.MEDIA_DIR, str(gallery_id), "original", upload_id + meta["ext"]
            )
            # The stable stored name makes the asset itself the commit receipt.
            # This also covers a process dying after commit but before part cleanup.
            staged = part.is_file()
            complete = False
            if not staged or part.stat().st_size == meta["size"]:
                complete = bool(
                    db.one(
                        "SELECT id FROM assets WHERE gallery_id=? AND stored=?",
                        (gallery_id, original.name),
                    )
                )
            if (complete and not original.is_file()) or (not complete and not staged):
                raise HTTPException(status_code=404, detail="unknown upload")
            yield _Upload(meta, meta_path, part, original, complete)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="unknown upload") from exc


def _kind_for(filename: str) -> tuple[str, str, str]:
    name = _SAFE_NAME.sub("_", Path(filename or "upload").name)
    ext = Path(name).suffix.lower()
    if ext in PHOTO_EXTS:
        return name, ext, "photo"
    if ext in VIDEO_EXTS:
        return name, ext, "video"
    raise HTTPException(status_code=400, detail="unsupported type")


def _section_id(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=400, detail="bad section")
    return value


@_disk_errors()
def _init_upload(gallery_id: int, section_id, filename: str, size) -> dict:
    if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size < 2**63:
        raise HTTPException(status_code=400, detail="bad size")
    if not isinstance(filename, str):
        raise HTTPException(status_code=400, detail="bad filename")
    name, ext, kind = _kind_for(filename)
    section_id, _base = _upload_preflight(gallery_id, _section_id(section_id))
    upload_id = uuid.uuid4().hex
    part, meta_path = _staged_paths(upload_id)
    meta = {
        "gallery_id": gallery_id,
        "section_id": section_id,
        "filename": name,
        "ext": ext,
        "kind": kind,
        "size": size,
    }
    part.touch(exist_ok=False)
    try:
        with meta_path.open("x") as out:
            json.dump(meta, out)
    except OSError as exc:
        part.unlink(missing_ok=True)
        if exc.errno != errno.EEXIST:
            meta_path.unlink(missing_ok=True)
        raise
    return {"upload_id": upload_id, "chunk_bytes": CHUNK_BYTES}


def _append_chunk(
    gallery_id: int, upload_id: str, offset: int, data: bytearray, digest: str | None = None
) -> dict:
    """Only the exact next range can write; older ranges must match byte for byte."""
    if offset < 0:
        raise HTTPException(status_code=409, detail="offset mismatch")
    if len(data) > CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="chunk too large")
    if digest is not None:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise HTTPException(status_code=400, detail="bad chunk sha256")
        if hashlib.sha256(data).hexdigest() != digest.lower():
            raise HTTPException(status_code=409, detail="chunk sha256 mismatch")
    with _locked_upload(gallery_id, upload_id) as session:
        have = session.path.stat().st_size
        end = offset + len(data)
        if end <= have:
            with session.path.open("rb") as inp:
                inp.seek(offset)
                if inp.read(len(data)) == data:
                    return {"received": have}
        if session.complete or offset != have or end > session.meta["size"]:
            raise HTTPException(status_code=409, detail="offset mismatch")
        if _free_gb() < config.MIN_FREE_GB:
            raise HTTPException(status_code=507, detail="low disk space — upload refused")
        try:
            with session.part.open("ab") as out:
                out.write(data)
        except OSError:
            # A partial write (including a failed flush) must not advance the offset.
            os.truncate(session.part, have)
            raise
        return {"received": end}


def _promote(part: Path, original: Path) -> None:
    """Keep the part available for rollback until the asset transaction commits."""
    try:
        os.link(part, original)
    except FileExistsError:
        # A previous process may have stopped between link and transaction.
        if not part.samefile(original):
            raise HTTPException(status_code=409, detail="original already exists")
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # A separately mounted media volume cannot share an inode with staging.
        with part.open("rb") as src:
            dst = original.open("xb")
            try:
                with dst:
                    shutil.copyfileobj(src, dst)
            except OSError:
                original.unlink(missing_ok=True)
                raise


def _complete_upload(gallery_id: int, upload_id: str) -> dict:
    with _locked_upload(gallery_id, upload_id) as session:
        if session.complete:
            session.part.unlink(missing_ok=True)
            return {"accepted": 1, "rejected": []}
        meta = session.meta
        if session.part.stat().st_size != meta["size"]:
            raise HTTPException(status_code=409, detail="incomplete upload")
        if _free_gb() < config.MIN_FREE_GB:
            raise HTTPException(status_code=507, detail="low disk space — upload refused")
        original = session.original
        _promote(session.part, original)
        result = _commit_uploads(
            gallery_id,
            meta["section_id"],
            [(meta["kind"], meta["filename"], original.name, meta["size"])],
            [original],
            [],
        )
        session.meta_path.touch()  # allow one recovery window after completion
        session.part.unlink(missing_ok=True)
        return result


def sweep() -> int:
    """Expire staging and receipts, skipping active operations until the next tick."""
    root = config.DATA_DIR / "tmp_uploads"
    if not root.is_dir():
        return 0
    removed = 0
    for path in root.iterdir():
        if not _UPLOAD_ID.fullmatch(path.stem):
            continue
        try:
            if path.suffix == ".part" and not path.with_suffix(".json").exists():
                # Initialization interrupted before publishing metadata.
                if path.stat().st_mtime < time.time() - _STALE_SECONDS:
                    path.unlink()
                    removed += 1
            elif path.suffix == ".json":
                part = path.with_suffix(".part")
                with path.open("rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if _expired(path, part):
                        if part.exists():
                            part.unlink()
                            removed += 1
                        path.unlink()
                        removed += 1
        except (FileNotFoundError, BlockingIOError):
            continue
    return removed


@router.post("/galleries/{gallery_id}/uploads/init")
async def upload_init(gallery_id: int, request: Request):
    raw = bytearray()
    async for frame in request.stream():
        if len(raw) + len(frame) > 16 * 1024:
            raise HTTPException(status_code=413, detail="upload metadata too large")
        raw.extend(frame)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="expected json")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected json")
    return await run_in_threadpool(
        _init_upload,
        gallery_id,
        body.get("section_id"),
        body.get("filename") or "",
        body.get("size"),
    )


@router.get("/galleries/{gallery_id}/uploads/{upload_id}")
def upload_status(gallery_id: int, upload_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with _locked_upload(gallery_id, upload_id) as session, session.path.open("rb") as src:
        return {
            "received": os.fstat(src.fileno()).st_size,
            "complete": session.complete,
            "chunk_bytes": CHUNK_BYTES,
            "sha256": hashlib.file_digest(src, "sha256").hexdigest(),
        }


@router.put("/galleries/{gallery_id}/uploads/{upload_id}")
async def upload_chunk(gallery_id: int, upload_id: str, request: Request, offset: int = 0):
    length = request.headers.get("content-length")
    if length:
        try:
            declared = int(length)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad content-length")
        if declared < 0:
            raise HTTPException(status_code=400, detail="bad content-length")
        if declared > CHUNK_BYTES:
            raise HTTPException(status_code=413, detail="chunk too large")
    data = bytearray()
    async for frame in request.stream():
        if len(data) + len(frame) > CHUNK_BYTES:
            raise HTTPException(status_code=413, detail="chunk too large")
        data.extend(frame)
    if length and len(data) != declared:
        raise HTTPException(status_code=400, detail="bad content-length")
    return await run_in_threadpool(
        _append_chunk, gallery_id, upload_id, offset, data, request.headers.get("x-chunk-sha256")
    )


@router.post("/galleries/{gallery_id}/uploads/{upload_id}/complete")
async def upload_complete(gallery_id: int, upload_id: str):
    return await run_in_threadpool(_complete_upload, gallery_id, upload_id)
