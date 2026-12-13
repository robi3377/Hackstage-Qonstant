"""Afterglow FastAPI application.

- /api/health      service status (no secrets, only booleans)
- /api/show        the fictional show (artist, setlist, zones, sponsors)
- /api/connect     addresses a phone on the same Wi-Fi can open (for the QR codes on the dashboard)
- /api/fanlink/*   sign up / log in with a ticket; /api/me (fanlink.py)
- /api/passport/*  Clip Passport rules (passport.py)
- /api/uploads/*   resumable upload; /api/me/clips, /api/clips/{id} (uploads.py)
- background       Moment Scan processing queue (pipeline.py, moment_scan.py, media.py)
- /api/me/points   Fan Rewards (rewards.py); /api/rewards: the store (simulated rewards)
- /api/leaderboard the top 20 fans, each shown the way they chose; /api/me/leaderboard (leaderboard.py)
- /api/me/highlight   Fan Highlight: a recap from the fan's own clips, for that fan only (highlight.py)
- /api/pulse       Show Pulse: per-second energy, peaks, moments, coverage (k=5), ranked gaps (show_pulse.py)
- /api/brand       Brand View: raw and coverage-adjusted sponsor exposure, top clips, placement suggestions (brand_view.py)
- /api/venue       Venue Plan: where clips were filmed from, wall exposure, banner estimates (venue_plan.py)
- /api/challenges  Challenge Matcher: gap and sponsored challenges, matched to each fan with TF-IDF +
                   Thompson sampling within caps; accept / dismiss / complete (challenges.py, matcher.py)
- /api/demo/*      simulated: the live demo tick and the bandit-vs-random simulation (demo.py)
- /api/studio/*    Artist Studio: render an edit for a song from fan clips (studio.py). Every edit has the crowd's
                   faces blurred (privacy_guard.py), the AI label, a provenance manifest (provenance.py) and,
                   if asked, subtitles (subtitles.py)
- /api/studio/style, variants, pair, choices, prepare, plan   Style DNA: three variants per request, A/B
                   choices, the learned taste, the written edit plan (style_dna.py, edit_planner.py)
- /api/artist/*    Clip Review: the artist likes or skips clips; the queue learns their taste (clip_review.py)
- /api/dashboard/* role dashboards: the funnel, Moment Scan status and cost, edits ready to post with simulated
                   views and likes (dashboards.py)
- /app/           static frontend (frontend/): the fan page (an installable PWA) and
                   /app/dashboard.html (artist, sponsor and organizer tabs)
- /docs            auto-generated API docs (Swagger UI); /redoc as an alternative
"""

from __future__ import annotations

import ipaddress
import mimetypes
import os
import shutil
import socket
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

from . import (
    __version__, brand_view, challenges, clip_review, config, dashboards, db, demo, fanlink, highlight, leaderboard, live_crowd, passport,
    pipeline, privacy_guard, rewards, seed, show_pulse, studio, style_dna, uploads, venue_plan,
)

# Windows can map .js to text/plain in the registry; service workers need a JavaScript type.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/manifest+json", ".webmanifest")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.ensure_dirs()
    db.init_db()
    fanlink.seed_demo_tickets()
    venue_plan.ensure()       # the venue layout, and clips from before the venue plan existed
    seed.ensure_leaderboard_choices()   # simulated fans from before the leaderboard existed
    style_dna.recover()       # variants that were still waiting when the last server stopped
    highlight.recover()       # recaps that were still being made
    pipeline.start()          # Moment Scan workers; unfinished clips are queued again
    if os.environ.get("AFTERGLOW_WARMUP") == "1":
        demo.warm_up()        # the matcher simulation, so the first dashboard load does not wait for it
        privacy_guard.warm_up()   # clips from before Privacy Guard, so the first edit does not wait for them
    try:
        yield
    finally:
        pipeline.stop()


app = FastAPI(
    title="Afterglow API",
    version=__version__,
    description=(
        "Turns fan concert clips into artist content, sponsor visibility proof, "
        "show data for organizers and challenges for fans. "
        "All show data in this demo is fictional."
    ),
    lifespan=lifespan,
    openapi_tags=[
        {"name": "system", "description": "Health and service status."},
        {"name": "show", "description": "The fictional demo show."},
        {"name": "fanlink", "description": "Fan Link: one ticket = one account. Send the token as "
                                           "`Authorization: Bearer <token>`."},
        {"name": "passport", "description": "Clip Passport: consent, age and music-rights rules."},
        {"name": "uploads", "description": "Resumable upload in 2 MB chunks; resumes from the last "
                                           "received byte."},
        {"name": "clips", "description": "A clip's processing status and its Moment Scan record: "
                                         "uploaded -> analyzing -> analyzed -> passport_checked -> available."},
        {"name": "rewards", "description": "Fan Rewards: points by clip quality, 500 per ticket, 90-day expiry, and a "
                                           "store with simulated rewards."},
        {"name": "leaderboard", "description": "Public with a display name, anonymous with a handle, or hidden: each fan "
                                               "chooses. Fans under 16 are never public."},
        {"name": "fan highlight", "description": "A 15-20 s recap made only from the fan's own clips, for that fan only. "
                                                 "Crowd faces blurred, labeled 'AI-generated - Afterglow'."},
        {"name": "show pulse", "description": "Show Pulse: per-second energy (signals + Moment Scan), peaks, song "
                                              "sections, useful clips per zone x song (zones under k=5 fans merged), "
                                              "ranked gaps (intense moments a zone barely filmed)."},
        {"name": "brand view", "description": "Brand View: sponsor exposure, raw (seconds x size x position x peak) and "
                                              "coverage-adjusted (divided by the clips filmed at that zone and "
                                              "moment), by song, zone and time, with placement suggestions."},
        {"name": "venue plan", "description": "Venue Plan: a 2D model of the venue. Estimated filming positions, what the "
                                              "cameras pointed at, and simulated estimates for moving a banner."},
        {"name": "live crowd (simulated)", "description": "Live Crowd: simulated people walking around the venue and how "
                                                          "many are in each location now. No real person is tracked."},
        {"name": "challenges", "description": "Challenge Matcher: a challenge per Show Pulse gap plus sponsored ones; "
                                              "each fan is offered a few (TF-IDF + Thompson sampling, within caps) "
                                              "and completes them with a clip."},
        {"name": "demo (simulated)", "description": "Simulated fans for the live demo, and the bandit-vs-random "
                                                    "simulation. Everything here is simulated."},
        {"name": "studio", "description": "Artist Studio: renders an edit for a song from fan clips the artist "
                                          "may use. Crowd faces blurred, labeled 'AI-generated - Afterglow', signed "
                                          "with a C2PA manifest (test certificate); no fan credits."},
        {"name": "style dna", "description": "Style DNA: three variants per request, pairwise choices "
                                             "(Bradley-Terry), Thompson sampling with a Safe <-> Explore slider, "
                                             "and a written edit plan (by Claude, or simulated)."},
        {"name": "clip review", "description": "Clip Review: the artist likes or skips Passport-approved clips "
                                               "(with quick reasons); an online Bayesian logistic regression "
                                               "learns their taste and orders the queue, with Thompson-sampling "
                                               "picks."},
        {"name": "dashboards", "description": "Role dashboards: the fan funnel, Moment Scan status with its cost "
                                              "(measured or estimated), and edits ready to post. Views and likes are "
                                              "simulated."},
    ],
)
app.include_router(fanlink.router)
app.include_router(passport.router)
app.include_router(uploads.router)
app.include_router(rewards.router)
app.include_router(leaderboard.router)
app.include_router(highlight.router)
app.include_router(show_pulse.router)
app.include_router(brand_view.router)
app.include_router(venue_plan.router)
app.include_router(live_crowd.router)
app.include_router(challenges.router)
app.include_router(demo.router)
app.include_router(studio.router)
app.include_router(style_dna.router)
app.include_router(clip_review.router)
app.include_router(dashboards.router)


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------
class DbStatus(BaseModel):
    ok: bool
    tables: int
    schema_version: str | None = None
    error: str | None = None


class HealthOut(BaseModel):
    status: str
    app: str
    version: str
    time: str
    scan_mode: str
    model: str
    max_frames: int
    scan_effort: str
    scan_timeout_s: float
    scan_queue: int
    anthropic_key_present: bool
    ffmpeg: bool
    ffprobe: bool
    db: DbStatus


class Song(BaseModel):
    title: str
    start_s: int
    end_s: int
    label_catalog: bool
    encore: bool


class Sponsor(BaseModel):
    id: str
    name: str
    color: str


class ShowOut(BaseModel):
    id: str
    name: str
    artist: str
    start: str
    end: str
    duration_s: int
    zones: list[str]
    setlist: list[Song]
    sponsors: list[Sponsor]
    simulated: bool
    note: str


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
def _db_status() -> DbStatus:
    try:
        tables = db.list_tables()
        meta = db.query_one("SELECT value FROM meta WHERE key = 'schema_version'")
        return DbStatus(ok=True, tables=len(tables), schema_version=meta["value"] if meta else None)
    except Exception as exc:  # report, don't crash the health check
        return DbStatus(ok=False, tables=0, error=type(exc).__name__)


@app.get("/api/health", response_model=HealthOut, tags=["system"])
def health() -> HealthOut:
    s = config.settings
    db_status = _db_status()
    return HealthOut(
        status="ok" if db_status.ok else "degraded",
        app="Afterglow",
        version=__version__,
        time=db.now_iso(),
        scan_mode=s.scan_mode,
        model=s.model,
        max_frames=s.max_frames,
        scan_effort=s.scan_effort,
        scan_timeout_s=s.scan_timeout_s,
        scan_queue=pipeline.pending(),
        anthropic_key_present=s.has_api_key,
        ffmpeg=shutil.which("ffmpeg") is not None,
        ffprobe=shutil.which("ffprobe") is not None,
        db=db_status,
    )


@app.get("/api/show", response_model=ShowOut, tags=["show"])
def show() -> ShowOut:
    return ShowOut(
        **{k: config.SHOW[k] for k in ("id", "name", "artist", "start", "duration_s")},
        end=config.show_end().isoformat(),
        zones=config.ZONES,
        setlist=config.SETLIST,
        sponsors=config.SPONSORS,
        simulated=True,
        note="Simulated demo: the artist, songs, sponsors and tickets are fictional.",
    )


class ConnectPage(BaseModel):
    name: str
    path: str


class ConnectOut(BaseModel):
    base_url: str
    lan: bool
    pages: list[ConnectPage]


PHONE_PAGES = [ConnectPage(name="Fan page", path="/app/"), ConnectPage(name="Clip Review", path="/app/review.html")]


def _is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _lan_ip() -> str | None:
    """This computer's address on the local network. The UDP connect sends no packet; it only picks a route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            ip = sock.getsockname()[0]
    except OSError:
        return None
    return None if _is_loopback(ip) else ip


@app.get("/api/connect", response_model=ConnectOut, tags=["system"])
def connect(request: Request) -> ConnectOut:
    """The address phones on the same Wi-Fi can open, for the QR codes on the dashboard."""
    host = request.url.hostname or ""
    port = request.url.port
    if not _is_loopback(host):                      # already opened over the network: that address works
        return ConnectOut(base_url=str(request.base_url).rstrip("/"), lan=True, pages=PHONE_PAGES)
    listen = os.environ.get("AFTERGLOW_HOST", "0.0.0.0")     # scripts/run.sh listens on every interface
    ip = None if _is_loopback(listen) else _lan_ip()
    if ip is None:
        return ConnectOut(base_url=str(request.base_url).rstrip("/"), lan=False, pages=PHONE_PAGES)
    return ConnectOut(base_url=f"{request.url.scheme}://{ip}{f':{port}' if port else ''}", lan=True, pages=PHONE_PAGES)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/app/")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(config.FRONTEND_DIR / "icons" / "icon-192.png", media_type="image/png")


# Static frontend last, so it never shadows the API routes.
# Compressed: the icon library alone is 520 KB, and the first page load happens on a phone.
app.mount("/app", GZipMiddleware(StaticFiles(directory=config.FRONTEND_DIR, html=True), minimum_size=1024), name="frontend")
