"""Afterglow configuration: fictional show data, paths and environment settings.

Everything in the show data below is invented for the hackathon demo
(artist, songs, sponsors, tickets). Settings come from the process
environment first, then from a `.env` file at the project root.
API keys are never hardcoded and never printed.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Mapping

log = logging.getLogger("afterglow.config")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent          # backend/app
BACKEND_DIR = APP_DIR.parent                       # backend
ROOT_DIR = BACKEND_DIR.parent                      # project root
FRONTEND_DIR = ROOT_DIR / "frontend"
SCRIPTS_DIR = ROOT_DIR / "scripts"
ASSETS_DIR = ROOT_DIR / "assets"
MUSIC_ASSETS_DIR = ASSETS_DIR / "music"
CLIP_ASSETS_DIR = ASSETS_DIR / "clips"
SUBTITLES_DIR = ASSETS_DIR / "subtitles"
FONTS_DIR = ASSETS_DIR / "fonts"
ENV_FILE = ROOT_DIR / ".env"
DEFAULT_DATA_DIR = ROOT_DIR / "data"


def _load_env_file(path: Path = ENV_FILE) -> None:
    """Load `.env` without overriding variables already set in the environment."""
    if not path.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - python-dotenv is in requirements.txt
        log.warning("python-dotenv is not installed; ignoring %s", path)
        return
    load_dotenv(path, override=False)


_load_env_file()

# ---------------------------------------------------------------------------
# Fictional show data (from CLAUDE.md; everything is invented)
# ---------------------------------------------------------------------------
SHOW: dict = {
    "id": "mira-vale-afterglow-night-demo",
    "name": "Mira Vale - Afterglow Night (demo)",
    "artist": "Mira Vale",
    "start": "2026-12-10T20:00:00+02:00",
    "duration_s": 1140,
}

ZONES: list[str] = ["Front-Left", "Front-Right", "Back-Left", "Back-Right", "Stands"]

# Seconds from show start. All songs are in the artist's label catalog.
SETLIST: list[dict] = [
    {"title": "Neon Ferry", "start_s": 0, "end_s": 210, "label_catalog": True, "encore": False},
    {"title": "Glass Tide", "start_s": 210, "end_s": 430, "label_catalog": True, "encore": False},
    {"title": "Paper Comets", "start_s": 430, "end_s": 650, "label_catalog": True, "encore": False},
    {"title": "Low Orbit Love", "start_s": 650, "end_s": 900, "label_catalog": True, "encore": False},
    {"title": "Afterglow", "start_s": 900, "end_s": 1140, "label_catalog": True, "encore": True},
]

# Song sections, as fractions of each song's length (fictional, like the rest of the show: every
# setlist song follows the same simple pop structure). In a real show they would come from the
# production's timecode cue sheet. Show Pulse uses them to name moments ("Glass Tide chorus 1");
# the setlist times above stay exactly as given.
SECTION_TEMPLATE: list[tuple[str, float, float]] = [
    ("intro", 0.00, 0.10), ("verse 1", 0.10, 0.26), ("chorus 1", 0.26, 0.40), ("verse 2", 0.40, 0.52),
    ("chorus 2", 0.52, 0.67), ("bridge", 0.67, 0.78), ("final chorus", 0.78, 0.94), ("outro", 0.94, 1.00),
]


def section_kind(section: str) -> str:
    """'chorus 1', 'chorus 2' and 'final chorus' are all choruses; 'verse 1' and 'verse 2' are verses."""
    return "chorus" if "chorus" in section else "verse" if section.startswith("verse") else section


def song_sections() -> list[dict]:
    """Every song split into its sections, in show order, with start/end seconds from show start."""
    out = []
    for song in SETLIST:
        a, length = song["start_s"], song["end_s"] - song["start_s"]
        for i, (name, f0, f1) in enumerate(SECTION_TEMPLATE):
            out.append({"song": song["title"], "section": name, "kind": section_kind(name), "index": i,
                        "start_s": a + round(f0 * length), "end_s": a + round(f1 * length),
                        "encore": song["encore"]})
    return out


def section_at(offset_s: float) -> dict | None:
    """The song section playing at `offset_s` seconds from show start, or None."""
    return next((s for s in song_sections() if s["start_s"] <= offset_s < s["end_s"]), None)


SPONSORS: list[dict] = [
    {"id": "zentrix", "name": "Zentrix Energy", "color": "#ff5a1f"},
    {"id": "lunora", "name": "Lunora Mobile", "color": "#6c5cff"},
    {"id": "quilla", "name": "Quilla Water", "color": "#00b3a4"},
]

DEMO_TICKETS: list[str] = ["AG-DEMO-0001", "AG-DEMO-0002"]
SIMULATED_FAN_COUNT = 30
SIMULATED_TICKET_PREFIX = "AG-SIM-"


def simulated_ticket_codes(count: int = SIMULATED_FAN_COUNT) -> list[str]:
    """Deterministic ticket codes for the simulated fans (AG-SIM-0001 ...)."""
    return [f"{SIMULATED_TICKET_PREFIX}{i:04d}" for i in range(1, count + 1)]


def show_start() -> datetime:
    return datetime.fromisoformat(SHOW["start"])


def show_end() -> datetime:
    return show_start() + timedelta(seconds=SHOW["duration_s"])


def show_offset_s(moment: datetime | str) -> float:
    """Seconds between the show start and `moment` (negative = before the show)."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    if moment.tzinfo is None:
        raise ValueError("filming time must include a timezone offset")
    return (moment - show_start()).total_seconds()


def song_at(offset_s: float) -> dict | None:
    """Setlist entry playing at `offset_s` seconds from show start, or None."""
    for song in SETLIST:
        if song["start_s"] <= offset_s < song["end_s"]:
            return song
    return None


# ---------------------------------------------------------------------------
# Product rules (from CLAUDE.md)
# ---------------------------------------------------------------------------
AI_LABEL = "AI-generated - Afterglow"
# The AI tools behind the demo media, as written into each edit's provenance. Keep in step with assets/AI_TOOLS.md.
CONTENT_AI_TOOLS = {
    "video": "Kling AI (from the files' own tag, version to be confirmed)",
    "music": "AI music generator (name to be recorded)",
}
UPLOAD_CHUNK_BYTES = 2 * 1024 * 1024
UPLOAD_MAX_BYTES = 1024 * 1024 * 1024      # 1 GiB per clip
VIDEO_EXTENSIONS = (".mp4", ".mov", ".m4v", ".webm", ".3gp", ".mkv")
SESSION_TTL_S = 30 * 24 * 3600             # Fan Link session tokens last 30 days
POINTS_CAP_PER_TICKET = 500
POINTS_EXPIRY_DAYS = 90
K_ANONYMITY = 5
PARENT_CONSENT_BELOW_AGE = 16   # under 16 needs a parent
LICENSE_MIN_AGE = 18            # under 18 is never licensed
MAX_FRAMES_LIMIT = 12           # Moment Scan never sends more than 12 frames

# Moment Scan processing (the fan should see the result within 30-60 s)
SCAN_RETRIES = 2                # Claude call: 1 attempt + 2 retries, then the mock fills in
SCAN_BUDGET_S = 50.0            # all Claude attempts for one clip together, at most this long
SCAN_WORKERS = 2                # clips analyzed at the same time

# ---------------------------------------------------------------------------
# Environment settings
# ---------------------------------------------------------------------------
SCAN_MODES = ("mock", "claude")
SCAN_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_SCAN_EFFORT = "low"     # one short structured analysis per clip; low keeps it fast
DEFAULT_SCAN_TIMEOUT_S = 35.0   # one Claude attempt


@dataclass(frozen=True)
class Settings:
    scan_mode: str
    model: str
    max_frames: int
    data_dir: Path
    scan_effort: str = DEFAULT_SCAN_EFFORT
    scan_timeout_s: float = DEFAULT_SCAN_TIMEOUT_S
    anthropic_api_key: str | None = field(default=None, repr=False)
    # Signs Fan Link session tokens. If unset, a random key is generated once
    # and kept in the database (see fanlink.session_secret()).
    secret_key: str | None = field(default=None, repr=False)
    # Synthetic test clips (db.TEST_SOURCE) stay out of artist- and fan-facing lists. The test suite turns this off.
    hide_test_clips: bool = True

    @property
    def has_api_key(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "afterglow.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def chunks_dir(self) -> Path:
        return self.data_dir / "chunks"

    @property
    def frames_dir(self) -> Path:
        return self.data_dir / "frames"

    @property
    def renders_dir(self) -> Path:
        return self.data_dir / "renders"

    @property
    def blurred_dir(self) -> Path:
        return self.data_dir / "blurred"

    @property
    def c2pa_dir(self) -> Path:
        return self.data_dir / "c2pa"

    @property
    def data_subdirs(self) -> list[Path]:
        return [self.uploads_dir, self.chunks_dir, self.frames_dir, self.renders_dir, self.blurred_dir]


def _parse_scan_mode(raw: str | None) -> str:
    value = (raw or "mock").strip().lower()
    if value not in SCAN_MODES:
        log.warning("AFTERGLOW_SCAN_MODE=%r is not one of %s; using 'mock'", raw, SCAN_MODES)
        return "mock"
    return value


def _parse_max_frames(raw: str | None) -> int:
    try:
        value = int(raw) if raw not in (None, "") else MAX_FRAMES_LIMIT
    except ValueError:
        log.warning("AFTERGLOW_MAX_FRAMES=%r is not an integer; using %d", raw, MAX_FRAMES_LIMIT)
        value = MAX_FRAMES_LIMIT
    return max(1, min(value, MAX_FRAMES_LIMIT))


def _parse_scan_effort(raw: str | None) -> str:
    value = (raw or DEFAULT_SCAN_EFFORT).strip().lower()
    if value not in SCAN_EFFORTS:
        log.warning("AFTERGLOW_SCAN_EFFORT=%r is not one of %s; using %r", raw, SCAN_EFFORTS, DEFAULT_SCAN_EFFORT)
        return DEFAULT_SCAN_EFFORT
    return value


def _parse_scan_timeout(raw: str | None) -> float:
    try:
        value = float(raw) if raw not in (None, "") else DEFAULT_SCAN_TIMEOUT_S
    except ValueError:
        log.warning("AFTERGLOW_SCAN_TIMEOUT_S=%r is not a number; using %s", raw, DEFAULT_SCAN_TIMEOUT_S)
        value = DEFAULT_SCAN_TIMEOUT_S
    return max(5.0, min(value, 120.0))


def _parse_data_dir(raw: str | None) -> Path:
    if not raw:
        return DEFAULT_DATA_DIR
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (ROOT_DIR / path).resolve()


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build settings from `env` (defaults to os.environ, which includes `.env`)."""
    env = os.environ if env is None else env
    return Settings(
        scan_mode=_parse_scan_mode(env.get("AFTERGLOW_SCAN_MODE")),
        model=(env.get("AFTERGLOW_MODEL") or DEFAULT_MODEL).strip(),
        max_frames=_parse_max_frames(env.get("AFTERGLOW_MAX_FRAMES")),
        data_dir=_parse_data_dir(env.get("AFTERGLOW_DATA_DIR")),
        scan_effort=_parse_scan_effort(env.get("AFTERGLOW_SCAN_EFFORT")),
        scan_timeout_s=_parse_scan_timeout(env.get("AFTERGLOW_SCAN_TIMEOUT_S")),
        anthropic_api_key=(env.get("ANTHROPIC_API_KEY") or "").strip() or None,
        secret_key=(env.get("AFTERGLOW_SECRET_KEY") or "").strip() or None,
        hide_test_clips=(env.get("AFTERGLOW_HIDE_TEST_CLIPS") or "1").strip().lower() not in ("0", "false", "no", "off"),
    )


settings = load_settings()


def ensure_dirs(s: Settings | None = None) -> None:
    """Create data/ and its subfolders if they are missing."""
    s = s or settings
    s.data_dir.mkdir(parents=True, exist_ok=True)
    for sub in s.data_subdirs:
        sub.mkdir(parents=True, exist_ok=True)
