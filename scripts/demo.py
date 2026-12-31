"""One-command local demo: a throwaway Mise filled with synthetic studio data.

  .venv/bin/python scripts/demo.py            # http://127.0.0.1:8410, password "demo"
  .venv/bin/python scripts/demo.py --check    # seed, probe the main pages, exit

An empty Mise hides most of its own UI: masonry, reels, case studies, the board and
the money pages all collapse to empty states. This fills them so a layout change can
be looked at before it reaches a client. Frames are drawn, names are invented, and
every address is on a reserved .example domain.

It cannot touch real data. Every MISE_* variable is dropped before app.config is
imported, the env file is disabled, storage is a temp directory removed on exit, and
nothing is keyed, so mail, Stripe, Notion, SMS and calendar all stay dormant.
"""

import argparse
import datetime as dt
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "demo"  # pragma: allowlist secret (throwaway loopback instance)
PIN = "2468"
PROD_PORT = 8400
# Links a client is sent. The workspace and portal ask for the PIN first.
CLIENT_PAGES = ["/i/demo-invoice-01", "/i/demo-invoice-02/receipt", "/i/demo-invoice-03"]
CLIENT_PAGES += ["/p/demo-proposal-open", "/p/demo-proposal-accepted", "/c/demo-contract"]
CLIENT_PAGES += ["/t/demo-testimonial", "/w/demo-workspace", "/portal/demo-portal"]

# (tag, sky, ground, accent): enough to tell the specialties apart in a grid.
SCENES = [
    ("re/exteriors", (58, 78, 104), (196, 164, 120), "house"),
    ("re/interiors", (214, 204, 188), (120, 92, 66), "house"),
    ("pl/headshots", (66, 60, 58), (150, 118, 96), "face"),
    ("pl/lifestyle", (150, 128, 100), (72, 62, 50), "face"),
    ("fb/dishes", (44, 36, 32), (92, 66, 48), "plate"),
    ("fb/drinks", (86, 44, 36), (38, 30, 28), "plate"),
]


def _isolate(data_dir: str, port: int) -> None:
    for key in [k for k in os.environ if k.startswith("MISE_")]:
        del os.environ[key]
    os.environ.update(
        MISE_ENV_FILE=os.devnull,
        MISE_DATA_DIR=data_dir,
        MISE_SECRET_KEY="demo-not-a-secret",  # pragma: allowlist secret
        MISE_ADMIN_PASSWORD=PASSWORD,
        MISE_BASE_URL=f"http://127.0.0.1:{port}",
        MISE_PORT=str(port),
        MISE_DEMO_GALLERY_SLUG="demo-sample-01",
        MISE_DEMO_GALLERY_PIN=PIN,
    )
    sys.path.insert(0, str(ROOT))


def _frame(path: Path, scene: tuple, portrait: bool, rng: random.Random) -> None:
    from PIL import Image, ImageDraw, ImageFilter

    _, top, bottom, shape = scene
    w, h = (960, 1200) if portrait else (1440, 960)
    # A two-pixel column stretched bicubically is a cheap, band-free gradient.
    base = Image.new("RGB", (1, 2))
    base.putdata([top, bottom])
    img = base.resize((w, h), Image.BICUBIC)
    draw = ImageDraw.Draw(img)
    cx, cy = w * rng.uniform(0.4, 0.6), h * rng.uniform(0.48, 0.58)
    r = min(w, h) * rng.uniform(0.24, 0.32)
    light = tuple(min(255, c + 70) for c in top)
    if shape == "plate":
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(236, 230, 220))
        draw.ellipse((cx - r * 0.7, cy - r * 0.7, cx + r * 0.7, cy + r * 0.7), fill=(222, 214, 202))
        for _ in range(14):
            x, y = cx + rng.uniform(-0.4, 0.4) * r, cy + rng.uniform(-0.4, 0.4) * r
            s = r * rng.uniform(0.08, 0.2)
            fill = rng.choice([(168, 58, 36), (92, 120, 52), (214, 158, 62), (112, 58, 38)])
            draw.ellipse((x - s, y - s, x + s, y + s), fill=fill)
    elif shape == "house":
        draw.rectangle((cx - r * 1.5, cy - r * 0.4, cx + r * 1.5, cy + r), fill=light)
        roof = [(cx - r * 1.7, cy - r * 0.4), (cx, cy - r * 1.2), (cx + r * 1.7, cy - r * 0.4)]
        draw.polygon(roof, fill=tuple(c // 2 for c in bottom))
        for i in (-1.0, -0.2, 0.6):
            box = (cx + i * r, cy - r * 0.1, cx + (i + 0.4) * r, cy + r * 0.4)
            draw.rectangle(box, fill=(250, 214, 140))
    else:
        draw.ellipse((cx - r * 1.3, cy + r * 0.5, cx + r * 1.3, cy + r * 3), fill=bottom)
        draw.ellipse((cx - r * 0.6, cy - r, cx + r * 0.6, cy + r * 0.6), fill=(206, 168, 140))
    img.filter(ImageFilter.GaussianBlur(2)).save(path, "JPEG", quality=88)


def _add_photo(gallery_id, section_id, scene, n, *, starred=False) -> None:
    from app import config, db, jobs

    rng = random.Random(n)  # per frame, so the pool's scheduling cannot change the picture

    stored = f"demo{gallery_id:02d}{n:04d}.jpg"
    original = config.MEDIA_DIR / str(gallery_id) / "original" / stored
    _frame(original, scene, scene[3] == "face" or rng.random() < 0.3, rng)
    asset_id = db.run(
        "INSERT INTO assets (gallery_id, section_id, kind, filename, stored, bytes, position, "
        "portfolio, portfolio_tag) VALUES (?,?,'photo',?,?,?,?,?,?)",
        (
            gallery_id,
            section_id,
            f"KLP_{n:04d}.jpg",
            stored,
            original.stat().st_size,
            n,
            int(starred),
            scene[0] if starred else None,
        ),
    )
    jobs.HANDLERS["image_derivatives"]({"asset_id": asset_id})


def _add_reel(gallery_id, n, tag) -> None:
    from app import config, db, jobs

    stored = f"demo{gallery_id:02d}{n:04d}.mp4"
    original = config.MEDIA_DIR / str(gallery_id) / "original" / stored
    source = "gradients=size=1280x720:rate=24:duration=3:speed=0.02:c0=0x3a2a22:c1=0xd8a857"
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-pix_fmt", "yuv420p"]
    subprocess.run([*cmd, str(original)], check=True)
    asset_id = db.run(
        "INSERT INTO assets (gallery_id, kind, filename, stored, bytes, position, portfolio, "
        "portfolio_tag) VALUES (?,'video',?,?,?,?,1,?)",
        (gallery_id, f"KLP_{n:04d}.mp4", stored, original.stat().st_size, n, tag),
    )
    jobs.HANDLERS["video_transcode"]({"asset_id": asset_id})


def seed(photos_per_gallery: int = 12) -> dict:
    """Fill an already-migrated, empty database. Returns the ids the checks use."""
    from app import config, db, security
    from app.admin import studio

    today = studio._today()

    def day(offset: int) -> str:
        return (today + dt.timedelta(days=offset)).isoformat()

    people = [
        ("Maya Okafor", "Juniper & Rye", "maya@juniper.example"),
        ("Tom Alvarez", "Alvarez Realty Group", "tom@alvarez.example"),
        ("Priya Shah", "Shah Studio", "priya@shah.example"),
        ("Ben Whitlock", "Saltbox Oyster Bar", "ben@saltbox.example"),
    ]
    clients = [
        db.run(
            "INSERT INTO clients (name, company, email, phone) VALUES (?,?,?,?)",
            (*person, f"828-555-01{i:02d}"),
        )
        for i, person in enumerate(people)
    ]

    work = [
        # client, title, status, shoot day, gallery slug, scene indexes, tagline
        (0, "Autumn menu", "session_planning", 6, "demo-sample-01", (4, 5), "A menu in low light"),
        (1, "14 Ridge Road", "project_closed", -20, "demo-ridge-02", (0, 1), "Dusk on the ridge"),
        (
            2,
            "Founder portraits",
            "retainer_paid",
            12,
            "demo-shah-03",
            (2, 3),
            "Two looks, one hour",
        ),
        (3, "Raw bar launch", "proposal_sent", 25, None, (), None),
        (0, "Holiday cocktails", "inquiry_received", None, None, (), None),
        (1, "Lakeside listing", "contract_signed", 3, None, (), None),
    ]
    projects, galleries, frames, n = [], [], [], 0
    for who, title, status, shoot, slug, scenes, tagline in work:
        project_id = db.run(
            "INSERT INTO projects (client_id, title, status, shoot_date) VALUES (?,?,?,?)",
            (clients[who], title, status, day(shoot) if shoot is not None else None),
        )
        projects.append(project_id)
        if not slug:
            continue
        gallery_id = db.run(
            "INSERT INTO galleries (slug, title, client_name, pin, published, client_id, "
            "project_id, expires_at, cs_published, cs_tagline, cs_brief, cs_credits, cs_location) "
            "VALUES (?,?,?,?,1,?,?,?,1,?,?,?,'Asheville, NC')",
            (
                slug,
                title,
                people[who][1],
                PIN,
                clients[who],
                project_id,
                day(45),
                tagline,
                f"{people[who][1]} needed one set of frames that worked for print and social.",
                "Photography: Demo Studio\nStyling: In house",
            ),
        )
        galleries.append(gallery_id)
        for sub in ("original", "web", "thumb"):
            (config.MEDIA_DIR / str(gallery_id) / sub).mkdir(parents=True)
        db.run("UPDATE projects SET gallery_id=? WHERE id=?", (gallery_id, project_id))
        for position, scene_index in enumerate(scenes):
            section_id = db.run(
                "INSERT INTO sections (gallery_id, name, position, proof_target) VALUES (?,?,?,?)",
                (gallery_id, SCENES[scene_index][0].split("/")[1].title(), position, 5),
            )
            for i in range(photos_per_gallery // 2):
                n += 1
                frames.append((gallery_id, section_id, SCENES[scene_index], n, i < 4))
        if shutil.which("ffmpeg"):
            n += 1
            _add_reel(gallery_id, n, SCENES[scenes[0]][0])

    # Pillow releases the GIL while encoding, so threads are enough here.
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        list(pool.map(lambda f: _add_photo(*f[:4], starred=f[4]), frames))

    visitor_id, _ = security.create_visitor(galleries[0])
    for asset in db.all_("SELECT id FROM assets WHERE gallery_id=? LIMIT 4", (galleries[0],)):
        db.run(
            "INSERT INTO favorites (visitor_id, asset_id) VALUES (?,?)", (visitor_id, asset["id"])
        )

    invoices = []
    for project, total, deposit, status, due in (
        (0, 240000, 120000, "deposit_paid", 14),
        (1, 45000, 0, "paid", -10),
        (2, 90000, 45000, "sent", -4),
    ):
        items = json.dumps([{"label": work[project][1], "qty": 1, "unit_cents": total}])
        invoices.append(
            db.run(
                "INSERT INTO invoices (project_id, slug, title, line_items, total_cents, "
                "deposit_cents, due_date, status, sent_at) VALUES (?,?,?,?,?,?,?,?,datetime('now'))",
                (
                    projects[project],
                    f"demo-invoice-{project + 1:02d}",
                    f"Invoice: {work[project][1]}",
                    items,
                    total,
                    deposit,
                    day(due),
                    status,
                ),
            )
        )
    for invoice, cents, kind in ((0, 120000, "deposit"), (1, 45000, "full")):
        db.run(
            "INSERT INTO payments (invoice_id, amount_cents, kind) VALUES (?,?,?)",
            (invoices[invoice], cents, kind),
        )

    # Everything a client is sent a link to, so those pages can be looked at too.
    items = json.dumps([{"label": "Menu shoot", "qty": 1, "unit_cents": 240000}])
    for slug, project, title, status in (
        ("demo-proposal-open", 3, "Raw bar launch", "sent"),
        ("demo-proposal-accepted", 0, "Autumn menu", "accepted"),
    ):
        db.run(
            "INSERT INTO proposals (project_id, slug, title, intro, line_items, total_cents, "
            "status, sent_at) VALUES (?,?,?,'Here is the plan we talked through.',?,240000,?,"
            "datetime('now'))",
            (projects[project], slug, title, items, status),
        )
    db.run(
        "INSERT INTO contracts (project_id, slug, title, body, status, sent_at) "
        "VALUES (?,'demo-contract',?,?,'sent',datetime('now'))",
        (projects[5], "Listing agreement", "Synthetic agreement text.\n\nNothing here is real."),
    )
    db.run(
        "UPDATE projects SET workspace_slug='demo-workspace', workspace_pin=?, "
        "workspace_published=1 WHERE id=?",
        (PIN, projects[0]),
    )
    db.run(
        "INSERT INTO portals (client_id, slug, pin, published) VALUES (?,'demo-portal',?,1)",
        (clients[0], PIN),
    )
    db.run(
        "INSERT INTO testimonial_requests (slug, client_id, project_id) VALUES (?,?,?)",
        ("demo-testimonial", clients[1], projects[1]),
    )

    for name, email, message, service in (
        ("Dana Cole", "dana@cole.example", "Opening in spring, 20 dishes.", "Food & Beverage"),
        ("Lee Park", "lee@park.example", "Two listings, twilight if possible.", "Real Estate"),
    ):
        db.run(
            "INSERT INTO inquiries (name, email, message, service) VALUES (?,?,?,?)",
            (name, email, message, service),
        )
    for slug, name, minutes in (
        ("discovery-call", "Discovery call", 30),
        ("re-listing", "Listing shoot", 120),
        ("pl-session", "Portrait session", 90),
    ):
        db.run(
            "INSERT OR IGNORE INTO event_types (slug, name, duration_min, active) VALUES (?,?,?,1)",
            (slug, name, minutes),
        )
    db.run(
        "INSERT INTO testimonials (quote, attribution_name, business, published) VALUES (?,?,?,1)",
        ("The whole menu looked like itself, only better.", "Maya Okafor", "Juniper & Rye"),
    )
    for title, due in (("Send Juniper shot list", 0), ("Chase Shah deposit", -2)):
        db.run("INSERT INTO tasks (title, due_date) VALUES (?,?)", (title, day(due)))
    return {
        "gallery_id": galleries[0],
        "gallery_slug": "demo-sample-01",
        "project_id": projects[0],
        "client_id": clients[0],
        "invoice_id": invoices[2],
    }


def pages(ids: dict) -> tuple[list[str], list[str]]:
    """(public, admin) paths that together exercise the seeded data."""
    public = ["/", "/portfolio", "/work", "/work/demo-ridge-02", "/real-estate", "/portraits"]
    public += ["/food-beverage", "/services", "/about", "/contact", "/book", "/reels", "/press"]
    public += [f"/g/{ids['gallery_slug']}", *CLIENT_PAGES]
    admin = ["home", "galleries", f"galleries/{ids['gallery_id']}", "studio", "studio/clients"]
    admin += [f"studio/clients/{ids['client_id']}", f"studio/projects/{ids['project_id']}"]
    admin += [f"studio/invoices/{ids['invoice_id']}", "inbox", "financials", "reports"]
    admin += ["scheduling", "settings", "tasks", "studio/prospects"]
    return public, [f"/admin/{path}" for path in admin]


def _check(app, ids: dict) -> int:
    from fastapi.testclient import TestClient

    client = TestClient(app, base_url=os.environ["MISE_BASE_URL"])
    client.post("/admin/login", data={"password": PASSWORD})
    failed = 0
    for path in [p for group in pages(ids) for p in group]:
        response = client.get(path, follow_redirects=False)
        failed += response.status_code != 200
        print(f"  {response.status_code} {path}")
    print("demo check:", "ok" if not failed else f"{failed} page(s) did not answer 200")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=8410)
    parser.add_argument("--photos", type=int, default=12, help="frames per gallery")
    parser.add_argument("--check", action="store_true", help="seed, probe the pages, exit")
    args = parser.parse_args()
    if args.port == PROD_PORT:
        parser.error(f"port {PROD_PORT} is the production port; pick another")

    # uvicorn re-raises SIGTERM once it has shut down; by default that ends the process
    # before the directory below is removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with tempfile.TemporaryDirectory(prefix="mise-demo-") as data_dir:
        _isolate(data_dir, args.port)
        from app import db
        from app.main import app

        db.migrate()
        ids = seed(args.photos)
        if args.check:
            return _check(app, ids)
        import uvicorn

        # The throwaway login is in the usage text; echoing the constant trips code scanning.
        print(f"\nMise demo on http://127.0.0.1:{args.port}  (login: see scripts/demo.py --help)")
        print(f"Sample gallery /g/{ids['gallery_slug']}  PIN {PIN}. Ctrl-C deletes everything.\n")
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
