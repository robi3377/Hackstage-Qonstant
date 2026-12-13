"""Synthetic test clips (scripts/make_synthetic_clip.py) never reach the artist or a fan's recap.

They are marked with source 'synthetic_test': the seeded ffmpeg clips (source 'synthetic' before schema v11)
and any upload whose file carries the script's title tag. They stay for the tests and the smoke flow only.
"""

import dataclasses
import subprocess
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import clip_review, config, db, media, seed, style_dna
from app.main import app
from conftest import isolated_data

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
SONG = "Glass Tide"


@pytest.fixture()
def hidden(monkeypatch):
    """As on the real server: test clips are hidden (the rest of the suite shows them)."""
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, hide_test_clips=True))


def _clip(cid, source, rel, now):
    return {"id": cid, "source": source, "status": "available", "file_path": rel, "created_at": now, "updated_at": now}


@needs_ffmpeg
def test_the_v11_migration_marks_seeded_and_tagged_clips_once(tmp_path, synth):
    with isolated_data(tmp_path / "data") as data:
        (data / "uploads").mkdir(exist_ok=True)
        tagged = data / "uploads" / "tagged.mp4"
        synth.make_clip(tagged, duration=1, width=64, height=112, fps=12)
        plain = data / "uploads" / "plain.mp4"                 # the same video without its metadata: a fan's own
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tagged), "-map_metadata", "-1", "-c", "copy",
                        str(plain)], check=True)
        assert media.title(tagged) == db.SYNTHETIC_TEST_TITLE and media.title(plain) == ""
        now = db.now_iso()
        for row in (_clip("seeded", "synthetic", "synthetic/x.mp4", now), _clip("tagged", "upload", "uploads/tagged.mp4", now),
                    _clip("plain", "upload", "uploads/plain.mp4", now), _clip("ai", "ai_generated", "x.mp4", now),
                    _clip("virtual", "simulated", "", now)):
            db.insert("clips", row)
        db.execute("UPDATE meta SET value = '10' WHERE key = 'schema_version'")

        db.init_db()
        sources = {r["id"]: r["source"] for r in db.query_all("SELECT id, source FROM clips")}
        assert sources == {"seeded": "synthetic_test", "tagged": "synthetic_test", "plain": "upload",
                           "ai": "ai_generated", "virtual": "simulated"}

        db.init_db()                                              # idempotent: nothing else changes
        assert {r["id"]: r["source"] for r in db.query_all("SELECT id, source FROM clips")} == sources
        with db.transaction() as conn:
            assert db.mark_test_clips(conn, data) == 0            # run again by hand: nothing left to mark
        assert {r["id"]: r["source"] for r in db.query_all("SELECT id, source FROM clips")} == sources


@needs_ffmpeg
def test_a_test_clip_is_kept_out_of_artist_and_fan_lists(make_fan, synth, tmp_path, hidden):
    with TestClient(app) as client:
        fan = make_fan(client, zone="Back-Left")
        filmed_at = (config.show_start() + timedelta(seconds=300)).isoformat()
        path = tmp_path / "test-clip.mp4"
        synth.make_clip(path, duration=6, width=180, height=320, fps=24, sponsor="Lunora Mobile", seed=3,
                        filmed_at=filmed_at)
        made = seed.api_upload(client, fan["headers"], path, filename="test-clip.mp4", filmed_at=filmed_at,
                               zone="Back-Left", source="upload")
        assert made["source"] == "synthetic_test"
        done = seed.api_wait(client, [(fan["headers"], made["id"])], timeout_s=120)
        assert done[made["id"]]["status"] == "available" and done[made["id"]]["song"] == SONG

        # Studio: hidden from the artist; the smoke flow and tests can still ask for it.
        listed = client.get("/api/studio/clips", params={"song": SONG}).json()
        assert made["id"] not in {c["id"] for c in listed["clips"]}
        both = client.get("/api/studio/clips", params={"song": SONG, "include_test": "true"}).json()
        assert made["id"] in {c["id"] for c in both["clips"]}
        assert client.post("/api/studio/edits", json={"song": SONG, "clip_ids": [made["id"]]}).status_code == 422
        res = client.post("/api/studio/edits", json={"song": SONG, "clip_ids": [made["id"]], "max_seconds": 6,
                                                     "include_test": True})
        assert res.status_code == 201, res.text
        edit_id = res.json()["id"]
        assert edit_id not in {e["id"] for e in client.get("/api/studio/edits").json()}
        assert edit_id not in {e["id"] for e in client.get("/api/studio/edits", params={"song": SONG}).json()}
        assert edit_id not in {p["id"] for p in client.get("/api/dashboard/posts").json()["edits"]}
        assert edit_id not in {e["id"] for e in style_dna.style_edits(SONG)}

        # Clip Review: never a card, and a decision on it is refused.
        assert made["id"] not in {r["id"] for r in clip_review._approved_rows(with_video=True)}
        queue = client.get("/api/artist/review/queue", params={"n": 20}).json()
        assert made["id"] not in {c["clip_id"] for c in queue["cards"]}
        assert client.post("/api/artist/review", json={"clip_id": made["id"], "decision": "like"}).status_code >= 400

        # The fan's recap: the test clip does not count, unless asked for.
        mine = client.get("/api/me/highlight", headers=fan["headers"]).json()
        assert mine["usable_clips"] == 0
        assert client.post("/api/me/highlight", headers=fan["headers"]).status_code == 409
        asked = client.get("/api/me/highlight", headers=fan["headers"], params={"include_test": "true"}).json()
        assert asked["usable_clips"] == 1


def test_the_setting_reads_the_environment():
    assert config.load_settings({}).hide_test_clips is True
    assert config.load_settings({"AFTERGLOW_HIDE_TEST_CLIPS": "0"}).hide_test_clips is False
    assert config.load_settings({"AFTERGLOW_HIDE_TEST_CLIPS": "yes"}).hide_test_clips is True
