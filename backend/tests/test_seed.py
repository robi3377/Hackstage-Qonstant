import json

import pytest
from fastapi.testclient import TestClient

from app import config, db, media, seed, show_pulse
from app.main import app

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
TABLES = ("tickets", "fans", "clips", "passports", "points", "uploads", "challenges", "challenge_events")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def seeded(client):
    """Seed once with 2 small synthetic clips, then again: the second run must add nothing."""
    mp = pytest.MonkeyPatch()
    mp.setattr(seed, "SYNTHETIC_SIZE", (180, 320))
    first = seed.run(synthetic=2, client=client, log=lambda *_: None)
    counts = {t: db.count(t) for t in TABLES}
    second = seed.run(synthetic=2, client=client, log=lambda *_: None)
    after = {t: db.count(t) for t in TABLES}
    mp.undo()
    return {"first": first, "second": second, "counts": counts, "after": after}


@needs_ffmpeg
def test_seed_is_idempotent(seeded):
    assert seeded["first"]["synthetic"]["added"] in (0, 2)     # 0 if an earlier test seeded already
    assert seeded["second"]["virtual_added"] == 0
    assert seeded["second"]["synthetic"]["added"] == 0
    assert seeded["after"] == seeded["counts"]


@needs_ffmpeg
def test_simulated_fans(seeded, client):
    fans = db.query_all("SELECT f.*, t.kind, t.zone FROM fans f JOIN tickets t ON t.code = f.ticket_code "
                        "WHERE f.ticket_code LIKE 'AG-SIM-%' ORDER BY f.ticket_code")
    assert [f["ticket_code"] for f in fans] == config.simulated_ticket_codes()
    assert all(f["is_simulated"] == 1 and f["kind"] == "simulated" for f in fans)
    zones = {}
    for f in fans:
        zones[f["zone"]] = zones.get(f["zone"], 0) + 1
    assert zones == seed.FANS_PER_ZONE
    assert {f["age_group"] for f in fans} == {"adult", "16to17", "under16"}
    for f in fans:                                                    # minors never chose licensing
        level = json.loads(f["permissions"])["passport"]["consent_level"]
        assert f["age_group"] == "adult" or level != "artist_license"
    code = fans[0]["ticket_code"]
    res = client.post("/api/fanlink/login", json={"ticket_code": code, "password": seed.simulated_fan_password(code)})
    assert res.status_code == 200 and res.json()["fan"]["is_simulated"] is True
    res = client.post("/api/fanlink/register", json={"ticket_code": code, "password": "x" * 10, "birth_year": 1990,
                                                     "zone": "Stands"})
    assert res.status_code in (403, 409)


@needs_ffmpeg
def test_virtual_clips_are_labeled_simulated_and_leave_the_designed_gaps(seeded):
    plan = seed.virtual_plan()
    rows = db.query_all("SELECT * FROM clips WHERE id IN (%s)" % ",".join("?" * len(plan)), [p["id"] for p in plan])
    cells = len(config.song_sections()) * len(config.ZONES) - len(seed.BLIND_CELLS)
    assert len(rows) == len(plan) == cells + seed.EXTRA_VIRTUAL_CLIPS + 2              # + the held fan's two
    for r in rows:
        assert r["source"] == "simulated" and r["status"] == "available" and r["file_path"] == ""
        assert r["filmed_at_source"] == "simulated"
        meta = json.loads(r["scan_json"])["_meta"]
        assert meta["virtual"] is True and meta["simulated"] is True and meta["label"] == "Simulated analysis"
        assert meta["ai_label"] == config.AI_LABEL
    points = db.query_one("SELECT COUNT(*) AS n FROM points WHERE clip_id IN (%s)" % ",".join("?" * len(plan)),
                          [p["id"] for p in plan])
    assert points["n"] == len(plan)

    held = next(p for p in seed.fan_profiles() if seed.is_held(p))
    held_ids = {p["id"] for p in plan if p["ticket_code"] == held["ticket_code"]}
    counted = show_pulse.load_clips()
    assert held_ids and not held_ids & {c.id for c in counted}            # held clips never count

    seeded_fans = {r["id"] for r in db.query_all("SELECT id FROM fans WHERE is_simulated = 1")}
    mine = [c for c in counted if c.fan_id in seeded_fans and c.source in ("simulated", "synthetic", "synthetic_test")]
    pulse = show_pulse.compute(mine)
    gaps = {g["key"] for g in pulse["gaps"]}
    designed = {show_pulse.gap_key(z, s, section) for z, s, section in seed.BLIND_CELLS}
    assert gaps == designed
    assert [g["label"] for g in pulse["gaps"]][0] == "Afterglow final chorus"           # the encore ranks first
    labels = [g["label"] for g in pulse["zone_groups"]]
    assert "Back-Left + Back-Right" in labels and "Back-Right" not in labels           # 4 fans: merged (k=5)


@needs_ffmpeg
def test_fans_film_their_favorite_songs_more_and_sponsors_have_challenges(seeded):
    by_ticket = {p["ticket_code"]: p for p in seed.fan_profiles()}
    fav = other = 0
    for item in seed.virtual_plan():
        song = config.song_at(item["start_s"] + item["duration_s"] / 2)
        if song:
            if song["title"] in by_ticket[item["ticket_code"]]["favorites"]:
                fav += 1
            else:
                other += 1
    assert fav / (fav + other) > 0.5                                    # 2 of 5 songs, filmed more than half the time
    rows = db.query_all("SELECT * FROM challenges WHERE source = 'sponsor'")
    assert {r["title"] for r in rows} >= {s["title"] for s in seed.SPONSORED_CHALLENGES}
    assert all(r["budget_points"] and r["sponsor"] and r["zone"] is None for r in rows
               if r["title"] in {s["title"] for s in seed.SPONSORED_CHALLENGES})


@needs_ffmpeg
def test_synthetic_clips_went_through_the_real_pipeline(seeded):
    for item in seed.synthetic_plan(2):
        clip = seed.uploaded_clip(item["filename"], "synthetic_test")      # seeded test clips (v11)
        assert clip and clip["status"] == "available"
        row = db.get("clips", "id", clip["id"])
        assert row["zone"] == item["zone"] and row["song"] == item["song"]
        assert row["filmed_at_source"] == "simulated" and row["sha256"]
        scan = json.loads(row["scan_json"])
        assert scan["_meta"]["virtual"] is False and scan["frames"]
        assert db.get("passports", "clip_id", clip["id"])["uses_json"]


def test_show_energy_is_a_plausible_curve():
    values = [seed.show_energy(t) for t in range(config.SHOW["duration_s"])]
    assert all(0 < v <= 1 for v in values)
    peak = max(range(len(values)), key=values.__getitem__)
    assert config.song_at(peak)["title"] == "Afterglow"                  # the encore is the peak
    ballad = [v for t, v in enumerate(values) if config.song_at(t)["title"] == "Paper Comets"]
    assert max(ballad) < max(values) * 0.7


def test_real_fans_cannot_upload_demo_sources(client, make_fan):
    fan = make_fan(client)
    res = client.post("/api/uploads", headers=fan["headers"], json={
        "filename": "x.mp4", "total_bytes": 1000, "mime_type": "video/mp4", "source": "ai_generated"})
    assert res.status_code == 403
