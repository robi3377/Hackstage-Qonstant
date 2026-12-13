"""SQLite storage for Afterglow: schema plus small helper functions (no ORM).

Every helper opens a short-lived connection unless you pass `conn=`, so the
same functions work from FastAPI handlers, scripts and tests. Pass `conn=`
(from `transaction()`) to group several writes atomically.

Run `python -m app.db` from `backend/` to create the database.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import config

SCHEMA_VERSION = 11

_FILMED_AT_SOURCES = "('file_metadata', 'device_clock', 'simulated', 'upload_time')"

# Processing: uploaded -> analyzing -> analyzed -> passport_checked -> available (see pipeline.py).
CLIP_STATUSES = ("uploaded", "analyzing", "analyzed", "passport_checked", "available", "failed", "rejected")
SCAN_MODES = ("mock", "claude", "mock_fallback")
# Where a clip came from:
# - upload: a fan's own video, uploaded on the fan page;
# - simulated: a seeded "virtual" clip with no video; its record is generated (seed.py);
# - synthetic: rendered with ffmpeg (scripts/make_synthetic_clip.py), uploaded by a simulated fan;
# - ai_generated: made with an AI video tool, normalized by scripts/ingest_assets.py, uploaded by a simulated fan;
# - synthetic_test: a test clip from scripts/make_synthetic_clip.py (a sponsor name on a colored background), kept
#   for the tests and scripts/smoke_flow.py only. Artist- and fan-facing lists never show it (see TEST_SOURCE).
#   The seeded ffmpeg clips (source 'synthetic' before v11) and any upload whose file carries the script's title
#   tag are marked this way;
# - asset: kept for databases from earlier stages (not used any more).
CLIP_SOURCES = ("upload", "simulated", "synthetic", "ai_generated", "asset", "synthetic_test")
UPLOAD_SOURCES = ("upload", "synthetic", "ai_generated")
TEST_SOURCE = "synthetic_test"
SYNTHETIC_TEST_TITLE = "Afterglow synthetic test clip"      # the title tag scripts/make_synthetic_clip.py writes


def hide_test_clips(include_test: bool = False) -> bool:
    """True when artist- and fan-facing lists leave the synthetic test clips out (the default)."""
    return config.settings.hide_test_clips and not include_test


def no_test_clip(alias: str = "c", include_test: bool = False) -> str:
    """SQL condition (starting with AND) that leaves test clips out, or "" when they are shown."""
    return f" AND {alias}.source != '{TEST_SOURCE}'" if hide_test_clips(include_test) else ""


def no_test_edit(alias: str = "e", include_test: bool = False) -> str:
    """SQL condition (starting with AND): only edits made without any test clip, or "" when they are shown."""
    if not hide_test_clips(include_test):
        return ""
    return (f" AND NOT EXISTS (SELECT 1 FROM json_each({alias}.clip_ids) j JOIN clips tc ON tc.id = j.value "
            f"WHERE tc.source = '{TEST_SOURCE}')")
LEADERBOARD_VISIBILITY = ("public", "anonymous", "hidden")

_CLIPS_COLUMNS = f"""
    id               TEXT PRIMARY KEY,
    fan_id           INTEGER REFERENCES fans(id) ON DELETE SET NULL,
    upload_id        TEXT REFERENCES uploads(id) ON DELETE SET NULL,
    source           TEXT NOT NULL CHECK (source IN {CLIP_SOURCES!r}),
    status           TEXT NOT NULL DEFAULT 'uploaded'
                     CHECK (status IN {CLIP_STATUSES!r}),
    zone             TEXT,
    filmed_at        TEXT,
    filmed_at_source TEXT CHECK (filmed_at_source IN {_FILMED_AT_SOURCES}),
    show_offset_s    REAL,
    duration_s       REAL,
    width            INTEGER,
    height           INTEGER,
    file_path        TEXT NOT NULL,
    sha256           TEXT,
    song             TEXT,
    scan_json        TEXT,
    scan_mode        TEXT CHECK (scan_mode IN {SCAN_MODES!r}),
    scan_error       TEXT,
    scan_started_at  TEXT,
    scanned_at       TEXT,
    quality_score    REAL,
    available_at     TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
"""

_STYLE_CHOICES_COLUMNS = """
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    artist      TEXT NOT NULL,
    edit_a_id   TEXT NOT NULL REFERENCES edits(id) ON DELETE CASCADE,
    edit_b_id   TEXT NOT NULL REFERENCES edits(id) ON DELETE CASCADE,
    winner      TEXT NOT NULL CHECK (winner IN ('a', 'b', 'tie')),
    created_at  TEXT NOT NULL
"""

# Created after the clips table is up to date (a rebuild drops a table's indexes).
_CLIPS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_clips_fan ON clips(fan_id)",
    "CREATE INDEX IF NOT EXISTS idx_clips_status ON clips(status)",
    "CREATE INDEX IF NOT EXISTS idx_clips_offset ON clips(show_offset_s)",
    "CREATE INDEX IF NOT EXISTS idx_clips_zone ON clips(zone)",
    "CREATE INDEX IF NOT EXISTS idx_clips_sha256 ON clips(sha256)",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Fan Link: one ticket = one account.
CREATE TABLE IF NOT EXISTS tickets (
    code        TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('demo', 'simulated', 'issued')),
    zone        TEXT,
    created_at  TEXT NOT NULL
);

-- No names or contact details: a fan is a ticket, an age group and permissions. The one exception is
-- display_name (v10, below): a name a fan types to be public on the leaderboard, deleted when they stop being public.
CREATE TABLE IF NOT EXISTS fans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_code     TEXT NOT NULL UNIQUE REFERENCES tickets(code) ON DELETE CASCADE,
    password_hash   TEXT,
    age_group       TEXT NOT NULL CHECK (age_group IN ('under16', '16to17', 'adult')),
    parent_consent  INTEGER NOT NULL DEFAULT 0 CHECK (parent_consent IN (0, 1)),
    permissions     TEXT NOT NULL DEFAULT '{}',
    is_simulated    INTEGER NOT NULL DEFAULT 0 CHECK (is_simulated IN (0, 1)),
    created_at      TEXT NOT NULL,
    last_login_at   TEXT
);

-- Resumable upload: the server keeps received_bytes; the client resumes from it.
CREATE TABLE IF NOT EXISTS uploads (
    id              TEXT PRIMARY KEY,
    fan_id          INTEGER NOT NULL REFERENCES fans(id) ON DELETE CASCADE,
    filename        TEXT NOT NULL,
    mime_type       TEXT,
    total_bytes     INTEGER NOT NULL CHECK (total_bytes > 0),
    chunk_size      INTEGER NOT NULL DEFAULT 2097152,
    received_bytes  INTEGER NOT NULL DEFAULT 0 CHECK (received_bytes >= 0),
    sha256          TEXT,
    zone            TEXT,
    filmed_at       TEXT,
    status          TEXT NOT NULL DEFAULT 'receiving'
                    CHECK (status IN ('receiving', 'complete', 'failed', 'cancelled')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upload_chunks (
    upload_id    TEXT NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
    byte_offset  INTEGER NOT NULL CHECK (byte_offset >= 0),
    size         INTEGER NOT NULL CHECK (size > 0),
    sha256       TEXT,
    received_at  TEXT NOT NULL,
    PRIMARY KEY (upload_id, byte_offset)
);

CREATE TABLE IF NOT EXISTS clips (""" + _CLIPS_COLUMNS + """);

-- Moment Scan cache: one analysis per file content (SHA-256) and scan settings.
CREATE TABLE IF NOT EXISTS scan_cache (
    key           TEXT PRIMARY KEY,
    sha256        TEXT NOT NULL,
    mode          TEXT NOT NULL CHECK (mode IN ('mock', 'claude')),
    model         TEXT,
    payload_json  TEXT NOT NULL,
    hits          INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    last_used_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_scan_cache_sha256 ON scan_cache(sha256);

-- Clip Passport: consent, age rules, music rights.
CREATE TABLE IF NOT EXISTS passports (
    clip_id                    TEXT PRIMARY KEY REFERENCES clips(id) ON DELETE CASCADE,
    fan_id                     INTEGER REFERENCES fans(id) ON DELETE SET NULL,
    consent_processing         INTEGER NOT NULL DEFAULT 0 CHECK (consent_processing IN (0, 1)),
    consent_artist_use         INTEGER NOT NULL DEFAULT 0 CHECK (consent_artist_use IN (0, 1)),
    consent_sponsor_reporting  INTEGER NOT NULL DEFAULT 0 CHECK (consent_sponsor_reporting IN (0, 1)),
    consent_at                 TEXT,
    age_group                  TEXT NOT NULL CHECK (age_group IN ('under16', '16to17', 'adult')),
    parent_consent             INTEGER NOT NULL DEFAULT 0 CHECK (parent_consent IN (0, 1)),
    song                       TEXT,
    music_rights               TEXT NOT NULL DEFAULT 'unknown'
                               CHECK (music_rights IN ('label_catalog', 'not_in_catalog', 'unknown')),
    licensable                 INTEGER NOT NULL DEFAULT 0 CHECK (licensable IN (0, 1)),
    decision_reason            TEXT,
    created_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL
);

-- Challenge Matcher.
CREATE TABLE IF NOT EXISTS challenges (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    zone             TEXT,
    song             TEXT,
    window_start_s   REAL,
    window_end_s     REAL,
    gap_score        REAL,
    sponsor          TEXT,
    reward_points    INTEGER NOT NULL DEFAULT 0 CHECK (reward_points >= 0),
    max_completions  INTEGER,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('draft', 'active', 'closed')),
    source           TEXT NOT NULL DEFAULT 'show_pulse' CHECK (source IN ('show_pulse', 'manual', 'sponsor')),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS challenge_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    challenge_id  INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    fan_id        INTEGER REFERENCES fans(id) ON DELETE CASCADE,
    event         TEXT NOT NULL CHECK (event IN ('shown', 'accepted', 'completed', 'dismissed', 'expired')),
    clip_id       TEXT REFERENCES clips(id) ON DELETE SET NULL,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_challenge_events_challenge ON challenge_events(challenge_id);
CREATE INDEX IF NOT EXISTS idx_challenge_events_fan ON challenge_events(fan_id);

-- Fan Rewards: cap and expiry are enforced by the rewards module.
CREATE TABLE IF NOT EXISTS points (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fan_id        INTEGER NOT NULL REFERENCES fans(id) ON DELETE CASCADE,
    amount        INTEGER NOT NULL,
    reason        TEXT NOT NULL,
    clip_id       TEXT REFERENCES clips(id) ON DELETE SET NULL,
    challenge_id  INTEGER REFERENCES challenges(id) ON DELETE SET NULL,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_points_fan ON points(fan_id);
-- A clip earns points for the same reason only once.
CREATE UNIQUE INDEX IF NOT EXISTS idx_points_clip_reason ON points(clip_id, reason) WHERE clip_id IS NOT NULL;

-- Artist Studio: edits never credit or mention the fans who filmed.
CREATE TABLE IF NOT EXISTS edits (
    id               TEXT PRIMARY KEY,
    batch_id         TEXT NOT NULL,
    variant          INTEGER NOT NULL CHECK (variant >= 0),
    song             TEXT,
    clip_ids         TEXT NOT NULL DEFAULT '[]',
    style_vector     TEXT NOT NULL DEFAULT '{}',
    status           TEXT NOT NULL DEFAULT 'planned'
                     CHECK (status IN ('planned', 'rendering', 'ready', 'failed', 'published')),
    render_path      TEXT,
    ai_label         TEXT NOT NULL DEFAULT 'AI-generated - Afterglow',
    provenance_json  TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edits_batch ON edits(batch_id);

-- Style DNA: pairwise choices feed the Bradley-Terry model ('tie' = "Can't decide", since v7).
CREATE TABLE IF NOT EXISTS style_choices (""" + _STYLE_CHOICES_COLUMNS + """);

-- Clip Review (v6): the artist's like / nope on Passport-approved clips, with quick reasons and a note.
-- The note is stored and shown in the history, never parsed.
CREATE TABLE IF NOT EXISTS clip_reviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    artist      TEXT NOT NULL,
    clip_id     TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    decision    TEXT NOT NULL CHECK (decision IN ('like', 'nope')),
    reasons     TEXT NOT NULL DEFAULT '[]',
    note        TEXT CHECK (note IS NULL OR length(note) <= 140),
    simulated   INTEGER NOT NULL DEFAULT 0 CHECK (simulated IN (0, 1)),
    created_at  TEXT NOT NULL
);
-- A clip is reviewed once per artist; reviewed clips never come back.
CREATE UNIQUE INDEX IF NOT EXISTS idx_clip_reviews_artist_clip ON clip_reviews(artist, clip_id);

-- The learned taste: the replay of every decision, stored after each change.
CREATE TABLE IF NOT EXISTS artist_prefs (
    artist       TEXT PRIMARY KEY,
    weights      TEXT NOT NULL DEFAULT '{}',
    n_decisions  INTEGER NOT NULL DEFAULT 0 CHECK (n_decisions >= 0),
    updated_at   TEXT NOT NULL
);

-- Privacy Guard (v9): how many crowd faces a clip has and its blurred copy. No faces, boxes or face data.
CREATE TABLE IF NOT EXISTS face_checks (
    clip_id      TEXT PRIMARY KEY REFERENCES clips(id) ON DELETE CASCADE,
    version      TEXT NOT NULL,
    crowd_faces  INTEGER NOT NULL DEFAULT 0 CHECK (crowd_faces >= 0),
    file_path    TEXT,
    problem      TEXT,
    checked_at   TEXT NOT NULL
);

-- Fan Highlight (v10): each fan's latest recap. Not in `edits`, so the Artist Studio never sees one.
CREATE TABLE IF NOT EXISTS fan_highlights (
    fan_id       INTEGER PRIMARY KEY REFERENCES fans(id) ON DELETE CASCADE,
    id           TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL CHECK (status IN ('rendering', 'ready', 'failed')),
    clip_ids     TEXT NOT NULL DEFAULT '[]',
    render_path  TEXT,
    duration_s   REAL,
    safety_json  TEXT,
    error        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- Rewards store (v10, simulated rewards): what a fan spent points on. The points themselves stay in `points`.
CREATE TABLE IF NOT EXISTS reward_claims (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fan_id      INTEGER NOT NULL REFERENCES fans(id) ON DELETE CASCADE,
    reward_id   TEXT NOT NULL,
    price       INTEGER NOT NULL CHECK (price > 0),
    created_at  TEXT NOT NULL,
    UNIQUE (fan_id, reward_id)
);

-- Venue Plan (v8): the 2D venue, loaded from venue_layout.json (venue_plan.py).
CREATE TABLE IF NOT EXISTS venues (
    show_id       TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    width_m       REAL NOT NULL,
    depth_m       REAL NOT NULL,
    outline_json  TEXT NOT NULL,
    stage_json    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS venue_zones (
    id            TEXT PRIMARY KEY,
    show_id       TEXT NOT NULL REFERENCES venues(show_id) ON DELETE CASCADE,
    zone          TEXT NOT NULL,
    polygon_json  TEXT NOT NULL,
    cx            REAL NOT NULL,
    cy            REAL NOT NULL,
    UNIQUE (show_id, zone)
);

CREATE TABLE IF NOT EXISTS wall_segments (
    id           TEXT PRIMARY KEY,
    show_id      TEXT NOT NULL REFERENCES venues(show_id) ON DELETE CASCADE,
    label        TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('stage_back', 'screen', 'side_wall', 'back_wall', 'stands_front')),
    x1           REAL NOT NULL,
    y1           REAL NOT NULL,
    x2           REAL NOT NULL,
    y2           REAL NOT NULL,
    mount_point  TEXT
);

-- 'actual': where the banner hung (the seed). 'planned': a what-if from the plan; the UI writes only these.
CREATE TABLE IF NOT EXISTS banner_placements (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id      TEXT NOT NULL REFERENCES venues(show_id) ON DELETE CASCADE,
    sponsor_id   TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('actual', 'planned')),
    segment_id   TEXT NOT NULL REFERENCES wall_segments(id) ON DELETE CASCADE,
    x            REAL NOT NULL,
    y            REAL NOT NULL,
    width_m      REAL NOT NULL,
    facing_deg   REAL NOT NULL,
    mount_point  TEXT,
    updated_at   TEXT NOT NULL,
    UNIQUE (show_id, sponsor_id, kind)
);

-- Where a clip was filmed from: estimated. There is no fan or ticket column, on purpose.
CREATE TABLE IF NOT EXISTS clip_viewpoints (
    clip_id      TEXT PRIMARY KEY REFERENCES clips(id) ON DELETE CASCADE,
    x            REAL NOT NULL,
    y            REAL NOT NULL,
    heading_deg  REAL NOT NULL,
    fov_deg      REAL NOT NULL,
    method       TEXT NOT NULL CHECK (method IN ('triangulated', 'zone_estimate')),
    error_deg    REAL,
    computed_at  TEXT NOT NULL
);

-- Which wall segments a clip's camera pointed at.
CREATE TABLE IF NOT EXISTS clip_hits (
    clip_id     TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    segment_id  TEXT NOT NULL REFERENCES wall_segments(id) ON DELETE CASCADE,
    seconds     REAL NOT NULL,
    weight      REAL NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('detected', 'modelled')),
    sponsor_id  TEXT,
    PRIMARY KEY (clip_id, segment_id)
);
CREATE INDEX IF NOT EXISTS idx_clip_hits_segment ON clip_hits(segment_id);

-- The aggregate of clip_hits per wall segment.
CREATE TABLE IF NOT EXISTS wall_exposure (
    show_id        TEXT NOT NULL REFERENCES venues(show_id) ON DELETE CASCADE,
    segment_id     TEXT NOT NULL REFERENCES wall_segments(id) ON DELETE CASCADE,
    clips          INTEGER NOT NULL,
    weighted_hits  REAL NOT NULL,
    adjusted_hits  REAL NOT NULL,
    detected_hits  REAL NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (show_id, segment_id)
);
"""

TABLES = (
    "meta", "tickets", "fans", "uploads", "upload_chunks", "clips", "passports",
    "challenges", "challenge_events", "points", "edits", "style_choices", "scan_cache",
    "clip_reviews", "artist_prefs", "venues", "venue_zones", "wall_segments", "banner_placements",
    "clip_viewpoints", "clip_hits", "wall_exposure", "face_checks", "fan_highlights", "reward_claims",
)

_CONSENT_LEVELS = "('private', 'artist_use', 'artist_license')"

# Columns added after schema v1. init_db() adds the ones a database lacks, so
# fresh databases and databases created by earlier stages end up identical.
ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("uploads", "consent_level", f"TEXT CHECK (consent_level IN {_CONSENT_LEVELS})"),
    ("uploads", "filmed_at_source", f"TEXT CHECK (filmed_at_source IN {_FILMED_AT_SOURCES})"),
    ("clips", "filmed_at_source", f"TEXT CHECK (filmed_at_source IN {_FILMED_AT_SOURCES})"),
    ("clips", "sha256", "TEXT"),
    ("passports", "consent_level",
     f"TEXT NOT NULL DEFAULT 'private' CHECK (consent_level IN {_CONSENT_LEVELS})"),
    ("passports", "uses_json", "TEXT"),
    ("points", "detail", "TEXT"),
    ("uploads", "source", f"TEXT NOT NULL DEFAULT 'upload' CHECK (source IN {UPLOAD_SOURCES!r})"),
    ("challenges", "gap_key", "TEXT"),
    # v5: Challenge Matcher (song section, sponsor budget, why a challenge closed, why it was offered).
    ("challenges", "section", "TEXT"),
    ("challenges", "budget_points", "INTEGER CHECK (budget_points IS NULL OR budget_points >= 0)"),
    ("challenges", "closed_reason", "TEXT"),
    ("challenge_events", "detail", "TEXT"),
    # v9: what was done to make an edit safe to publish (faces, AI label, provenance, subtitles).
    ("edits", "safety_json", "TEXT"),
    # v10: the leaderboard (leaderboard.py).
    ("fans", "leaderboard_visibility",
     f"TEXT NOT NULL DEFAULT 'anonymous' CHECK (leaderboard_visibility IN {LEADERBOARD_VISIBILITY!r})"),
    ("fans", "display_name", "TEXT CHECK (display_name IS NULL OR length(display_name) BETWEEN 2 AND 20)"),
)

# Indexes on columns that ADDED_COLUMNS may have just added.
_LATE_INDEXES = (
    # One active challenge per Show Pulse gap.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_challenges_active_gap ON challenges(gap_key) "
    "WHERE status = 'active' AND gap_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_challenge_events_fan_challenge ON challenge_events(fan_id, challenge_id)",
)

# Clip statuses before schema v3, mapped to the v3 pipeline. Anything not
# finished goes back to 'uploaded' and is analyzed again at the next start.
_OLD_CLIP_STATUS = "CASE status WHEN 'failed' THEN 'failed' WHEN 'rejected' THEN 'rejected' ELSE 'uploaded' END"

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------
def now_iso() -> str:
    """Current UTC time as ISO 8601 (seconds precision)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else config.settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def transaction(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Connection that commits on success, rolls back on error and always closes."""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def _use(conn: sqlite3.Connection | None, db_path: Path | str | None) -> Iterator[sqlite3.Connection]:
    if conn is not None:
        yield conn
    else:
        with transaction(db_path) as own:
            yield own


def _rebuild_old_clips_table(path: Path) -> bool:
    """Bring a clips table from an older schema to the current CHECK constraints, keeping every row.

    - before v3: old statuses are mapped to the v3 pipeline (unfinished clips go back to 'uploaded');
    - before v4: the 'synthetic' and 'ai_generated' sources are added (rows are copied as they are);
    - before v11: the 'synthetic_test' source is added.

    SQLite cannot change a CHECK constraint, so the table is rebuilt the way the
    SQLite docs describe: foreign keys off, new table, copy, drop, rename, check.
    Returns True if a rebuild happened.
    """
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)   # we issue BEGIN/COMMIT ourselves
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'clips'").fetchone()
        if row is None or "'synthetic_test'" in row["sql"]:
            return False
        before_v3 = "'passport_checked'" not in row["sql"]
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            old_cols = [r["name"] for r in conn.execute("PRAGMA table_info(clips)")]
            conn.execute("DROP TABLE IF EXISTS clips_new")
            conn.execute(f"CREATE TABLE clips_new ({_CLIPS_COLUMNS})")
            new_cols = [r["name"] for r in conn.execute("PRAGMA table_info(clips_new)")]
            cols = [c for c in new_cols if c in old_cols]
            if before_v3:
                exprs = [_OLD_CLIP_STATUS if c == "status"
                         else "CASE WHEN scan_mode IN ('mock', 'claude') THEN scan_mode END" if c == "scan_mode"
                         else c for c in cols]
            else:
                exprs = cols
            conn.execute(f"INSERT INTO clips_new ({', '.join(cols)}) SELECT {', '.join(exprs)} FROM clips")
            conn.execute("DROP TABLE clips")
            conn.execute("ALTER TABLE clips_new RENAME TO clips")
            problems = conn.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise sqlite3.IntegrityError(f"foreign key problems after rebuilding clips: {len(problems)}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return True
    finally:
        conn.close()


def _rebuild_old_style_choices(conn: sqlite3.Connection) -> bool:
    """Before v7 a choice could not be a tie: copy every row into a table that allows it."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'style_choices'").fetchone()
    if row is None or "'tie'" in row["sql"]:
        return False
    conn.execute("DROP TABLE IF EXISTS style_choices_new")
    conn.execute(f"CREATE TABLE style_choices_new ({_STYLE_CHOICES_COLUMNS})")
    conn.execute("INSERT INTO style_choices_new (id, artist, edit_a_id, edit_b_id, winner, created_at) "
                 "SELECT id, artist, edit_a_id, edit_b_id, winner, created_at FROM style_choices")
    conn.execute("DROP TABLE style_choices")
    conn.execute("ALTER TABLE style_choices_new RENAME TO style_choices")
    return True


def mark_test_clips(conn: sqlite3.Connection, data_dir: Path) -> int:
    """v11: mark the synthetic test clips (source 'synthetic_test'). Idempotent; returns how many were marked.

    The seeded ffmpeg clips had source 'synthetic'. A fan upload is a test clip when its file carries the title
    tag of scripts/make_synthetic_clip.py (the smoke flow uploads one as a fresh demo fan).
    """
    marked = conn.execute(f"UPDATE clips SET source = '{TEST_SOURCE}' WHERE source = 'synthetic'").rowcount
    from . import media                                   # late import: media is not needed to open the database
    if not media.ffmpeg_available():
        return marked
    for r in conn.execute("SELECT id, file_path FROM clips WHERE source = 'upload' AND file_path != ''").fetchall():
        path = data_dir / r["file_path"]
        if path.is_file() and media.title(path) == SYNTHETIC_TEST_TITLE:
            conn.execute(f"UPDATE clips SET source = '{TEST_SOURCE}' WHERE id = ?", (r["id"],))
            marked += 1
    return marked


def _stored_version(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    try:
        return int(row["value"]) if row else None
    except (TypeError, ValueError):
        return None


def init_db(db_path: Path | str | None = None) -> Path:
    """Create all tables (idempotent), migrate older databases and record the schema version."""
    path = Path(db_path) if db_path else config.settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with transaction(path) as conn:
        conn.executescript(SCHEMA)
        for table, column, ddl in ADDED_COLUMNS:
            existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    _rebuild_old_clips_table(path)
    with transaction(path) as conn:
        _rebuild_old_style_choices(conn)
        for statement in _CLIPS_INDEXES + _LATE_INDEXES:
            conn.execute(statement)
        stored = _stored_version(conn)
        if stored is not None and stored < 11:
            marked = mark_test_clips(conn, path.parent)
            if marked:
                logging.getLogger("afterglow.db").info("v11: %d synthetic test clips hidden from artist and fan lists", marked)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )
    return path


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------
def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def query_all(sql: str, params: Sequence[Any] | dict = (), *, conn: sqlite3.Connection | None = None,
              db_path: Path | str | None = None) -> list[dict]:
    with _use(conn, db_path) as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def query_one(sql: str, params: Sequence[Any] | dict = (), *, conn: sqlite3.Connection | None = None,
              db_path: Path | str | None = None) -> dict | None:
    with _use(conn, db_path) as c:
        return _row_to_dict(c.execute(sql, params).fetchone())


def execute(sql: str, params: Sequence[Any] | dict = (), *, conn: sqlite3.Connection | None = None,
            db_path: Path | str | None = None) -> int:
    """Run one write statement; returns the number of affected rows."""
    with _use(conn, db_path) as c:
        return c.execute(sql, params).rowcount


def _check_table(table: str) -> None:
    if table not in TABLES:
        raise ValueError(f"unknown table: {table!r}")


def _check_columns(columns: Sequence[str]) -> None:
    for col in columns:
        if not _IDENT.match(col):
            raise ValueError(f"invalid column name: {col!r}")


def insert(table: str, values: dict, *, conn: sqlite3.Connection | None = None,
           db_path: Path | str | None = None) -> int:
    """Insert one row; returns its rowid (useful for INTEGER PRIMARY KEY tables)."""
    _check_table(table)
    cols = list(values)
    _check_columns(cols)
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
    with _use(conn, db_path) as c:
        return c.execute(sql, [values[k] for k in cols]).lastrowid


def update(table: str, key_column: str, key: Any, values: dict, *, conn: sqlite3.Connection | None = None,
           db_path: Path | str | None = None) -> int:
    """Update the row where key_column = key; returns the number of rows changed."""
    _check_table(table)
    cols = list(values)
    _check_columns(cols + [key_column])
    if not cols:
        return 0
    assignments = ", ".join(f"{k} = ?" for k in cols)
    sql = f"UPDATE {table} SET {assignments} WHERE {key_column} = ?"
    with _use(conn, db_path) as c:
        return c.execute(sql, [values[k] for k in cols] + [key]).rowcount


def get(table: str, key_column: str, key: Any, *, conn: sqlite3.Connection | None = None,
        db_path: Path | str | None = None) -> dict | None:
    _check_table(table)
    _check_columns([key_column])
    return query_one(f"SELECT * FROM {table} WHERE {key_column} = ?", (key,), conn=conn, db_path=db_path)


def count(table: str, *, conn: sqlite3.Connection | None = None, db_path: Path | str | None = None) -> int:
    _check_table(table)
    row = query_one(f"SELECT COUNT(*) AS n FROM {table}", conn=conn, db_path=db_path)
    return int(row["n"]) if row else 0


def list_tables(*, conn: sqlite3.Connection | None = None, db_path: Path | str | None = None) -> list[str]:
    rows = query_all(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
        conn=conn, db_path=db_path,
    )
    return [r["name"] for r in rows]


# ---------------------------------------------------------------------------
# JSON columns
# ---------------------------------------------------------------------------
def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def loads(text: str | None, default: Any = None) -> Any:
    if text in (None, ""):
        return default
    return json.loads(text)


if __name__ == "__main__":
    config.ensure_dirs()
    created = init_db()
    print(f"Database ready: {created} ({len(list_tables())} tables)")
