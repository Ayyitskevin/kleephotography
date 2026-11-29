import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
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


def _read_meta(upload_id: str, gallery_id: int) -> tuple[dict, Path, Path]:
    part, meta_path = _staged_paths(upload_id)
    if not meta_path.is_file():
        raise HTTPException(status_code=404, detail="unknown upload")
    meta = json.loads(meta_path.read_text())
    if meta["gallery_id"] != gallery_id:
        raise HTTPException(status_code=404, detail="unknown upload")
    return meta, part, meta_path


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


def _init_upload(gallery_id: int, section_id, filename: str, size) -> dict:
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise HTTPException(status_code=400, detail="bad size")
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
    part.write_bytes(b"")
    meta_path.write_text(json.dumps(meta))
    return {"upload_id": upload_id, "chunk_bytes": CHUNK_BYTES}


def _append_chunk(gallery_id: int, upload_id: str, offset: int, data: bytes) -> dict:
    """Append one chunk, or accept an exact replay of the bytes already stored.

    A lost response makes the client send the same offset again. When those
    bytes are already the tail of the staged file, the retry changes nothing.
    Any other offset is refused.
    """
    if offset < 0:
        raise HTTPException(status_code=409, detail="offset mismatch")
    if len(data) > CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="chunk too large")
    meta, part, _meta_path = _read_meta(upload_id, gallery_id)
    have = part.stat().st_size
    if offset == have:
        if have + len(data) > meta["size"]:
            raise HTTPException(status_code=409, detail="offset mismatch")
        if _free_gb() < config.MIN_FREE_GB:
            raise HTTPException(status_code=507, detail="low disk space — upload refused")
        with part.open("ab") as out:
            out.write(data)
        return {"received": have + len(data)}
    if offset < have and offset + len(data) == have:
        with part.open("rb") as inp:
            inp.seek(offset)
            if inp.read(len(data)) == data:
                return {"received": have}
    raise HTTPException(status_code=409, detail="offset mismatch")


def _complete_upload(gallery_id: int, upload_id: str) -> dict:
    meta, part, meta_path = _read_meta(upload_id, gallery_id)
    if part.stat().st_size != meta["size"]:
        raise HTTPException(status_code=409, detail="incomplete upload")
    if _free_gb() < config.MIN_FREE_GB:
        raise HTTPException(status_code=507, detail="low disk space — upload refused")
    _base = config.MEDIA_DIR / str(gallery_id)
    for sub in ("original", "web", "thumb"):
        (_base / sub).mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{meta['ext']}"
    original = _base / "original" / stored
    shutil.copyfile(part, original)
    result = _commit_uploads(
        gallery_id,
        meta["section_id"],
        [(meta["kind"], meta["filename"], stored, meta["size"])],
        [original],
        [],
    )
    part.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)
    return result


def sweep() -> int:
    """Delete staged uploads whose newest part is older than 24 hours."""
    root = config.DATA_DIR / "tmp_uploads"
    if not root.is_dir():
        return 0
    cutoff = time.time() - _STALE_SECONDS
    groups: dict[str, list[Path]] = {}
    for path in root.iterdir():
        if path.suffix not in {".part", ".json"}:
            continue
        groups.setdefault(path.name.split(".", 1)[0], []).append(path)
    removed = 0
    for paths in groups.values():
        newest = max(path.stat().st_mtime for path in paths)
        if newest >= cutoff:
            continue
        for path in paths:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


@router.post("/galleries/{gallery_id}/uploads/init")
async def upload_init(gallery_id: int, request: Request):
    try:
        body = await request.json()
    except Exception:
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


@router.put("/galleries/{gallery_id}/uploads/{upload_id}")
async def upload_chunk(gallery_id: int, upload_id: str, request: Request, offset: int = 0):
    length = request.headers.get("content-length")
    if length:
        try:
            declared = int(length)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad content-length")
        if declared > CHUNK_BYTES:
            raise HTTPException(status_code=413, detail="chunk too large")
    data = await request.body()
    if len(data) > CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="chunk too large")
    return await run_in_threadpool(_append_chunk, gallery_id, upload_id, offset, data)


@router.post("/galleries/{gallery_id}/uploads/{upload_id}/complete")
async def upload_complete(gallery_id: int, upload_id: str):
    return await run_in_threadpool(_complete_upload, gallery_id, upload_id)
