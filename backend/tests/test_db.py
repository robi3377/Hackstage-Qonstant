import sqlite3

import pytest

from app import db


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


def test_init_creates_all_tables(db_path):
    tables = set(db.list_tables(db_path=db_path))
    assert set(db.TABLES) <= tables
    version = db.query_one("SELECT value FROM meta WHERE key = 'schema_version'", db_path=db_path)
    assert version["value"] == str(db.SCHEMA_VERSION)


def test_init_is_idempotent(db_path):
    db.insert("tickets", {"code": "AG-DEMO-0001", "kind": "demo", "created_at": db.now_iso()}, db_path=db_path)
    db.init_db(db_path)
    assert db.count("tickets", db_path=db_path) == 1


def _make_fan(db_path, code="AG-DEMO-0001"):
    now = db.now_iso()
    db.insert("tickets", {"code": code, "kind": "demo", "created_at": now}, db_path=db_path)
    return db.insert("fans", {"ticket_code": code, "age_group": "adult", "created_at": now}, db_path=db_path)


def test_clip_and_passport_roundtrip(db_path):
    fan_id = _make_fan(db_path)
    now = db.now_iso()
    scan = {"energy": 0.8, "sponsors_seen": ["Zentrix Energy"]}
    with db.transaction(db_path) as conn:
        db.insert("clips", {
            "id": "clip-1", "fan_id": fan_id, "source": "upload", "status": "analyzed",
            "zone": "Front-Left", "filmed_at": "2026-12-10T20:05:00+02:00", "show_offset_s": 300.0,
            "file_path": "uploads/clip-1.mp4", "song": "Glass Tide", "scan_json": db.dumps(scan),
            "scan_mode": "mock", "created_at": now, "updated_at": now,
        }, conn=conn)
        db.insert("passports", {
            "clip_id": "clip-1", "fan_id": fan_id, "consent_processing": 1, "consent_artist_use": 1,
            "age_group": "adult", "song": "Glass Tide", "music_rights": "label_catalog",
            "licensable": 1, "created_at": now, "updated_at": now,
        }, conn=conn)
    clip = db.get("clips", "id", "clip-1", db_path=db_path)
    assert clip["status"] == "analyzed" and clip["zone"] == "Front-Left"
    assert db.loads(clip["scan_json"]) == scan
    passport = db.get("passports", "clip_id", "clip-1", db_path=db_path)
    assert passport["licensable"] == 1

    assert db.update("clips", "id", "clip-1", {"status": "failed", "updated_at": db.now_iso()},
                     db_path=db_path) == 1
    assert db.get("clips", "id", "clip-1", db_path=db_path)["status"] == "failed"


def test_one_ticket_is_one_account(db_path):
    _make_fan(db_path)
    with pytest.raises(sqlite3.IntegrityError):
        db.insert("fans", {"ticket_code": "AG-DEMO-0001", "age_group": "adult", "created_at": db.now_iso()},
                  db_path=db_path)


def test_foreign_keys_and_checks_are_enforced(db_path):
    with pytest.raises(sqlite3.IntegrityError):
        db.insert("fans", {"ticket_code": "NO-SUCH-TICKET", "age_group": "adult", "created_at": db.now_iso()},
                  db_path=db_path)
    _make_fan(db_path)
    with pytest.raises(sqlite3.IntegrityError):
        db.insert("clips", {"id": "c", "source": "upload", "status": "not-a-status", "file_path": "x",
                            "created_at": db.now_iso(), "updated_at": db.now_iso()}, db_path=db_path)


def test_transaction_rolls_back_on_error(db_path):
    with pytest.raises(RuntimeError):
        with db.transaction(db_path) as conn:
            db.insert("tickets", {"code": "AG-SIM-0001", "kind": "simulated", "created_at": db.now_iso()},
                      conn=conn)
            raise RuntimeError("boom")
    assert db.count("tickets", db_path=db_path) == 0


STAGE1_CLIPS = """
CREATE TABLE clips (
    id TEXT PRIMARY KEY, fan_id INTEGER REFERENCES fans(id) ON DELETE SET NULL,
    upload_id TEXT REFERENCES uploads(id) ON DELETE SET NULL,
    source TEXT NOT NULL CHECK (source IN ('upload', 'simulated', 'asset')),
    status TEXT NOT NULL DEFAULT 'uploaded'
        CHECK (status IN ('uploaded', 'queued', 'scanning', 'scanned', 'failed', 'rejected')),
    zone TEXT, filmed_at TEXT, show_offset_s REAL, duration_s REAL, width INTEGER, height INTEGER,
    file_path TEXT NOT NULL, song TEXT, scan_json TEXT,
    scan_mode TEXT CHECK (scan_mode IN ('mock', 'claude')), scan_error TEXT, scanned_at TEXT,
    quality_score REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    filmed_at_source TEXT, sha256 TEXT
);
"""


def test_stage1_database_is_migrated_and_keeps_its_clips(tmp_path):
    """A database from stage 1 has the old clip statuses in a CHECK; init_db rebuilds the table."""
    path = tmp_path / "old.db"
    db.init_db(path)
    conn = sqlite3.connect(path, isolation_level=None)     # turn the fresh clips table back into the stage 1 one
    conn.execute("DROP TABLE clips")
    conn.executescript(STAGE1_CLIPS)
    conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    conn.close()
    fan_id = _make_fan(path)
    now = db.now_iso()
    for clip_id, status in (("c-up", "uploaded"), ("c-scan", "scanning"), ("c-fail", "failed")):
        db.insert("clips", {"id": clip_id, "fan_id": fan_id, "source": "upload", "status": status,
                            "file_path": f"uploads/{clip_id}.mp4", "song": "Glass Tide", "sha256": "ab" * 32,
                            "filmed_at_source": "file_metadata", "created_at": now, "updated_at": now},
                  db_path=path)
    db.insert("passports", {"clip_id": "c-up", "fan_id": fan_id, "age_group": "adult", "created_at": now,
                            "updated_at": now}, db_path=path)

    db.init_db(path)

    rows = {r["id"]: r for r in db.query_all("SELECT * FROM clips", db_path=path)}
    assert {k: r["status"] for k, r in rows.items()} == {"c-up": "uploaded", "c-scan": "uploaded", "c-fail": "failed"}
    assert rows["c-up"]["sha256"] == "ab" * 32 and rows["c-up"]["filmed_at_source"] == "file_metadata"
    assert "available_at" in rows["c-up"] and "scan_started_at" in rows["c-up"]
    assert db.get("passports", "clip_id", "c-up", db_path=path)["fan_id"] == fan_id   # reference still valid
    db.update("clips", "id", "c-up", {"status": "available", "scan_mode": "mock_fallback"}, db_path=path)
    with pytest.raises(sqlite3.IntegrityError):                                        # FK still enforced
        db.insert("passports", {"clip_id": "no-such-clip", "age_group": "adult", "created_at": now,
                                "updated_at": now}, db_path=path)
    indexes = {r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type = 'index'", db_path=path)}
    assert {"idx_clips_fan", "idx_clips_status", "idx_clips_sha256"} <= indexes
    assert db.query_one("SELECT value FROM meta WHERE key = 'schema_version'", db_path=path)["value"] == \
        str(db.SCHEMA_VERSION)
    db.init_db(path)                                                                   # idempotent
    assert db.count("clips", db_path=path) == 3


STAGE2_CLIPS_SOURCE = "source           TEXT NOT NULL CHECK (source IN ('upload', 'simulated', 'asset')),"


def test_stage2_database_gets_the_new_clip_sources_and_keeps_every_status(tmp_path):
    """A schema v3 clips table only allows upload/simulated/asset; the rebuild adds the new sources
    and must not touch statuses (an available clip stays available)."""
    path = tmp_path / "v3.db"
    db.init_db(path)
    v3_columns = db._CLIPS_COLUMNS.replace(
        f"source           TEXT NOT NULL CHECK (source IN {db.CLIP_SOURCES!r}),", STAGE2_CLIPS_SOURCE)
    assert v3_columns != db._CLIPS_COLUMNS
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("DROP TABLE clips")
    conn.execute(f"CREATE TABLE clips ({v3_columns})")
    conn.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    conn.close()
    fan_id = _make_fan(path)
    now = db.now_iso()
    for clip_id, status in (("c-ok", "available"), ("c-mid", "passport_checked"), ("c-new", "uploaded")):
        db.insert("clips", {"id": clip_id, "fan_id": fan_id, "source": "upload", "status": status,
                            "file_path": f"uploads/{clip_id}.mp4", "scan_mode": "mock_fallback",
                            "created_at": now, "updated_at": now}, db_path=path)
    with pytest.raises(sqlite3.IntegrityError):
        db.insert("clips", {"id": "c-ai", "source": "ai_generated", "file_path": "x", "created_at": now,
                            "updated_at": now}, db_path=path)

    db.init_db(path)

    rows = {r["id"]: r for r in db.query_all("SELECT * FROM clips", db_path=path)}
    assert {k: r["status"] for k, r in rows.items()} == {"c-ok": "available", "c-mid": "passport_checked",
                                                          "c-new": "uploaded"}
    assert rows["c-ok"]["scan_mode"] == "mock_fallback"
    for source in ("synthetic", "ai_generated", "synthetic_test"):
        db.insert("clips", {"id": f"c-{source}", "source": source, "file_path": "x", "created_at": now,
                            "updated_at": now}, db_path=path)
    upload_cols = {r["name"] for r in db.query_all("PRAGMA table_info(uploads)", db_path=path)}
    challenge_cols = {r["name"] for r in db.query_all("PRAGMA table_info(challenges)", db_path=path)}
    assert "source" in upload_cols and "gap_key" in challenge_cols
    assert {"section", "budget_points", "closed_reason"} <= challenge_cols                     # v5
    assert "detail" in {r["name"] for r in db.query_all("PRAGMA table_info(challenge_events)", db_path=path)}
    assert db.query_one("SELECT value FROM meta WHERE key = 'schema_version'", db_path=path)["value"] == \
        str(db.SCHEMA_VERSION)


def test_helpers_reject_unknown_tables_and_bad_columns(db_path):
    with pytest.raises(ValueError):
        db.insert("not_a_table", {"a": 1}, db_path=db_path)
    with pytest.raises(ValueError):
        db.insert("tickets", {"code; DROP TABLE fans": "x"}, db_path=db_path)
