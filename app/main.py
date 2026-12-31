"""
Mise — self-hosted F&B photography delivery · FastAPI + HTMX · port 8400

  uvicorn app.main:app --host 127.0.0.1 --port 8400
"""

import asyncio
import logging
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from urllib.parse import quote_from_bytes, urlsplit

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import (
    alerts,
    config,
    csrf,
    db,
    features,
    jobs,
    ops_monitor,
    ratelimit,
    scheduler,
    security,
    service_api,
)
from .admin import (
    activity,
    audit,
    auth,
    content,
    contracts,
    doc_templates,
    email_templates,
    emails,
    financials,
    forms,
    galleries,
    gallery_sections,
    inbox,
    invoices,
    licenses,
    portals,
    presets,
    press,
    proposals,
    prospect_board,
    prospect_drafts,
    prospect_followups,
    prospect_handoffs,
    prospect_notes,
    prospect_preferences,
    prospects,
    recurring,
    reference,
    reports,
    search,
    settings,
    share,
    shotlist,
    studio,
    studio_brand,
    tasks,
    uploads,
)
from .admin import announcements as admin_announcements
from .admin import scheduling as admin_scheduling
from .public import (
    docs,
    downloads,
    gallery,
    media,
    pay,
    portal,
    site,
    sms_webhook,
    unsubscribe,
    workspace,
)
from .public import forms as public_forms
from .public import scheduling as public_scheduling
from .render import ROOT, templates

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("mise.app")


def _require_secret_key() -> None:
    """Refuse to boot without a signing key.

    An empty MISE_SECRET_KEY used to surface as a RuntimeError 500 on the first
    cookie operation (app/security.py): the process came up looking healthy and
    broke on the first real visitor. Fail here instead, before anything serves.

    MISE_ADMIN_PASSWORD deliberately stays a runtime check — empty already fails
    CLOSED in security.check_admin_password (every login rejected), which is a
    legitimate posture for an admin-less deployment, not a reason to refuse boot.
    """
    if not config.SECRET_KEY:
        raise RuntimeError(
            "MISE_SECRET_KEY is not set — refusing to start. Set it in the .env the "
            "service loads (MISE_ENV_FILE, default /opt/mise/.env; see .env.example) "
            "or export it in the environment before uvicorn."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _require_secret_key()
    db.migrate()
    jobs.start()
    scheduler.start()
    log.info("Mise up on :%s · data=%s", config.PORT, config.DATA_DIR)
    yield
    scheduler.stop()
    jobs.stop()


app = FastAPI(
    title="Mise",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


# script-src carries NO 'unsafe-inline': every on*-attribute moved to
# data-attributes handled by /static/behaviors.js, and the few genuinely inline
# <script> blocks (pre-paint theme, page-local widgets with Jinja data) carry a
# per-request nonce — so injected markup can't execute script even if it slips
# past autoescaping. style-src keeps 'unsafe-inline': inline style= attributes
# are pervasive (progress widths, board colors), style injection is a far
# weaker vector than script, and removing it buys little for a large diff.
# Plausible is the only off-origin asset, and only when analytics is enabled.
def build_csp_policy() -> str:
    """The comment above said Plausible was allowed "only when analytics is
    enabled"; the policy allowed it unconditionally. A host with analytics off
    still handed injected script a permitted off-origin destination to execute
    from and exfiltrate to — a standing hole for a feature that was not even
    running. The allowance now follows the flag that actually turns it on."""
    plausible = " https://plausible.io" if config.PLAUSIBLE_DOMAIN else ""
    # Chromium applies form-action to the redirect after a form post too, so a Pay
    # button that posts here and is sent on to Stripe needs Stripe's host listed.
    checkout = " https://checkout.stripe.com" if features.stripe_enabled() else ""
    return "; ".join(
        (
            "default-src 'self'",
            "base-uri 'self'",
            "object-src 'none'",
            "frame-ancestors 'none'",
            "frame-src 'none'",
            "form-action 'self'" + checkout,
            "img-src 'self' data: blob:",
            "media-src 'self'",
            "font-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "script-src 'self' 'nonce-{nonce}'" + plausible,
            "connect-src 'self'" + plausible,
        )
    )


# Computed once: PLAUSIBLE_DOMAIN is read from the environment at boot and does
# not change while the process lives, and this header is set on every response.
CSP_POLICY = build_csp_policy()

# Browser features the site never uses, switched off outright so injected or
# third-party script can't quietly reach them. fullscreen / picture-in-picture /
# autoplay stay at their defaults — the gallery lightbox and reels rely on the
# native <video> controls, which need them.
PERMISSIONS_POLICY = ", ".join(
    (
        "camera=()",
        "microphone=()",
        "geolocation=()",
        "payment=()",  # Stripe runs on stripe.com via redirect, never on-origin
        "usb=()",
        "browsing-topics=()",
    )
)


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    blocked = ratelimit.check(request, request.url.path)
    if blocked is not None:
        return blocked
    return await call_next(request)


@app.middleware("http")
async def csrf_guard(request: Request, call_next):
    blocked = csrf.check(request)
    if blocked is not None:
        return blocked
    return await call_next(request)


_ORIGIN_BYPASS_PATHS = ("/healthz", "/api/")
_DEFAULT_ORIGIN_PORTS = {"http": 80, "https": 443}
_CANONICAL_REDIRECT_METHODS = frozenset({"GET", "HEAD"})
_LOCATION_PATH_SAFE = "/%:@!$&'()*+,;=-._~"
_LOCATION_QUERY_SAFE = "%:/?@!$&'()*+,;=-._~"


def _origin_key(scheme: str, hostname: str | None, port: int | None) -> tuple[str, str, int | None]:
    normalized_scheme = scheme.lower()
    return (
        normalized_scheme,
        (hostname or "").lower(),
        port if port is not None else _DEFAULT_ORIGIN_PORTS.get(normalized_scheme),
    )


def _request_origin(request: Request) -> tuple[str, str, int | None] | None:
    """Return a normalized origin, treating a malformed Host as noncanonical."""
    try:
        return _origin_key(request.url.scheme, request.url.hostname, request.url.port)
    except ValueError:
        return None


def _canonical_location(request: Request) -> str:
    raw_path = request.scope.get("raw_path")
    if raw_path is None:
        raw_path = request.scope["path"].encode("utf-8")
    path = quote_from_bytes(raw_path, safe=_LOCATION_PATH_SAFE)
    query = quote_from_bytes(request.scope.get("query_string", b""), safe=_LOCATION_QUERY_SAFE)
    suffix = f"?{query}" if query else ""
    return f"{config.BASE_URL}{path}{suffix}"


@app.middleware("http")
async def canonical_origin(request: Request, call_next):
    """Redirect browser surfaces to the configured HTTPS host.

    Cloudflare must still redirect at the edge: an origin redirect cannot stop a
    direct HTTP POST body from crossing the public network first. This guard is
    defense in depth and keeps www/noncanonical links from serving duplicate
    content. Unsafe methods are rejected instead of redirected so browsers never
    replay a state-changing body across origins. Health and bearer-gated service
    APIs stay available on the private origin so monitoring and fleet integrations
    do not break.
    """
    if not config.CANONICAL_REDIRECTS or request.url.path == _ORIGIN_BYPASS_PATHS[0]:
        return await call_next(request)
    if request.url.path.startswith(_ORIGIN_BYPASS_PATHS[1]):
        return await call_next(request)

    canonical = urlsplit(config.BASE_URL)
    request_origin = _request_origin(request)
    canonical_origin = _origin_key(canonical.scheme, canonical.hostname, canonical.port)
    if request_origin == canonical_origin:
        return await call_next(request)

    if request.method not in _CANONICAL_REDIRECT_METHODS:
        return JSONResponse(
            {"detail": "canonical origin required"},
            status_code=421,
            headers={"Cache-Control": "no-store"},
        )

    return RedirectResponse(
        _canonical_location(request),
        status_code=308,
        headers={"Cache-Control": "no-store"},
    )


@app.middleware("http")
async def common_headers(request: Request, call_next):
    # Fresh CSP nonce per request; templates read it via the csp_nonce context
    # var (render.py) so inline <script nonce=…> blocks match the header below.
    nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = nonce
    resp = await call_next(request)
    p = request.url.path
    # /site/vid/ and /site/poster/ ride the allowlist because the /reels
    # VideoObject JSON-LD points contentUrl/thumbnailUrl at them — a noindexed
    # target makes the rich result unindexable.
    if not (
        p in site.INDEXABLE
        or p.startswith(("/site/img/", "/site/vid/", "/site/poster/", "/static/", "/work/"))
    ):
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = CSP_POLICY.format(nonce=nonce)
    resp.headers["Permissions-Policy"] = PERMISSIONS_POLICY
    # HSTS only when we know we're served over TLS (same signal as Secure
    # cookies) — sending it for a plain-http dev origin would wrongly pin
    # localhost to https. No includeSubDomains and no preload: both need a
    # subdomain TLS inventory that does not exist yet, and preload is materially
    # harder to undo than max-age. See ops/TRUTHFUL-HTTPS.md.
    if config.COOKIE_SECURE:
        resp.headers["Strict-Transport-Security"] = f"max-age={config.HSTS_MAX_AGE}"
    # App templates version top-level static URLs with a content-derived ?v=
    # buster (see app/render.py). Font files are versioned in the filename
    # (newsreader-latin.v1.woff2) so they can share the immutable policy —
    # bump the infix when a face changes.
    if 300 <= resp.status_code < 400 and "location" in resp.headers:
        # Redirect targets can change during rollback; never let browsers or the
        # edge pin even a permanent redirect response.
        resp.headers.setdefault("Cache-Control", "no-store")
    elif p.startswith("/static/"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif resp.headers.get("content-type", "").startswith("text/html"):
        # HTML must revalidate: a page carries ?v={{ static_rev }} asset URLs and a
        # per-request CSP nonce, so a heuristically-cached copy pins stale CSS/JS
        # (e.g. a redeploy's dark-mode fix never appears) or a stale nonce. Only the
        # versioned /static assets above are safe to keep forever.
        resp.headers.setdefault("Cache-Control", "no-cache")
    return resp


_ERROR_MESSAGES = {
    403: "You need to unlock this page first — use the link and PIN from your email.",
    404: "That link doesn't go anywhere — double-check it, or use the link from your email.",
    410: "This link has expired. Get in touch to have it re-opened.",
}


@app.exception_handler(StarletteHTTPException)
async def branded_errors(request: Request, exc: StarletteHTTPException):
    # browsers get a branded page; JSON/HTMX/media requests keep plain codes
    if exc.status_code in _ERROR_MESSAGES and "text/html" in request.headers.get("accept", ""):
        return templates.TemplateResponse(
            request,
            "public/error.html",
            {"message": _ERROR_MESSAGES[exc.status_code]},
            status_code=exc.status_code,
        )
    return await http_exception_handler(request, exc)


@app.exception_handler(Exception)
async def unhandled_errors(request: Request, exc: Exception):
    # Async for the same reason as /healthz: this is a degradation path. If the
    # threadpool is saturated, a sync handler could not run, and the one request
    # guaranteed to need it is the one that already failed.
    # An uncaught exception means a 500 the user already hit — make it loud.
    # Log the full traceback, fire ONE throttled Telegram alert so Kevin hears
    # about the bug while the app is still up, stamp a short request id on the
    # log line / alert / response so journald matches a client report, then
    # return a branded 500 without leaking the exception detail.
    req_id = secrets.token_hex(8)
    log.exception("unhandled error id=%s %s %s", req_id, request.method, request.url.path)
    alerts.error_alert(
        f"{request.method} {request.url.path}|{type(exc).__name__}",
        f"{type(exc).__name__} on {request.method} {request.url.path} id={req_id}: {str(exc)[:300]}",
    )
    headers = {"X-Request-ID": req_id}
    if "text/html" in request.headers.get("accept", ""):
        return templates.TemplateResponse(
            request,
            "public/error.html",
            {
                "message": "Something went wrong on our end. "
                "Try again in a moment, or get in touch if it persists."
            },
            status_code=500,
            headers=headers,
        )
    return JSONResponse({"detail": "internal server error"}, status_code=500, headers=headers)


# Its OWN thread, not an anyio worker: the anyio pool being saturated is one of
# the things /healthz is asked about, so borrowing a slot from it would make the
# probe queue behind exactly the problem it is reporting.
_HEALTHZ_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mise-healthz")
# Short enough that a monitor's own timeout never fires first; a healthy probe is
# sub-millisecond, so anything past this is already the degraded answer.
HEALTHZ_DB_TIMEOUT = 0.5


def _healthz_db_probe() -> dict:
    """The blocking half of /healthz — a stat and a few indexed counts.

    Returns rather than mutating the response payload: after a timeout the
    handler has already answered, and a thread still writing into that dict
    would be reporting into nothing.
    """
    db.one("SELECT 1 AS ok")
    health = jobs.queue_health()
    return {
        "db_connected": True,
        "jobs_pending": jobs.pending_count(),
        "jobs_failed": health["failed"],
        "jobs_waiting_retry": health["waiting_retry"],
        "jobs_stuck": health["stuck"],
        "jobs_running_stale": health["running_stale"],
    }


# The public shape. Everything else in the payload — free disk, backup age,
# queue depth — is an ops feed and a resource-exhaustion progress meter for an
# unauthenticated reader, so it is gated behind a bearer (security.py). What
# stays public is exactly what an uptime monitor needs and no more: a truthful
# 200/503 and a boolean, which is why MONITORING.md tells the monitor to assert
# on the status code plus this key.
def _healthz_public(payload: dict) -> dict:
    return {"ok": payload["ok"]}


@app.get("/healthz")
async def healthz(request: Request):
    # Resolved before any work: a bad or disarmed bearer should answer as such
    # rather than run a database probe first.
    detail = security.healthz_detail_authorized(request)
    # Deliberately stays on the event loop while the rest of the app moved to
    # the threadpool. Its whole job is to answer when things are going wrong,
    # and a sync handler queues behind the same 40 worker slots it is trying to
    # report on — under enough concurrent slow requests it would time out and
    # tell the monitor "down" when the truth is "busy". The body is a stat and
    # two indexed counts, so it costs the loop almost nothing.
    payload = {
        "ok": True,
        "service": "mise",
        "db_connected": False,
        "jobs_pending": None,
        "jobs_failed": None,
        # A job parked behind its retry backoff is queued but not runnable yet;
        # jobs_stuck is one that stayed that way long past its turn, i.e. the
        # queue is not draining. Without these two the limbo is invisible here.
        # jobs_running_stale is the other silent state: claimed, then never
        # finished or failed, which no sweep re-offers.
        "jobs_waiting_retry": None,
        "jobs_stuck": None,
        "jobs_running_stale": None,
        "db_probe": None,
        "disk_free_gb": None,
        "disk_low": None,
        "backup_present": None,
        "backup_age_hours": None,
        "backup_stale": None,
    }
    try:
        payload.update(ops_monitor.storage_status())
    except Exception:
        log.exception("healthz storage check failed")
    try:
        loop = asyncio.get_running_loop()
        payload.update(
            await asyncio.wait_for(
                loop.run_in_executor(_HEALTHZ_POOL, _healthz_db_probe), HEALTHZ_DB_TIMEOUT
            )
        )
    except TimeoutError:
        # The scenario this endpoint exists for: SQLite wedged, every db call
        # sitting on its 30s busy_timeout. Awaiting that inline would pin the
        # loop for the full wait and freeze every other in-flight response, so
        # the probe is abandoned and reported instead. Its thread keeps running
        # to completion — the pool is size 1, so a still-wedged probe simply
        # makes the next check time out too, which is the honest answer.
        log.warning("healthz database probe timed out after %ss", HEALTHZ_DB_TIMEOUT)
        payload["ok"] = False
        payload["db_probe"] = "timeout"
        return JSONResponse(payload if detail else _healthz_public(payload), status_code=503)
    except Exception:
        log.exception("healthz database check failed")
        payload["ok"] = False
        return JSONResponse(payload if detail else _healthz_public(payload), status_code=503)
    # The probe still ran for everyone: the 503-when-wedged signal is what the
    # external monitor keys on, so gating the BODY must not gate the check.
    return payload if detail else _healthz_public(payload)


for r in (
    auth.router,
    galleries.router,
    gallery_sections.router,
    uploads.router,
    activity.router,
    tasks.router,
    studio.router,
    prospect_board.router,
    prospect_drafts.router,
    prospect_followups.router,
    prospect_preferences.router,
    prospect_handoffs.router,
    prospect_notes.router,
    prospects.router,
    studio_brand.router,
    proposals.router,
    contracts.router,
    invoices.router,
    licenses.router,
    presets.router,
    press.router,
    recurring.router,
    reports.router,
    email_templates.router,
    doc_templates.router,
    reference.router,
    search.router,
    shotlist.router,
    emails.router,
    share.router,
    forms.router,
    audit.router,
    inbox.router,
    settings.router,
    financials.router,
    content.router,
    portals.router,
    admin_scheduling.router,
    admin_announcements.router,
    gallery.router,
    media.router,
    downloads.router,
    docs.router,
    pay.router,
    portal.router,
    workspace.router,
    public_forms.router,
    public_scheduling.router,
    site.router,
    sms_webhook.router,
    unsubscribe.router,
    service_api.router,
):
    app.include_router(r)
