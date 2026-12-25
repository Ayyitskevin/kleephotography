import datetime as dt
import logging

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .. import audit, config, db, features, intake, jobs, reopen_notify, security
from ..gallery_comments import cascade_status, resolve_comment_parent, video_comment_thread
from ..redirects import redirect_local
from ..render import templates
from ..validation import valid_email

log = logging.getLogger("mise.public.gallery")
router = APIRouter(prefix="/g")


def get_live_gallery(slug: str) -> "db.sqlite3.Row":
    g = db.one("SELECT * FROM galleries WHERE slug=?", (slug,))
    if not g or not g["published"]:
        raise HTTPException(status_code=404)
    return g


def is_expired(g) -> bool:
    return bool(g["expires_at"]) and g["expires_at"] < dt.date.today().isoformat()


def _proof_status(sections, section_picks: dict[int, int]) -> dict | None:
    """Derive client-visible proofing closure from the configured section targets."""
    targets = [s for s in sections if s["proof_target"]]
    if not targets:
        return None
    target = sum(s["proof_target"] for s in targets)
    picked = sum(min(section_picks.get(s["id"], 0), s["proof_target"]) for s in targets)
    return {
        "complete": all(section_picks.get(s["id"], 0) >= s["proof_target"] for s in targets),
        "picked": picked,
        "target": target,
        "remaining": target - picked,
    }


def _proof_status_for_visitor(gallery_id: int, visitor_id: int) -> dict | None:
    sections = db.all_(
        """SELECT s.id, s.proof_target, COUNT(f.asset_id) AS picks
           FROM sections s
           LEFT JOIN assets a ON a.section_id=s.id
           LEFT JOIN favorites f ON f.asset_id=a.id AND f.visitor_id=?
           WHERE s.gallery_id=? AND s.proof_target>0
           GROUP BY s.id, s.proof_target""",
        (visitor_id, gallery_id),
    )
    return _proof_status(sections, {s["id"]: s["picks"] for s in sections})


@router.get("/{slug}", response_class=HTMLResponse)
def view(request: Request, slug: str):
    g = get_live_gallery(slug)
    if is_expired(g):
        return templates.TemplateResponse(request, "public/expired.html", {"g": g}, status_code=410)
    if g["type"] == "drop":
        return _view_drop(request, g)
    visitor = security.get_visitor(request, g["id"])
    if not visitor:
        return templates.TemplateResponse(request, "public/pin.html", {"g": g, "error": None})
    sections = db.all_("SELECT * FROM sections WHERE gallery_id=? ORDER BY position", (g["id"],))
    assets = db.all_(
        """SELECT * FROM assets WHERE gallery_id=? AND status='ready'
                        ORDER BY section_id, position, id""",
        (g["id"],),
    )
    # Insertion order IS the pick order — the premiere numbers circled takes.
    fav_rows = db.all_(
        "SELECT asset_id FROM favorites WHERE visitor_id=? ORDER BY created_at, rowid",
        (visitor["id"],),
    )
    favs = {r["asset_id"] for r in fav_rows}
    fav_order = {r["asset_id"]: i + 1 for i, r in enumerate(fav_rows)}
    # Ready social-cut renditions per video asset -> extra download actions on
    # the tile (9:16 / 1:1). Pending rows surface as self-updating REC tiles on
    # the reel row (hx-get polling below); failed rows stay admin-only.
    renditions: dict[int, list] = {}
    renditions_pending: dict[int, list] = {}
    for r in db.all_(
        """SELECT r.* FROM asset_renditions r JOIN assets a ON a.id = r.asset_id
           WHERE a.gallery_id=? AND r.status IN ('ready','pending') ORDER BY r.preset""",
        (g["id"],),
    ):
        bucket = renditions if r["status"] == "ready" else renditions_pending
        bucket.setdefault(r["asset_id"], []).append(r)
    # this visitor's selection count per proofing section, for the progress label
    section_picks = {
        s["id"]: sum(1 for a in assets if a["section_id"] == s["id"] and a["id"] in favs)
        for s in sections
    }
    by_section: dict = {s["id"]: [] for s in sections}
    unsectioned = []
    for a in assets:
        if a["section_id"] in by_section:
            by_section[a["section_id"]].append(a)
        else:
            unsectioned.append(a)
    # Premiere on second visit (Screening Room): the full title-card ceremony
    # plays once per browser; after that a seen-cookie compresses it to a
    # "welcome back" strip so returning clients land straight in their frames.
    # Display-only — the cookie is set only after PIN admission, scoped to this
    # gallery's path, and nothing server-side ever depends on it.
    seen_cookie = f"sr_seen_g{g['id']}"
    resp = templates.TemplateResponse(
        request,
        "public/gallery.html",
        {
            "g": g,
            "sections": sections,
            "by_section": by_section,
            "unsectioned": unsectioned,
            "assets": assets,
            "favs": favs,
            "fav_order": fav_order,
            "renditions": renditions,
            "renditions_pending": renditions_pending,
            "section_picks": section_picks,
            "proof_status": _proof_status(sections, section_picks),
            "visitor": visitor,
            "total_bytes": sum(a["bytes"] or 0 for a in assets),
            "first_visit": seen_cookie not in request.cookies,
        },
    )
    # Only mark the premiere seen while the ceremony actually renders — with
    # the kill switch off nothing played, so nothing is burned; secure rides
    # the same COOKIE_SECURE policy as every other cookie in the app.
    if features.screening_room():
        resp.set_cookie(
            seen_cookie,
            "1",
            max_age=60 * 60 * 24 * 180,
            path=f"/g/{slug}",
            httponly=True,
            samesite="lax",
            secure=config.COOKIE_SECURE,
        )
    return resp


def _view_drop(request: Request, g):
    """WeTransfer-style transfer page. When require_pin=0 (link-only) we mint a
    visitor on first view so the existing email-free download + tracking still
    work; when require_pin=1 the normal PIN gate applies."""
    visitor = security.get_visitor(request, g["id"])
    new_cookie = None
    if not visitor:
        if g["require_pin"]:
            return templates.TemplateResponse(request, "public/pin.html", {"g": g, "error": None})
        vid, new_cookie = security.create_visitor(g["id"])
        visitor = {"id": vid}
    assets = db.all_(
        """SELECT * FROM assets WHERE gallery_id=? AND status='ready'
                        ORDER BY position, id""",
        (g["id"],),
    )
    resp = templates.TemplateResponse(
        request, "public/drop.html", {"g": g, "assets": assets, "visitor": visitor}
    )
    if new_cookie:
        security.set_session_cookie(resp, security.visitor_cookie_name(g["id"]), new_cookie)
    return resp


@router.post("/{slug}/pin")
def check_pin(request: Request, slug: str, pin: str = Form(...)):
    g = get_live_gallery(slug)
    if is_expired(g):
        raise HTTPException(status_code=410)
    ip = security.client_ip(request)
    if security.pin_locked(ip, g["id"]):
        return templates.TemplateResponse(
            request,
            "public/pin.html",
            {"g": g, "error": f"Too many tries — wait {config.PIN_LOCKOUT_MIN} minutes."},
            status_code=429,
        )
    if not security.pin_matches(pin, g["pin"]):
        security.pin_fail(ip, g["id"])
        return templates.TemplateResponse(
            request, "public/pin.html", {"g": g, "error": "Wrong PIN."}, status_code=401
        )
    security.pin_clear(ip, g["id"])
    _, cookie_val = security.create_visitor(g["id"])
    resp = redirect_local(f"/g/{slug}")
    security.set_session_cookie(resp, security.visitor_cookie_name(g["id"]), cookie_val)
    return resp


def _fav_span(asset_id: int, *, circled: bool, count: int | None = None) -> str:
    """Take marker swapped into the tile after a favorite toggle.

    Same classes and circle entity as the span in gallery.html. The id is
    written by the Jinja environment (autoescape on), not an f-string, so it
    cannot break out of the attribute.
    """
    return (
        templates.env.get_template("public/_fav_span.html")
        .render(asset_id=asset_id, circled=circled, count=count)
        .strip()
    )


def _takes_oob(visitor_id: int, gallery_id: int, renumber_from: int | None = None) -> str:
    """OOB fragments after a fav/unfav.

    Adding a take appends it, so earlier numbers stay put and only the export
    rail updates. Removing a take shifts every later number, and only those
    tiles are rewritten. The toggled tile itself is the primary fragment.
    """
    rows = db.all_(
        "SELECT asset_id FROM favorites WHERE visitor_id=? ORDER BY created_at, rowid",
        (visitor_id,),
    )
    out = []
    if renumber_from is not None:
        for i, r in enumerate(rows):
            if i < renumber_from:
                continue
            out.append(
                f'<span id="take-{r["asset_id"]}" hx-swap-oob="outerHTML" '
                f'class="fav-btn faved sr-take is-circled">{i + 1}</span>'
            )
    n = len(rows)
    label = f"{n} take{'s' if n != 1 else ''} circled" if n else "no takes circled yet"
    out.append(f'<span id="sr-export-count" hx-swap-oob="innerHTML">{label}</span>')
    total = db.one(
        "SELECT COUNT(*) AS n FROM assets WHERE gallery_id=? AND status='ready'", (gallery_id,)
    )["n"]
    out.append(
        f'<span class="gal2-progress" id="sr-picked-line" hx-swap-oob="innerHTML">'
        f"{n} of {total} picked</span>"
    )
    return "".join(out)


def _progress_oob(g, section_id: int | None, visitor_id: int) -> str:
    """OOB-swap fragment for the section heading's progress label, returned
    alongside the heart so it updates inline after every fav/unfav."""
    if section_id is None:
        return ""
    s = db.one("SELECT proof_target FROM sections WHERE id=?", (section_id,))
    if not s or not s["proof_target"]:
        return ""
    picks = db.one(
        """SELECT COUNT(*) AS n FROM favorites f JOIN assets a ON a.id=f.asset_id
                      WHERE f.visitor_id=? AND a.section_id=?""",
        (visitor_id, section_id),
    )["n"]
    cls = "ok" if picks >= s["proof_target"] else "muted"
    progress = (
        f'<span id="proof-{section_id}" class="proof-progress {cls}" '
        f'hx-swap-oob="outerHTML">{picks} of {s["proof_target"]} picked</span>'
    )
    proof_status = _proof_status_for_visitor(g["id"], visitor_id)
    status = templates.env.get_template("public/_proof_status.html").render(
        g=g, proof_status=proof_status, proof_oob=True
    )
    return progress + status


@router.post("/{slug}/prints", response_class=HTMLResponse)
def request_prints(
    request: Request,
    slug: str,
    email: str = Form(""),
    note: str = Form(""),
    website: str = Form(""),
):
    """Prints, phase one (revenue roadmap 6): the ask, not the store.

    Working photographers are unanimous that digital-only leaves money on the
    table, but a print STORE (lab APIs, carts, fulfilment) is a big bet on
    unproven demand. This is the cheap experiment that decides it: a request
    from inside the gallery becomes an inquiry Kevin quotes by hand. If these
    convert, the store earns its spec; if they don't, a week was risked, not a
    quarter.

    PIN-gated like every gallery action; the visitor's gate email is reused so
    most clients never retype anything.
    """
    g = get_live_gallery(slug)
    if is_expired(g):
        raise HTTPException(status_code=410)
    visitor = security.require_visitor(request, g["id"])
    if website.strip():  # honeypot
        return redirect_local(f"/g/{slug}?prints=1")
    ip = security.client_ip(request)
    if security.inquiry_throttled(ip, security.INQUIRY_BUCKET_FORM):
        raise HTTPException(status_code=429, detail="too many requests — try again shortly")
    email = (email or visitor["email"] or "").strip().lower()
    if not valid_email(email):
        raise HTTPException(status_code=400, detail="an email is needed for the quote")
    # Count the REQUESTER's favourites, not the gallery's. A visitor row is
    # minted per device (every PIN success), so `f.visitor_id=?` alone would
    # miss the phone picks behind a laptop request — the gate email is the only
    # cross-device identity. Match it, plus the device making this request
    # (whose fresh row may carry no email yet); DISTINCT so a photo circled on
    # two devices counts once. Picks from a device that never left an email are
    # unattributable, so the gallery-wide total rides along whenever it differs.
    favs = db.one(
        "SELECT COUNT(DISTINCT f.asset_id) AS n FROM favorites f "
        "JOIN visitors v ON v.id=f.visitor_id "
        "WHERE v.gallery_id=? AND (v.id=? OR v.email=?)",
        (g["id"], visitor["id"], email),
    )["n"]
    total = db.one(
        "SELECT COUNT(DISTINCT f.asset_id) AS n FROM favorites f "
        "JOIN assets a ON a.id=f.asset_id WHERE a.gallery_id=?",
        (g["id"],),
    )["n"]
    note = note.strip()[:1000]
    plural = "s" if favs != 1 else ""
    lines = [
        f'Print request from gallery "{g["title"]}" — {favs} favorite{plural} circled by {email}.'
    ]
    if total != favs:
        lines.append(
            f"Gallery-wide: {total} favorite{'s' if total != 1 else ''} circled "
            "across all visitors."
        )
    if note:
        lines.append(f"Their note: {note}")
    lines.append(f"Gallery: {config.BASE_URL}/g/{g['slug']}")
    lines.append(f"Admin: {config.BASE_URL}/admin/galleries/{g['id']}")
    message = "\n\n".join(lines)
    with db.tx() as con:
        iid, job_ids = intake.record(
            con,
            {
                "name": g["client_name"] or "Gallery client",
                "email": email,
                "message": message,
                "kind": "prints",
                "service": g["title"],
            },
        )
    jobs.dispatch(job_ids)
    security.inquiry_record(ip, security.INQUIRY_BUCKET_FORM)
    log.info("print request for gallery %s (inquiry %s)", g["id"], iid)
    return redirect_local(f"/g/{slug}?prints=1")


@router.post("/{slug}/reactivate", response_class=HTMLResponse)
def request_reactivation(
    request: Request,
    slug: str,
    email: str = Form(...),
    note: str = Form(""),
    website: str = Form(""),
):
    """Reactivation (revenue roadmap 7): the expired page stops being a dead end.

    Returning clients are usually returning to SPEND — a print, a re-download,
    a share with family — and the old page's answer was a mailto link. This
    works ONLY on an expired gallery (a live one 404s the route): expiry gates
    the PIN page itself, so this form is necessarily open — hence the honeypot,
    the throttle, and a required email rather than a free ride.

    Kevin restores by extending the expiry date on the admin gallery page —
    which also re-arms the expiry reminder (see admin.galleries).
    """
    g = get_live_gallery(slug)
    if not is_expired(g):
        raise HTTPException(status_code=404)
    done_ctx = {"g": g, "sent": True}
    if website.strip():  # honeypot — pretend success
        return templates.TemplateResponse(request, "public/expired.html", done_ctx)
    ip = security.client_ip(request)
    if security.inquiry_throttled(ip, security.INQUIRY_BUCKET_FORM):
        return templates.TemplateResponse(
            request,
            "public/expired.html",
            {"g": g, "error": "A few requests came through just now — try again shortly."},
            status_code=429,
        )
    email = email.strip().lower()
    if not valid_email(email):
        return templates.TemplateResponse(
            request,
            "public/expired.html",
            {"g": g, "error": "Please enter the email you'd like the gallery sent to."},
            status_code=400,
        )
    note = note.strip()[:1000]
    lines = [f'Reactivation request for expired gallery "{g["title"]}".']
    if note:
        lines.append(f"Their note: {note}")
    lines.append(
        f"Restore it by extending the expiry date: {config.BASE_URL}/admin/galleries/{g['id']}"
    )
    message = "\n\n".join(lines)
    with db.tx() as con:
        iid, job_ids = intake.record(
            con,
            {
                "name": g["client_name"] or "Past client",
                "email": email,
                "message": message,
                "kind": "reactivation",
                "service": g["title"],
            },
        )
    jobs.dispatch(job_ids)
    security.inquiry_record(ip, security.INQUIRY_BUCKET_FORM)
    log.info("reactivation request for gallery %s (inquiry %s)", g["id"], iid)
    return templates.TemplateResponse(request, "public/expired.html", done_ctx)


@router.post("/{slug}/fav/{asset_id}", response_class=HTMLResponse)
def toggle_fav(request: Request, slug: str, asset_id: int):
    g = get_live_gallery(slug)
    # Once a gallery expires it 410s everywhere else; without this a visitor
    # holding a live cookie could keep changing their proofing picks after the
    # selection window closed. The gallery.html htmx:responseError handler turns
    # this 410 into a reload to the expired page.
    if is_expired(g):
        raise HTTPException(status_code=410)
    visitor = security.require_visitor(request, g["id"])
    a = db.one(
        """SELECT a.id, a.kind, a.status, a.section_id, s.proof_target
                  FROM assets a LEFT JOIN sections s ON s.id=a.section_id
                  WHERE a.id=? AND a.gallery_id=?""",
        (asset_id, g["id"]),
    )
    if not a:
        raise HTTPException(status_code=404)
    existing = db.one(
        "SELECT 1 AS x FROM favorites WHERE visitor_id=? AND asset_id=?", (visitor["id"], asset_id)
    )
    if existing:
        prior = db.all_(
            "SELECT asset_id FROM favorites WHERE visitor_id=? ORDER BY created_at, rowid",
            (visitor["id"],),
        )
        removed_at = next(i for i, r in enumerate(prior) if r["asset_id"] == asset_id)
        db.run("DELETE FROM favorites WHERE visitor_id=? AND asset_id=?", (visitor["id"], asset_id))
        oob = _progress_oob(g, a["section_id"], visitor["id"])
        return Response(
            _fav_span(asset_id, circled=False)
            + _takes_oob(visitor["id"], g["id"], renumber_from=removed_at)
            + oob
        )
    # Proofing cap: refuse the fav if the visitor already hit the section's target.
    if a["proof_target"]:
        picks = db.one(
            """SELECT COUNT(*) AS n FROM favorites f
                          JOIN assets x ON x.id=f.asset_id
                          WHERE f.visitor_id=? AND x.section_id=?""",
            (visitor["id"], a["section_id"]),
        )["n"]
        if picks >= a["proof_target"]:
            return Response(
                _fav_span(asset_id, circled=False),
                status_code=409,
                headers={"HX-Trigger": f'{{"proof-cap":{{"target":{a["proof_target"]}}}}}'},
            )
    db.run("INSERT INTO favorites (visitor_id, asset_id) VALUES (?,?)", (visitor["id"], asset_id))
    if a["kind"] == "photo" and a["status"] == "ready":
        jobs.enqueue("social_crops", {"asset_id": asset_id})
    n = db.one("SELECT COUNT(*) AS n FROM favorites WHERE visitor_id=?", (visitor["id"],))["n"]
    oob = _progress_oob(g, a["section_id"], visitor["id"])
    return Response(
        _fav_span(asset_id, circled=True, count=n) + _takes_oob(visitor["id"], g["id"]) + oob
    )


@router.get("/{slug}/rendition-tile/{rendition_id}", response_class=HTMLResponse)
def rendition_tile(request: Request, slug: str, rendition_id: int):
    """Self-updating REC tile on the premiere's reel row: polled via hx-get
    every 8s while a social cut renders, swapping to the download chip when the
    encode lands (same pattern as the ZIP wait). Script-free fragment; same
    visitor + expiry gates as the favorite toggle."""
    g = get_live_gallery(slug)
    if is_expired(g):
        raise HTTPException(status_code=410)
    security.require_visitor(request, g["id"])
    r = db.one(
        """SELECT r.* FROM asset_renditions r JOIN assets a ON a.id = r.asset_id
           WHERE r.id=? AND a.gallery_id=?""",
        (rendition_id, g["id"]),
    )
    if not r:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request, "public/_rec_tile.html", {"g": g, "r": r, "preset": r["preset"].replace("x", ":")}
    )


# ── Timecoded review comments on video deliverables (Domain C slice 3) ───────


def _maybe_reopen_on_reply(con, reply_id: int):
    """A client reply resurfaces a thread the studio already resolved (transitions
    are admin-only, so a reply is the client's only recourse against an early
    resolve). Walk parent links up to the thread root; if that root is visible and
    currently resolved, cascade the whole thread back to open. The reopen is a
    machine-caused status change → a system-attributed audit row records the
    triggering reply, keeping 'every status change is traceable' intact.

    Returns a notify payload dict on an actual reopen (so the caller can push a
    best-effort studio alert AFTER the tx commits), else None when nothing changed."""
    root = con.execute(
        """WITH RECURSIVE up(id, parent_id) AS (
             SELECT id, parent_id FROM video_comments WHERE id=?
             UNION ALL
             SELECT vc.id, vc.parent_id FROM video_comments vc JOIN up ON vc.id=up.parent_id)
           SELECT vc.id, vc.asset_id, vc.status, vc.deleted_at
           FROM video_comments vc JOIN up ON vc.id=up.id
           WHERE up.parent_id IS NULL""",
        (reply_id,),
    ).fetchone()
    if not root or root["deleted_at"] is not None:
        return None
    if (root["status"] or "open") != "resolved":
        return None
    cascade_status(con, root["id"], "open")
    audit.log(
        con,
        "video_comment",
        root["id"],
        "open",
        diff={
            "asset_id": root["asset_id"],
            "from": "resolved",
            "to": "open",
            "cause_reply_id": reply_id,
        },
        actor="system",
    )
    return {"root_id": root["id"], "asset_id": root["asset_id"], "cause_reply_id": reply_id}


def _live_commentable_asset(request: Request, slug: str, asset_id: int):
    """Shared gate for the client comment routes: live + unexpired gallery,
    valid visitor cookie, and a ready photo or video asset in that gallery.

    Photos were excluded only by this WHERE clause — `video_comments` never had
    a kind constraint (migrations/026), the thread/resolve/reply/reopen machinery
    is kind-agnostic, and for a studio whose deliverable is usually stills, "the
    client can annotate the film but not the frames" was the wrong way round.
    Returns the asset kind so the caller can decide what a timecode means.
    """
    g = get_live_gallery(slug)
    if is_expired(g):
        raise HTTPException(status_code=410)
    visitor = security.require_visitor(request, g["id"])
    a = db.one(
        """SELECT kind FROM assets
           WHERE id=? AND gallery_id=? AND kind IN ('photo','video') AND status='ready'""",
        (asset_id, g["id"]),
    )
    if not a:
        raise HTTPException(status_code=404)
    return g, visitor, a["kind"]


@router.get("/{slug}/comments/{asset_id}")
def list_comments(request: Request, slug: str, asset_id: int):
    _live_commentable_asset(request, slug, asset_id)
    return JSONResponse(video_comment_thread(asset_id))


@router.post("/{slug}/comments/{asset_id}")
def add_comment(
    request: Request,
    slug: str,
    asset_id: int,
    body: str = Form(...),
    timecode: float = Form(0.0),
    parent_id: str = Form(""),
):
    g, visitor, kind = _live_commentable_asset(request, slug, asset_id)
    body = body.strip()
    if not body:
        raise HTTPException(status_code=400, detail="comment body required")
    parent, inherited = resolve_comment_parent(asset_id, parent_id)
    # A still has no playhead, so its notes are pinned at 0 whatever the form
    # sent — the column stays NOT NULL and the ordering index still applies.
    if kind == "photo":
        tc = 0.0
    else:
        tc = inherited if parent is not None else max(0.0, timecode)
    reopened = None
    with db.tx() as con:
        cur = con.execute(
            """INSERT INTO video_comments
               (asset_id, gallery_id, parent_id, visitor_id, author_role, timecode, body)
               VALUES (?,?,?,?,?,?,?)""",
            (asset_id, g["id"], parent, visitor["id"], "client", tc, body),
        )
        # New activity reopens a resolved thread; a fresh top-level comment is its
        # own new (open) thread, so only replies can resurface anything.
        if parent is not None:
            reopened = _maybe_reopen_on_reply(con, cur.lastrowid)
    # The reopen + its audit row are now durably committed. The studio push rides
    # on top: best-effort, fired AFTER commit so a slow/down Odysseus can never roll
    # back or block the client's comment. notify_reopen never raises, but belt-and-
    # suspenders the call too — nothing here may surface to the client.
    if reopened is not None:
        try:
            reopen_notify.notify_reopen(
                {"gallery_slug": g["slug"], "gallery_title": g["title"], **reopened}
            )
        except Exception:
            log.exception("reopen notify dispatch failed (non-fatal)")
    return JSONResponse(video_comment_thread(asset_id))
