"""Downloads — email-gated. Full-gallery ZIP is built async, keyed by content_rev."""

import hashlib
import logging
import mimetypes
import re
import shutil
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from .. import config, db, jobs, security, zip_cache
from ..http_cache import conditional_file
from ..redirects import redirect_local
from ..render import templates
from ..safe_path import path_within
from .gallery import get_live_gallery, is_expired

log = logging.getLogger("mise.public.downloads")
router = APIRouter(prefix="/g")


def _looks_like_email(value: str) -> bool:
    """One @, no whitespace, and a dotted domain. Linear in the length of the value.

    The previous ``[^@\\s]+\\.[^@\\s]+`` expression accepted the same set but
    backtracked quadratically: the class also matches ``.``, so a long near-miss
    tried every place to put the literal dot.
    """
    if not value or any(ch.isspace() for ch in value):
        return False
    local, sep, domain = value.partition("@")
    if not sep or not local or not domain or "@" in domain:
        return False
    # ``[^@\s]+\.[^@\s]+``: a dot counts when a character sits on both sides,
    # so a trailing dot (``a@b.c.``) still matches and ``a@b.`` does not.
    return "." in domain[1:-1]


# Server-minted subset-ZIP filenames (favorites / per-section). Only shape this
# regex accepts may be polled through zip_status, and it must also carry the
# caller's own gallery id — see zip_status.
_SUBSET_ZIP = re.compile(r"^g\d+-(?:fav|s\d+)-[0-9a-f]{8}\.zip$")


def _gate(request: Request, slug: str):
    g = get_live_gallery(slug)
    if is_expired(g):
        raise HTTPException(status_code=410)
    visitor = security.require_visitor(request, g["id"])
    return g, visitor


def _email_required(g) -> bool:
    """Galleries email-gate downloads; transfers (drops) don't — a transfer is a
    WeTransfer-style send, so the file grabs straight through."""
    return g["type"] != "drop"


def _require_zip_headroom() -> None:
    """Same pre-write disk floor as the upload handlers, checked before any
    route builds or queues a missing archive. A fresh visitor must not be able
    to force an unbounded ZIP onto a full disk. An archive already on disk
    still serves."""
    if shutil.disk_usage(config.DATA_DIR).free / 1e9 < config.MIN_FREE_GB:
        raise HTTPException(status_code=507, detail="low disk space — download refused")


def _store_zip(gallery_id: int, assets, out: Path) -> None:
    jobs.build_zip(out, jobs.zip_entries(gallery_id, assets))


def _queue_or_build(request: Request, g, assets, out: Path, prune: str):
    """Build a favorites/section bundle. Small ones stay inline — one click,
    one file, no wait screen, which is genuinely nicer for a handful of photos.
    Past config.ZIP_INLINE_MAX_* the same copy would stall the event loop for
    the whole gallery, so it goes to the queue and the client gets the SAME
    wait/poll page the full-gallery ZIP uses. Returns that page, or None once
    the file is on disk and the caller can serve it."""
    total_bytes = sum(a["bytes"] or 0 for a in assets)
    # The count ceiling is only a backstop for rows whose size we don't know:
    # with real byte counts the size ceiling already says everything, and a
    # client favouriting 30-60 frames off a delivery gallery is the ordinary
    # case, not an abusive one — sending that to the wait page would trade an
    # instant download for a spinner.
    unmetered = any(a["bytes"] is None for a in assets)
    if total_bytes <= config.ZIP_INLINE_MAX_BYTES and not (
        unmetered and len(assets) > config.ZIP_INLINE_MAX_ASSETS
    ):
        _store_zip(g["id"], assets, out)
        for old in config.ZIP_DIR.glob(prune):
            if old != out:
                old.unlink(missing_ok=True)
        return None
    pending = db.one(
        """SELECT 1 AS x FROM jobs WHERE kind='zip_subset'
                        AND status IN ('queued','running')
                        AND json_extract(payload,'$.name')=?""",
        (out.name,),
    )
    if not pending:
        jobs.enqueue(
            "zip_subset",
            {
                "gallery_id": g["id"],
                "name": out.name,
                "prune": prune,
                "asset_ids": [a["id"] for a in assets],
            },
        )
    return templates.TemplateResponse(
        request,
        "public/zip_wait.html",
        {
            "g": g,
            "status_url": f"/g/{g['slug']}/download/zip/status?name={out.name}",
            "download_url": request.url.path,
        },
    )


def _target(
    slug: str,
    asset_id: int | None,
    fav: int | None,
    section: int | None,
    web: int | None = None,
) -> str:
    if fav:
        return f"/g/{slug}/download/favorites"
    if section is not None:
        return f"/g/{slug}/download/section/{section}"
    if asset_id is not None:
        if web:
            return f"/g/{slug}/download/web/{asset_id}"
        return f"/g/{slug}/download/asset/{asset_id}"
    return f"/g/{slug}/download/zip"


@router.get("/{slug}/download", response_class=HTMLResponse)
def download_page(
    request: Request,
    slug: str,
    asset_id: int | None = None,
    fav: int | None = None,
    section: int | None = None,
    web: int | None = None,
):
    g, visitor = _gate(request, slug)
    if _email_required(g) and not visitor["email"]:
        return templates.TemplateResponse(
            request,
            "public/email_gate.html",
            {
                "g": g,
                "asset_id": asset_id,
                "fav": fav,
                "section": section,
                "web": web,
                "error": None,
            },
        )
    return redirect_local(_target(slug, asset_id, fav, section, web))


@router.post("/{slug}/email", response_class=HTMLResponse)
def capture_email(
    request: Request,
    slug: str,
    email: str = Form(...),
    asset_id: int | None = Form(None),
    fav: int | None = Form(None),
    section: int | None = Form(None),
    web: int | None = Form(None),
):
    g, visitor = _gate(request, slug)
    email = email.strip().lower()
    if not _looks_like_email(email):
        return templates.TemplateResponse(
            request,
            "public/email_gate.html",
            {
                "g": g,
                "asset_id": asset_id,
                "fav": fav,
                "section": section,
                "web": web,
                "error": "That doesn't look like an email.",
            },
            status_code=400,
        )
    db.run("UPDATE visitors SET email=? WHERE id=?", (email, visitor["id"]))
    log.info("email captured for gallery %s visitor %s", g["id"], visitor["id"])
    return redirect_local(_target(slug, asset_id, fav, section, web))


@router.get("/{slug}/download/asset/{asset_id}")
def download_asset(request: Request, slug: str, asset_id: int):
    """One original, as an attachment — the per-file save path.

    This is the route the lightbox Save button fetches on phones, where a
    multi-hundred-MB ZIP is exactly what iOS Safari handles worst. The real
    media type matters there: `application/octet-stream` made the shared blob
    a nameless "file" instead of an image the share sheet can put in Photos.
    Same gates and per-visitor download log as every sibling route; the 304
    path (http_cache) means a re-save of bytes the client already holds costs
    nothing — and logs nothing, because no file was delivered. A fully-fresh
    cache hit inside the 24h window is the same class (browser serves it, no
    server hit, no row) — the log counts deliveries, not saves. Any request
    that DOES reach the server re-runs every gate before the 304 branch.
    """
    g, visitor = _gate(request, slug)
    if _email_required(g) and not visitor["email"]:
        return redirect_local(f"/g/{slug}/download?asset_id={asset_id}")
    a = db.one(
        "SELECT * FROM assets WHERE id=? AND gallery_id=? AND status='ready'", (asset_id, g["id"])
    )
    if not a:
        raise HTTPException(status_code=404)
    path = config.MEDIA_DIR / str(g["id"]) / "original" / a["stored"]
    if not path.is_file():
        raise HTTPException(status_code=404)
    media_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    resp = conditional_file(request, path, media_type, filename=a["filename"])
    if resp.status_code != 304:
        db.run(
            "INSERT INTO downloads (gallery_id, visitor_id, asset_id) VALUES (?,?,?)",
            (g["id"], visitor["id"], asset_id),
        )
    return resp


@router.get("/{slug}/download/web/{asset_id}")
def download_web_video(request: Request, slug: str, asset_id: int):
    """Web-ready MP4 for a delivered video — the same transcoded H.264 the
    gallery streams, offered as a download so clients get a post-anywhere file
    without pulling the multi-GB camera original."""
    g, visitor = _gate(request, slug)
    if _email_required(g) and not visitor["email"]:
        return redirect_local(f"/g/{slug}/download?asset_id={asset_id}&web=1")
    a = db.one(
        "SELECT * FROM assets WHERE id=? AND gallery_id=? AND status='ready' AND kind='video'",
        (asset_id, g["id"]),
    )
    if not a:
        raise HTTPException(status_code=404)
    path = config.MEDIA_DIR / str(g["id"]) / "web" / f"{Path(a['stored']).stem}.mp4"
    if not path.is_file():
        raise HTTPException(status_code=404)
    db.run(
        "INSERT INTO downloads (gallery_id, visitor_id, asset_id) VALUES (?,?,?)",
        (g["id"], visitor["id"], asset_id),
    )
    return FileResponse(
        path, filename=f"{Path(a['filename']).stem}_web.mp4", media_type="video/mp4"
    )


@router.get("/{slug}/download/rendition/{rendition_id}")
def download_rendition(request: Request, slug: str, rendition_id: int):
    """A ready social-cut rendition (9:16 / 1:1) as an attachment. Same gates
    as every other download; the tile only links renditions once they're ready,
    so the email-gate redirect just returns the visitor to the gallery flow."""
    g, visitor = _gate(request, slug)
    r = db.one(
        """SELECT r.*, a.filename, a.id AS a_id FROM asset_renditions r
           JOIN assets a ON a.id = r.asset_id
           WHERE r.id=? AND a.gallery_id=? AND r.status='ready'""",
        (rendition_id, g["id"]),
    )
    if not r:
        raise HTTPException(status_code=404)
    if _email_required(g) and not visitor["email"]:
        return redirect_local(f"/g/{slug}/download?asset_id={r['a_id']}")
    path = config.MEDIA_DIR / str(g["id"]) / "renditions" / r["stored"]
    if not path.is_file():
        raise HTTPException(status_code=404)
    db.run(
        "INSERT INTO downloads (gallery_id, visitor_id, asset_id) VALUES (?,?,?)",
        (g["id"], visitor["id"], r["a_id"]),
    )
    return FileResponse(
        path,
        filename=f"{Path(r['filename']).stem}_{r['preset']}.mp4",
        media_type="video/mp4",
    )


@router.get("/{slug}/download/favorites")
def download_favorites(request: Request, slug: str):
    g, visitor = _gate(request, slug)
    # Match download_asset/download_zip: only email-gate when this gallery type
    # actually requires it. A drop (transfer) skips the gate, and the plain
    # `not email` check here made /download bounce to /download/favorites and
    # back forever (download_page doesn't gate a drop either).
    if _email_required(g) and not visitor["email"]:
        return redirect_local(f"/g/{slug}/download?fav=1")
    assets = db.all_(
        """SELECT a.* FROM favorites f JOIN assets a ON a.id=f.asset_id
                        WHERE f.visitor_id=? AND a.gallery_id=? AND a.status='ready'
                        ORDER BY a.id""",
        (visitor["id"], g["id"]),
    )
    if not assets:
        raise HTTPException(status_code=404, detail="no favorites yet")
    # Keyed by the fav-set hash (not the visitor) so identical favorites share
    # one file and stale cleanup bounds the gallery to a single favorites ZIP on
    # disk. Built inline while it's small, queued once it isn't (_queue_or_build).
    key = hashlib.sha256(",".join(str(a["id"]) for a in assets).encode()).hexdigest()[:8]
    out = config.ZIP_DIR / f"g{g['id']}-fav-{key}.zip"
    if not out.is_file():
        _require_zip_headroom()
        wait = _queue_or_build(request, g, assets, out, f"g{g['id']}-fav-*.zip")
        if wait is not None:
            return wait
    db.run(
        "INSERT INTO downloads (gallery_id, visitor_id, asset_id) VALUES (?,?,NULL)",
        (g["id"], visitor["id"]),
    )
    base = re.sub(r"[^A-Za-z0-9 _-]", "", g["title"]) or "gallery"
    return FileResponse(out, filename=f"{base}-favorites.zip", media_type="application/zip")


@router.get("/{slug}/download/section/{section_id}")
def download_section(request: Request, slug: str, section_id: int):
    g, visitor = _gate(request, slug)
    if _email_required(g) and not visitor["email"]:
        return redirect_local(f"/g/{slug}/download?section={section_id}")
    s = db.one("SELECT * FROM sections WHERE id=? AND gallery_id=?", (section_id, g["id"]))
    if not s:
        raise HTTPException(status_code=404)
    assets = db.all_(
        """SELECT * FROM assets WHERE gallery_id=? AND section_id=?
                        AND status='ready' ORDER BY position, id""",
        (g["id"], section_id),
    )
    if not assets:
        raise HTTPException(status_code=404, detail="section is empty")
    key = hashlib.sha256(",".join(str(a["id"]) for a in assets).encode()).hexdigest()[:8]
    out = path_within(config.ZIP_DIR, f"g{g['id']}-s{section_id}-{key}.zip")
    if not out.is_file():
        _require_zip_headroom()
        wait = _queue_or_build(request, g, assets, out, f"g{g['id']}-s{section_id}-*.zip")
        if wait is not None:
            return wait
    db.run(
        "INSERT INTO downloads (gallery_id, visitor_id, asset_id) VALUES (?,?,NULL)",
        (g["id"], visitor["id"]),
    )
    base = re.sub(r"[^A-Za-z0-9 _-]", "", f"{g['title']} {s['name']}") or "section"
    return FileResponse(out, filename=f"{base}.zip", media_type="application/zip")


@router.get("/{slug}/download/zip")
def download_zip(request: Request, slug: str):
    g, visitor = _gate(request, slug)
    if _email_required(g) and not visitor["email"]:
        return redirect_local(f"/g/{slug}/download")
    path = jobs.zip_path(g["id"], g["content_rev"])
    if path.is_file():
        # Refresh the archive's clock so ZIP_DIR eviction measures idleness
        # rather than age — a gallery a client keeps coming back to must not
        # age out from under them (app/zip_cache.py).
        zip_cache.touch(path)
        db.run(
            "INSERT INTO downloads (gallery_id, visitor_id, asset_id) VALUES (?,?,NULL)",
            (g["id"], visitor["id"]),
        )
        fname = f"{re.sub(r'[^A-Za-z0-9 _-]', '', g['title']) or 'gallery'}.zip"
        return FileResponse(path, filename=fname, media_type="application/zip")
    _require_zip_headroom()
    pending = db.one(
        """SELECT 1 AS x FROM jobs WHERE kind='zip_build'
                        AND status IN ('queued','running')
                        AND json_extract(payload,'$.gallery_id')=?
                        AND json_extract(payload,'$.rev')=?""",
        (g["id"], g["content_rev"]),
    )
    if not pending:
        jobs.enqueue("zip_build", {"gallery_id": g["id"], "rev": g["content_rev"]})
    return templates.TemplateResponse(
        request,
        "public/zip_wait.html",
        {
            "g": g,
            "status_url": f"/g/{slug}/download/zip/status",
            "download_url": f"/g/{slug}/download/zip",
        },
    )


@router.get("/{slug}/download/zip/status")
def zip_status(request: Request, slug: str, name: str | None = None):
    # Same gates as the sibling download routes — without them this was an
    # unauthenticated status oracle for any known slug.
    g, _ = _gate(request, slug)
    if name is not None:
        # A queued favorites/section bundle (_queue_or_build). The filename is
        # server-minted and namespaced by gallery id, so a visitor who cleared
        # the gate above can only ever poll THIS gallery's bundles — same
        # authorization as the full-gallery branch below, no new surface.
        if not (_SUBSET_ZIP.match(name) and name.startswith(f"g{g['id']}-")):
            raise HTTPException(status_code=404)
        if path_within(config.ZIP_DIR, name).is_file():
            return {"ready": True, "failed": False}
        # Only report a failure that nothing is superseding. A subset bundle is
        # named by a content hash of the favourite/section set, so for a stable
        # set the name never changes and one exhausted build would otherwise
        # paint the error screen on every later attempt, forever — even while a
        # fresh job for the same name is queued and running fine.
        failed = db.one(
            """SELECT 1 AS x FROM jobs WHERE kind='zip_subset' AND status='failed'
                            AND json_extract(payload,'$.name')=?
                            AND NOT EXISTS (
                                SELECT 1 FROM jobs live
                                 WHERE live.kind='zip_subset'
                                   AND live.status IN ('queued','running')
                                   AND json_extract(live.payload,'$.name')=?)""",
            (name, name),
        )
        return {"ready": False, "failed": bool(failed)}
    if jobs.zip_path(g["id"], g["content_rev"]).is_file():
        return {"ready": True, "failed": False}
    # Surface a build that exhausted its retries so the wait page can stop
    # spinning and offer a retry instead of polling forever.
    failed = db.one(
        """SELECT 1 AS x FROM jobs WHERE kind='zip_build' AND status='failed'
                        AND json_extract(payload,'$.gallery_id')=?
                        AND json_extract(payload,'$.rev')=?""",
        (g["id"], g["content_rev"]),
    )
    return {"ready": False, "failed": bool(failed)}
