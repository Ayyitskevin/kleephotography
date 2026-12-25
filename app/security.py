"""Cookies, PIN lockout, slugs, client IP resolution."""

import hashlib
import logging
import secrets
import string
import time

from fastapi import HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import alerts, config, db, features

log = logging.getLogger("mise.security")

_BASE62 = string.ascii_letters + string.digits


def _serializer() -> URLSafeTimedSerializer:
    if not config.SECRET_KEY:
        raise RuntimeError("MISE_SECRET_KEY is not set")
    return URLSafeTimedSerializer(config.SECRET_KEY, salt="mise")


def new_slug(n: int = 14) -> str:
    return "".join(secrets.choice(_BASE62) for _ in range(n))


def new_pin() -> str:
    return f"{secrets.randbelow(10000):04d}"


def sign(value: str) -> str:
    return _serializer().dumps(value)


def unsign(token: str, max_age: int | None = None) -> str | None:
    """Verify a signed cookie value. `max_age` defaults to the client lifetime;
    admin callers pass the shorter ADMIN_SESSION_MAX_AGE."""
    try:
        return _serializer().loads(
            token, max_age=config.SESSION_MAX_AGE if max_age is None else max_age
        )
    except BadSignature:
        return None


def client_ip(request: Request) -> str:
    """Peer IP, or CF-Connecting-IP ONLY when the peer is local (cloudflared)."""
    peer = request.client.host if request.client else "?"
    if peer in ("127.0.0.1", "::1"):
        return request.headers.get("cf-connecting-ip", peer)
    return peer


def pin_matches(supplied: str, expected: str | None) -> bool:
    """Constant-time PIN compare.

    The three PIN gates used `!=`, whose early exit leaks how many leading
    characters were right. Over many tries that is a per-character oracle,
    recovering a short numeric PIN in roughly 10*len guesses instead of 10**len.
    The lockout in this module is the main defence and it caps the attempt rate,
    but the compare should not be the weak half of that pair — and this is the
    one place the compare-digest doctrine used elsewhere was not applied.

    Bytes, not str: secrets.compare_digest raises TypeError on non-ASCII str,
    which would 500 on a pasted PIN with a stray unicode character (see
    check_admin_password). A missing expected PIN never matches.
    """
    if expected is None:
        return False
    return secrets.compare_digest(supplied.strip().encode("utf-8"), expected.encode("utf-8"))


# ── PIN lockout ────────────────────────────────────────────────────────────


def pin_locked(ip: str, gallery_id: int) -> bool:
    # Per-IP lockout: this IP's own recent failures against this target.
    cutoff = time.time() - config.PIN_LOCKOUT_MIN * 60
    row = db.one(
        "SELECT COUNT(*) AS n FROM pin_attempts WHERE ip=? AND gallery_id=? AND ts>?",
        (ip, gallery_id, cutoff),
    )
    if row["n"] >= config.PIN_MAX_FAILS:
        return True
    # Per-target circuit breaker: a flood of failures against ONE target from MANY
    # IPs (distributed 4-digit-PIN guessing) locks that target for everyone. Admin
    # login (bucket 0) is exempt — its password isn't brute-forceable like a PIN,
    # and a global lock there would only DoS Kevin.
    if gallery_id == 0:
        return False
    tcutoff = time.time() - config.PIN_TARGET_WINDOW_MIN * 60
    total = db.one(
        "SELECT COUNT(*) AS n FROM pin_attempts WHERE gallery_id=? AND ts>?",
        (gallery_id, tcutoff),
    )["n"]
    return total >= config.PIN_TARGET_MAX_FAILS


def pin_fail(ip: str, gallery_id: int) -> None:
    db.run(
        "INSERT INTO pin_attempts (ip, gallery_id, ts) VALUES (?,?,?)",
        (ip, gallery_id, time.time()),
    )
    db.run("DELETE FROM pin_attempts WHERE ts < ?", (time.time() - 86400,))
    log.warning("bad PIN for gallery %s from %s", gallery_id, ip)
    # Anomaly-only alert: fire the instant the lockout threshold is crossed (not on
    # every typo, not on Kevin's normal login). gallery_id 0 = admin login bucket.
    cutoff = time.time() - config.PIN_LOCKOUT_MIN * 60
    n = db.one(
        "SELECT COUNT(*) AS n FROM pin_attempts WHERE ip=? AND gallery_id=? AND ts>?",
        (ip, gallery_id, cutoff),
    )["n"]
    if n == config.PIN_MAX_FAILS:
        what = "admin login" if gallery_id == 0 else f"gallery {gallery_id}"
        alerts.security_alert(
            f"{config.PIN_MAX_FAILS} failed {what} attempts from {ip} — "
            f"locked out {config.PIN_LOCKOUT_MIN}m"
        )
    # Per-target circuit breaker crossed (distributed guessing from many IPs) —
    # fire once, on the exact attempt that trips it, for real PIN targets only.
    if gallery_id != 0:
        tcutoff = time.time() - config.PIN_TARGET_WINDOW_MIN * 60
        total = db.one(
            "SELECT COUNT(*) AS n FROM pin_attempts WHERE gallery_id=? AND ts>?",
            (gallery_id, tcutoff),
        )["n"]
        if total == config.PIN_TARGET_MAX_FAILS:
            alerts.security_alert(
                f"{config.PIN_TARGET_MAX_FAILS} failed PIN attempts on target "
                f"{gallery_id} across many IPs in {config.PIN_TARGET_WINDOW_MIN}m — "
                f"distributed guessing; target locked for everyone"
            )


def pin_clear(ip: str, gallery_id: int) -> None:
    db.run("DELETE FROM pin_attempts WHERE ip=? AND gallery_id=?", (ip, gallery_id))


# ── Inquiry-form throttle (per IP, per hour) ──────────────────────────────
# Piggybacks on the pin_attempts table with negative pseudo-gallery-id sentinels
# so legitimate clients trying to PIN into a gallery never collide with the
# inquiry-form bucket. -2 = /contact bucket, -3 = /book bucket. (PIN-attempt
# rows for portals already use negative ids — different magnitude range.)
INQUIRY_BUCKET_CONTACT = -2
INQUIRY_BUCKET_BOOK = -3
INQUIRY_BUCKET_FORM = -4  # public custom forms (/forms/{slug})
INQUIRY_WINDOW_SEC = 3600
INQUIRY_MAX_PER_WINDOW = 3


def inquiry_throttled(ip: str, bucket: int) -> bool:
    cutoff = time.time() - INQUIRY_WINDOW_SEC
    row = db.one(
        "SELECT COUNT(*) AS n FROM pin_attempts WHERE ip=? AND gallery_id=? AND ts>?",
        (ip, bucket, cutoff),
    )
    return row["n"] >= INQUIRY_MAX_PER_WINDOW


def inquiry_record(ip: str, bucket: int) -> None:
    db.run(
        "INSERT INTO pin_attempts (ip, gallery_id, ts) VALUES (?,?,?)", (ip, bucket, time.time())
    )
    db.run("DELETE FROM pin_attempts WHERE ts < ?", (time.time() - max(86400, INQUIRY_WINDOW_SEC),))


# ── Visitor cookies (per gallery) ──────────────────────────────────────────


def visitor_cookie_name(gallery_id: int) -> str:
    return f"mise_g{gallery_id}"


def get_visitor(request: Request, gallery_id: int) -> "db.sqlite3.Row | None":
    raw = request.cookies.get(visitor_cookie_name(gallery_id))
    if not raw:
        return None
    token = unsign(raw)
    if not token:
        return None
    v = db.one("SELECT * FROM visitors WHERE token=? AND gallery_id=?", (token, gallery_id))
    if v:
        _touch_last_seen(v)
    return v


def _touch_last_seen(v: "db.sqlite3.Row") -> None:
    """Refresh visitors.last_seen at most once per debounce window.

    This ran on EVERY request that resolves a visitor, and the busiest of those
    is the per-image media route — so opening a 60-photo gallery meant 60
    serialized writes, each taking SQLite's single write lock, on the one hot
    path deliberately exempt from rate limiting. Nothing in the app reads this
    column; it was pure write amplification in front of the work that matters.

    Two guards, because they stop different things. The Python check uses the row
    already in hand, so the steady state costs no write lock at all. The WHERE
    clause covers the burst the Python check cannot: a browser opens several
    connections at once, they all read the same stale value, and without it every
    one of them would dirty a page. With it, only the first commit writes.

    Timestamps are fixed-width UTC from datetime('now'), so a string compare is a
    chronological compare — the same trick create_admin_session uses to prune.
    """
    cutoff = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.gmtime(time.time() - config.VISITOR_LAST_SEEN_DEBOUNCE_SECONDS),
    )
    last = v["last_seen"]
    if last is not None and last > cutoff:
        return
    db.run(
        "UPDATE visitors SET last_seen=datetime('now') "
        "WHERE id=? AND (last_seen IS NULL OR last_seen <= ?)",
        (v["id"], cutoff),
    )


def create_visitor(gallery_id: int) -> tuple[int, str]:
    """Returns (visitor_id, signed cookie value)."""
    token = secrets.token_urlsafe(24)
    vid = db.run("INSERT INTO visitors (gallery_id, token) VALUES (?,?)", (gallery_id, token))
    return vid, sign(token)


def require_visitor(request: Request, gallery_id: int) -> "db.sqlite3.Row":
    v = get_visitor(request, gallery_id)
    if not v:
        raise HTTPException(status_code=403, detail="gallery access required")
    return v


def set_session_cookie(
    response: Response,
    name: str,
    value: str,
    *,
    max_age: int | None = None,
    path: str = "/",
) -> None:
    """Set a site session cookie with one hardened policy shared by every route."""
    response.set_cookie(
        name,
        value,
        max_age=config.SESSION_MAX_AGE if max_age is None else max_age,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path=path,
    )


def set_signed_session_cookie(
    response: Response,
    name: str,
    payload: str,
    *,
    max_age: int | None = None,
    path: str = "/",
) -> None:
    set_session_cookie(response, name, sign(payload), max_age=max_age, path=path)


def delete_session_cookie(response: Response, name: str, *, path: str = "/") -> None:
    response.delete_cookie(name, path=path)


# ── Admin session ──────────────────────────────────────────────────────────

ADMIN_COOKIE = "mise_admin"


def _admin_token_hash(token: str) -> str:
    """sha256 of a session token, hex. See migrations/071 for why not a slow KDF:
    the token is 24 random bytes, so there is no dictionary to defend against and
    a KDF would tax every authenticated admin request for nothing."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_admin_session() -> str:
    """Mint a server-side admin session; return its opaque token to sign into the
    cookie. This row is what makes the session real — deleting it (logout / kill
    switch) revokes the cookie immediately, without rotating MISE_SECRET_KEY. Also
    prunes sessions past ADMIN_SESSION_MAX_AGE so the table stays small (the
    cookie signature expires at the same age, so those rows are already dead)."""
    token = secrets.token_urlsafe(24)
    # Only the hash is stored; the raw token exists solely in the response cookie.
    db.run("INSERT INTO admin_sessions (token_hash) VALUES (?)", (_admin_token_hash(token),))
    cutoff = time.strftime(
        "%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - config.ADMIN_SESSION_MAX_AGE)
    )
    db.run("DELETE FROM admin_sessions WHERE created_at < ?", (cutoff,))
    return token


def is_admin(request: Request) -> bool:
    raw = request.cookies.get(ADMIN_COOKIE)
    if not raw:
        return False  # no cookie → public traffic never touches the DB
    # Admin cookies expire on their own, shorter clock than client galleries.
    token = unsign(raw, max_age=config.ADMIN_SESSION_MAX_AGE)
    if not token:
        return False
    return (
        db.one("SELECT 1 AS x FROM admin_sessions WHERE token_hash=?", (_admin_token_hash(token),))
        is not None
    )


def destroy_admin_session(request: Request) -> None:
    """Revoke the current admin session (real logout): delete its server-side row
    so the cookie is dead even if it was copied elsewhere before logout."""
    raw = request.cookies.get(ADMIN_COOKIE)
    if not raw:
        return
    token = unsign(raw, max_age=config.ADMIN_SESSION_MAX_AGE)
    if token:
        db.run("DELETE FROM admin_sessions WHERE token_hash=?", (_admin_token_hash(token),))


def destroy_all_admin_sessions() -> None:
    """Emergency kill switch — revoke every admin session everywhere at once
    (e.g. a cookie is known leaked and you can't reach the device it's on)."""
    db.run("DELETE FROM admin_sessions", ())


def require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})


def check_admin_password(password: str) -> bool:
    if not config.ADMIN_PASSWORD:
        return False
    # Compare bytes: secrets.compare_digest raises TypeError on non-ASCII str
    # input, which would 500 (and fire an alert, and skip the lockout counter)
    # on any login attempt containing a non-ASCII character. Bytes accept anything.
    return secrets.compare_digest(password.encode("utf-8"), config.ADMIN_PASSWORD.encode("utf-8"))


def _bearer_ok(request: Request, token: str) -> bool:
    """Constant-time bearer check, on bytes for the reason given in
    check_admin_password: a non-ASCII header is a wrong token, not a 500.
    latin-1 is how the server decoded the header, so it always encodes back."""
    header = request.headers.get("Authorization", "").encode("latin-1")
    return secrets.compare_digest(header, f"Bearer {token}".encode())


def require_argus_token(request: Request) -> None:
    """Bearer gate for the published-gallery index (config.ARGUS_TOKEN).

    Token unset -> 503: disarmed until MISE_ARGUS_TOKEN is provisioned in the
    deployment's environment.
    """
    if not config.ARGUS_TOKEN:
        raise HTTPException(status_code=503, detail="galleries api disarmed")
    if not _bearer_ok(request, config.ARGUS_TOKEN):
        raise HTTPException(status_code=401, detail="bad token")


def healthz_detail_authorized(request: Request) -> bool:
    """Whether this caller may see the full /healthz payload.

    /healthz has to stay publicly reachable — an uptime monitor cannot
    authenticate, and the whole point is that it answers when things are going
    wrong. But the full payload is an ops feed: free disk, backup age, and queue
    depth tell an unauthenticated reader how close the box is to falling over
    and whether anyone is watching. That is reconnaissance, and under a
    resource-exhaustion attempt it is a live progress meter.

    So the gate is on the BODY, not the endpoint. No Authorization header is the
    monitor's normal path and gets the public shape rather than a 401.

    Deliberately NOT a loopback check, which is what the plan originally called
    for: uvicorn listens on 127.0.0.1 and public traffic arrives through
    cloudflared on the same host (ops/DEPLOY.md), so request.client.host is
    127.0.0.1 for EVERY internet request — see client_ip() above, which exists
    precisely because of that. A peer-address gate here would have published the
    ops feed to the world while reading like it locked it down.
    """
    if not request.headers.get("Authorization"):
        return False
    if not features.healthz_detail_enabled():
        raise HTTPException(status_code=503, detail="healthz detail disarmed")
    if not _bearer_ok(request, config.HEALTHZ_TOKEN):
        raise HTTPException(status_code=401, detail="bad token")
    return True


def require_shots_token(request: Request) -> None:
    """Bearer gate for the shot-list read API (config.SHOTS_TOKEN).

    Token unset -> 503: the endpoint is disarmed, not merely unauthorized. This is the
    deliberate dormant state until Kevin provisions MISE_SHOTS_TOKEN, and it
    reads differently from a real auth failure (401) for an arming caller.
    """
    if not features.shots_api_enabled():
        raise HTTPException(status_code=503, detail="shots api disarmed")
    if not _bearer_ok(request, config.SHOTS_TOKEN):
        raise HTTPException(status_code=401, detail="bad token")
