"""Venue Plan: geometry, viewpoints, wall hits, banner estimates, suggestions, privacy."""

import json
import math
import sqlite3
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import brand_view, config, db, seed, show_pulse, venue_plan
from app.main import app
from app.show_pulse import PulseClip
from conftest import isolated_data, seeded_copy

VENUE = venue_plan.layout()
BANNERS = {b.sponsor_id: b for b in VENUE.banners}
NAMES = {s["id"]: s["name"] for s in config.SPONSORS}


@pytest.fixture(scope="module")
def show(seeded_template, tmp_path_factory):
    """The seeded show with its venue plan (read only: tests that write use their own copy)."""
    with seeded_copy(seeded_template, tmp_path_factory.mktemp("venue")) as path:
        venue_plan.ensure()
        yield path


@pytest.fixture()
def own_show(seeded_template, tmp_path):
    with seeded_copy(seeded_template, tmp_path) as path:
        venue_plan.ensure()
        yield path


def wall(x1, y1, x2, y2):
    return [x1, y1, x2, y2]


DOWN = wall(0, 0, 10, 0)            # at the top of the plan, facing the audience


def sighting(name, position="top-center"):
    return {"sponsor": name, "area_pct": 4.0, "position": position, "time_ranges": [{"start_s": 0, "end_s": 6}]}


def clip(cid, zone="Stands", start=300.0, seconds=6, sponsors=(), energy=0.5, fan=1):
    return PulseClip(id=cid, fan_id=fan, zone=zone, song=None, start_s=start, duration_s=seconds, source="simulated",
                     energy=tuple([energy] * seconds), sponsors=tuple(sponsors))


def small_model(viewpoints, clips=None, venue=VENUE, actual=None):
    """A model over hand-made viewpoints {id: (x, y, heading)}."""
    clips = clips or [clip(cid, fan=i) for i, cid in enumerate(viewpoints)]
    rows = {cid: {"x": x, "y": y, "heading_deg": h} for cid, (x, y, h) in viewpoints.items()}
    return venue_plan.build_model(clips, rows, actual or BANNERS, venue)


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------
def test_ray_meets_a_wall():
    walls = np.array([DOWN], float)
    idx, dist = venue_plan.first_hit([5, 20, 5, 5], [5, 5, 5, 5], [0, 0, 90, 180], walls)
    assert idx.tolist() == [0, -1, -1, -1]           # hit, misses past the end, parallel, looking away
    assert dist[0] == pytest.approx(5) and np.isinf(dist[1:]).all()
    _, slanted = venue_plan.first_hit([5], [5], [30], walls)
    assert slanted[0] == pytest.approx(5 / math.cos(math.radians(30)))


def test_the_first_wall_wins_and_walls_are_seen_from_their_front_only():
    walls = np.array([DOWN, wall(0, 3, 10, 3)], float)
    idx, dist = venue_plan.first_hit([5], [5], [0], walls)
    assert idx[0] == 1 and dist[0] == pytest.approx(2)
    behind = np.array([DOWN, wall(10, 3, 0, 3)], float)     # the nearer wall faces the other way
    idx, dist = venue_plan.first_hit([5], [5], [0], behind)
    assert idx[0] == 0 and dist[0] == pytest.approx(5)


def test_layout_matches_the_rest_of_the_app():
    assert list(VENUE.zones) == config.ZONES
    assert {b.sponsor_id for b in VENUE.banners} == {s["id"] for s in config.SPONSORS}
    assert 10 <= len(VENUE.mounts) <= 14
    assert {s.kind for s in VENUE.segments} == {"stage_back", "screen", "side_wall", "back_wall", "stands_front"}
    lengths = [math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in VENUE.segments]
    assert min(lengths) > 1.5 and max(lengths) < 2.5
    for m in VENUE.mounts:                             # every mount hangs on its wall and faces the room
        s = VENUE.segment(m.segment_id)
        assert abs(float(venue_plan.wrap(m.facing_deg - s.facing_deg))) < 1e-6
    assert BANNERS["zentrix"].x < VENUE.stage_center[0] < BANNERS["quilla"].x          # as the seeded clips show them
    for z, (cx, cy) in ((z, VENUE.center(z)) for z in VENUE.zones):
        assert venue_plan.inside(VENUE.zones[z], cx, cy)


def test_a_banner_counts_only_in_view_from_the_front_and_closer_is_more():
    m = small_model({"a": (20, 20, 0)})
    assert m.weights(20, 6.5, 180)[0] > 0
    assert m.weights(20, 23, 180)[0] == 0              # behind the camera
    assert m.weights(20, 6.5, 0)[0] == 0               # facing away
    assert m.weights(20, 6.5, 90)[0] == 0              # edge-on
    half = venue_plan.FOV_DEG / 2
    inside_x = 20 + 18 * math.tan(math.radians(half - 1))
    outside_x = 20 + 18 * math.tan(math.radians(half + 1))
    assert m.weights(inside_x, 2, 180)[0] > 0 and m.weights(outside_x, 2, 180)[0] == 0      # 66 degrees
    assert m.weights(20, 2, 180)[0] == 0               # hidden behind the screen
    near, far = small_model({"a": (20, 12, 0)}), small_model({"a": (20, 28, 0)})
    assert near.weights(20, 6.5, 180)[0] > far.weights(20, 6.5, 180)[0] > 0


def test_ray_weight_is_seconds_centrality_size_energy():
    assert venue_plan.ray_weight(8, 0, 0, 0.5) == pytest.approx(4.0)
    assert venue_plan.ray_weight(8, 0, 15, 0.5) == pytest.approx(2.0)                        # 15 m: half
    assert venue_plan.ray_weight(8, 60, 0, 0.5) == pytest.approx(2.0)                        # cos 60
    assert venue_plan.ray_weight(8, 120, 0, 0.5) == 0


# ---------------------------------------------------------------------------
# Viewpoints
# ---------------------------------------------------------------------------
def frame_x(x, y, heading, banner):
    return float(venue_plan.wrap(venue_plan.bearing(x, y, banner.x, banner.y) - heading)) / venue_plan.FOV_DEG + 0.5


def synthetic_clips(n, max_off_stage, seed_, banners_seen):
    """Clips at a known point and heading: (zone, heading, sightings with their exact place in the frame)."""
    rng = np.random.default_rng(seed_)
    out = []
    while len(out) < n:
        zone = config.ZONES[rng.integers(len(config.ZONES))]
        grid = venue_plan.zone_grid(VENUE, zone)
        x, y = grid[rng.integers(len(grid))]
        heading = float(venue_plan.bearing(x, y, *VENUE.stage_center)) + rng.uniform(-max_off_stage, max_off_stage)
        seen = [(b.x, b.y, frame_x(x, y, heading, b)) for b in BANNERS.values()]
        seen = [s for s in seen if 0 <= s[2] <= 1]
        if len(seen) == banners_seen:
            out.append((zone, heading, seen))
    return out


def recovered(clips):
    errors = []
    for i, (zone, heading, seen) in enumerate(clips):
        vp = venue_plan.triangulate(VENUE, zone, seen, f"synthetic-{i}")
        assert vp.method == "triangulated" and vp.error_deg <= 2
        assert venue_plan.inside(VENUE.zones[zone], vp.x, vp.y)                       # always in the right zone
        errors.append(abs(float(venue_plan.wrap(vp.heading_deg - heading))))
    return np.array(errors)


def test_two_banners_recover_the_heading_of_most_clips():
    """Two bearings cannot fix three unknowns (x, y, heading): a curve of points fits equally well, and the
    tie-break assumes a clip looks near the stage. So "within 3 degrees" holds for most clips, not for each."""
    errors = recovered(synthetic_clips(80, max_off_stage=10, seed_=7, banners_seen=2))
    assert np.median(errors) <= 3 and (errors <= 3).mean() >= 0.65


def test_three_banners_pin_the_heading_down():
    errors = recovered(synthetic_clips(40, max_off_stage=10, seed_=8, banners_seen=3))
    assert (errors <= 3).mean() >= 0.9


def test_error_includes_how_coarsely_moment_scan_records_the_position():
    c = clip("a", "Back-Left", sponsors=[sighting("Zentrix Energy", "top-left"), sighting("Lunora Mobile", "top-center")])
    vp = venue_plan.locate(c, VENUE, BANNERS)
    assert vp.method == "triangulated" and vp.error_deg >= venue_plan.CELL_READING_DEG - 0.1
    assert [venue_plan.x_in_frame(p) for p in ("top-left", "center", "middle-right", None)] == \
        pytest.approx([1 / 6, 1 / 2, 5 / 6, 1 / 2])


def test_without_a_sighting_the_point_is_in_the_zone_and_never_moves():
    for zone in config.ZONES:
        for i in range(10):
            c = clip(f"{zone}-{i}", zone)
            vp = venue_plan.locate(c, VENUE, BANNERS)
            assert vp.method == "zone_estimate" and vp.error_deg is None
            assert venue_plan.inside(VENUE.zones[zone], vp.x, vp.y)
            assert vp == venue_plan.locate(c, VENUE, BANNERS)
            assert float(venue_plan.wrap(vp.heading_deg - venue_plan.bearing(vp.x, vp.y, *VENUE.stage_center))) == \
                pytest.approx(0, abs=0.1)
    assert venue_plan.locate(clip("x", "Backstage"), VENUE, BANNERS) is None


# ---------------------------------------------------------------------------
# Hits and the aggregate
# ---------------------------------------------------------------------------
def test_clip_hits_follow_the_rays():
    c = clip("a", "Stands", seconds=8, energy=0.5)
    vp = venue_plan.Viewpoint(20.0, 26.0, 0.0, "zone_estimate")
    rays = venue_plan.cast_rays(vp, VENUE)
    assert len(rays) == venue_plan.RAYS and rays[4]["segment_id"].startswith("screen")         # straight ahead
    assert not any(r["segment_id"].startswith("stands-front") for r in rays)                   # they look over it
    hits = {h.segment_id: h for h in venue_plan.clip_hits(c, vp, VENUE, BANNERS)}
    assert set(hits) == {r["segment_id"] for r in rays}
    for sid, h in hits.items():
        expected = sum(float(venue_plan.ray_weight(8, r["offset_deg"], r["distance_m"], 0.5)) for r in rays if r["segment_id"] == sid)
        assert h.weight == pytest.approx(expected) and h.seconds == 8 and h.source == "modelled" and h.sponsor_id is None


def test_wall_exposure_is_the_sum_of_the_hits(show):
    hits = db.query_all("SELECT * FROM clip_hits")
    rows = {r["segment_id"]: r for r in db.query_all("SELECT * FROM wall_exposure")}
    assert hits and set(rows) == {h["segment_id"] for h in hits}
    for sid, r in rows.items():
        mine = [h for h in hits if h["segment_id"] == sid]
        assert r["clips"] == len({h["clip_id"] for h in mine})
        assert r["weighted_hits"] == pytest.approx(sum(h["weight"] for h in mine), abs=1e-3)
        assert r["detected_hits"] == pytest.approx(sum(h["weight"] for h in mine if h["source"] == "detected"), abs=1e-3)
        assert 0 < r["adjusted_hits"] <= r["weighted_hits"] + 1e-6


def test_every_counting_clip_is_on_the_plan_once(show):
    assert {r["clip_id"] for r in db.query_all("SELECT clip_id FROM clip_viewpoints")} == {c.id for c in show_pulse.load_clips()}
    assert venue_plan.ensure() == 0                                      # nothing left to do


def test_a_detected_hit_is_only_where_that_banner_hangs(show):
    detected = db.query_all("SELECT h.*, c.scan_json FROM clip_hits h JOIN clips c ON c.id = h.clip_id WHERE h.source = 'detected'")
    assert detected
    for h in detected:
        assert h["segment_id"] == BANNERS[h["sponsor_id"]].segment_id
        assert NAMES[h["sponsor_id"]] in {s["sponsor"] for s in json.loads(h["scan_json"])["sponsors"]}
    for c in show_pulse.load_clips():                                    # and every sighting has its hit
        want = {b.sponsor_id for b, _ in venue_plan.seen_banners(c, BANNERS)}
        assert {h["sponsor_id"] for h in detected if h["clip_id"] == c.id} == want
    assert all(h["sponsor_id"] is None for h in db.query_all("SELECT sponsor_id FROM clip_hits WHERE source = 'modelled'"))


def _exposure():
    return {r["segment_id"]: {k: r[k] for k in ("clips", "weighted_hits", "adjusted_hits", "detected_hits")}
            for r in db.query_all("SELECT * FROM wall_exposure")}


def _film(index, zone, start, seconds=6.0):
    profile = next(p for p in seed.ensure_simulated_fans() if p["zone"] == zone and not seed.is_held(p))
    item = {"id": f"venue-test-{index}", "index": 900_000 + index, "zone": zone, "start_s": start, "duration_s": seconds}
    assert seed.insert_virtual_clip(item, profile)
    return item["id"]


def test_a_new_clip_updates_only_the_segments_it_hits(own_show):
    a, _ = seed.section_window("Glass Tide", "chorus 1")                 # a moment nobody filmed from Back-Left
    before = _exposure()
    cid = _film(1, "Back-Left", a + 3.0)
    changed = venue_plan.on_clip_available(cid)
    after = _exposure()
    mine = {r["segment_id"] for r in db.query_all("SELECT segment_id FROM clip_hits WHERE clip_id = ?", (cid,))}
    assert mine and set(changed) == mine
    for sid in set(before) | set(after):
        if sid in mine:
            assert after[sid]["clips"] == before.get(sid, {"clips": 0})["clips"] + 1
        else:
            assert after[sid] == before[sid]


def test_a_second_clip_of_the_same_moment_shares_the_adjusted_hits(own_show):
    """The raw columns change only where the new clip points; the divisor of its zone and moment grew for all."""
    a, _ = seed.section_window("Glass Tide", "chorus 1")
    venue_plan.on_clip_available(_film(1, "Back-Left", a + 3.0))
    before = _exposure()
    second = _film(2, "Back-Left", a + 12.0)
    venue_plan.on_clip_available(second)
    after = _exposure()
    mine = {r["segment_id"] for r in db.query_all("SELECT segment_id FROM clip_hits WHERE clip_id = ?", (second,))}
    for sid in set(after) - mine:
        assert all(after[sid][k] == before[sid][k] for k in ("clips", "weighted_hits", "detected_hits"))
        assert after[sid]["adjusted_hits"] <= before[sid]["adjusted_hits"]
    full = venue_plan.aggregate(show_pulse.load_clips(), db.query_all("SELECT * FROM clip_hits"))
    assert after == full                                                 # the same as computing everything again


def test_a_held_clip_never_reaches_the_plan(own_show):
    held = next(p for p in seed.ensure_simulated_fans() if seed.is_held(p))
    item = {"id": "venue-held", "index": 900_100, "zone": held["zone"], "start_s": 300.0, "duration_s": 6.0}
    seed.insert_virtual_clip(item, held)
    before = _exposure()
    assert venue_plan.on_clip_available("venue-held") == [] and _exposure() == before
    assert db.get("clip_viewpoints", "clip_id", "venue-held") is None


# ---------------------------------------------------------------------------
# Banner model
# ---------------------------------------------------------------------------
def test_a_wall_no_clip_points_at_gives_nothing(show):
    m = venue_plan.model()
    filmed = {r["segment_id"] for r in db.query_all("SELECT segment_id FROM wall_exposure")}
    assert not any(s.kind == "back_wall" and s.id in filmed for s in VENUE.segments)
    for sid in BANNERS:
        assert venue_plan.estimate(m, sid, 19, 30, 0)["points"] == 0


def test_calibration_brings_the_actual_position_to_what_brand_view_measured(show):
    m = venue_plan.model()
    observed = {s["id"]: s["adjusted"] for s in brand_view.compute()["sponsors"]}
    for sid, b in m.actual.items():
        e = venue_plan.estimate(m, sid, b.x, b.y, b.facing_deg)
        assert e["points"] == pytest.approx(observed[sid], rel=0.10)
        assert e["delta"] == 0
        assert venue_plan.SCALE_RANGE[0] <= m.scale[sid] <= venue_plan.SCALE_RANGE[1]
        fit = m.fit(sid)
        assert 0 < fit["observed_share"] <= 1 and 0 < fit["model_share"] <= 1


def test_the_scale_is_clamped():
    logo = [sighting("Zentrix Energy", "top-left")]
    clips = [clip("a", "Back-Left", sponsors=logo)]
    m = small_model({"a": (14, 19, 0)}, clips)
    m.observed = {"zentrix": 1000.0, "lunora": 0.001, "quilla": 0.0}
    m.calibrate()
    assert m.scale["zentrix"] <= venue_plan.SCALE_RANGE[1] and m.scale["lunora"] == venue_plan.SCALE_RANGE[0]
    assert m.scale["quilla"] == 1.0                                       # never seen: nothing to calibrate on


def test_an_empty_show_does_not_break_the_plan(tmp_path):
    with isolated_data(tmp_path), TestClient(app) as client:
        body = client.get("/api/venue").json()
        assert body["clips"] == 0 and len(body["banners"]) == 3 and all(b["points"] == 0 for b in body["banners"])
        assert client.get("/api/venue/viewpoints").json() == {"viewpoints": [], "hidden": 0}
        s = client.get("/api/venue/suggestions").json()
        assert not any(x["move"] for x in s["suggestions"]) and s["challenge"] is None
        est = client.post("/api/venue/estimate", json={"sponsor_id": "lunora", "x": 11, "y": 2, "facing_deg": 180})
        assert est.status_code == 200 and est.json()["points"] == 0


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------
def test_suggestions_use_free_mounts_and_need_a_real_gain(show, monkeypatch):
    m = venue_plan.model()
    out = venue_plan.suggestions(m, {})["suggestions"]
    assert {s["sponsor_id"] for s in out} == set(BANNERS)
    moves = [s for s in out if s["move"]]
    actual = {b.mount_point for b in BANNERS.values()}
    assert len({s["mount_point"] for s in moves}) == len(moves)           # never the same spot twice
    for s in moves:
        assert s["mount_point"] not in actual and s["delta_share"] >= venue_plan.MIN_GAIN
        assert s["points"] == pytest.approx(venue_plan.estimate(m, s["sponsor_id"], s["x"], s["y"], s["facing_deg"])["points"])
        assert f"{abs(round(s['delta'])):,} adjusted points (simulated estimate)" in s["sentence"]
    monkeypatch.setattr(venue_plan, "MIN_GAIN", 50.0)
    none = venue_plan.suggestions(m, {})["suggestions"]
    assert not any(s["move"] for s in none) and all(s["mount_point"] is None and s["sentence"] for s in none)


def test_a_planned_banner_blocks_its_spot_for_the_others(show):
    m = venue_plan.model()
    first = next((s for s in venue_plan.suggestions(m, {})["suggestions"] if s["move"]), None)
    if first is None:
        pytest.skip("no move helps in this show")
    other = next(sid for sid in BANNERS if sid != first["sponsor_id"])
    k = VENUE.mount(first["mount_point"])
    planned = {other: venue_plan.Banner(other, k.x, k.y, k.facing_deg, k.segment_id, k.id, 3)}
    again = venue_plan.suggestions(m, planned)["suggestions"]
    assert next(s for s in again if s["sponsor_id"] == first["sponsor_id"])["mount_point"] != first["mount_point"]


def test_a_sponsor_that_loses_its_spot_to_another_is_told_so(show, monkeypatch):
    """Two sponsors want the same mount: the bigger gain gets it, and the other one's sentence says why."""
    m = venue_plan.model()
    k = VENUE.mount("stage-inner-left")
    gains = {"zentrix": 1.2, "quilla": 1.3, "lunora": 0.5}
    def points(sid, x, y, facing):
        b = m.actual[sid]
        value = 100.0 if (x, y) == (b.x, b.y) else 100.0 * gains[sid] if (x, y) == (k.x, k.y) else 50.0
        return np.full(len(m.ids), value / len(m.ids))
    monkeypatch.setattr(m, "points", points)
    rows = {s["sponsor_id"]: s for s in venue_plan.suggestions(m, {})["suggestions"]}
    assert rows["quilla"]["move"] and rows["quilla"]["mount_point"] == k.id
    assert not rows["zentrix"]["move"] and "goes to Quilla" in rows["zentrix"]["sentence"]
    assert rows["lunora"]["sentence"] == "Lunora is already on the most-filmed segment it can use."


def test_banners_do_not_swap_sides_when_staying_gives_more_in_total(show, monkeypatch):
    """Quilla's single best spot is on the far side, but both sponsors together gain more on their own sides."""
    m = venue_plan.model()
    left, right = VENUE.mount("stage-inner-left"), VENUE.mount("stage-inner-right")
    table = {("quilla", left.x): 121.8, ("quilla", right.x): 117.6, ("zentrix", left.x): 119.6, ("zentrix", right.x): 115.3}

    def points(sid, x, y, facing):
        b = m.actual[sid]
        value = 100.0 if (x, y) == (b.x, b.y) else table.get((sid, x), 50.0) if y == left.y else 50.0
        return np.full(len(m.ids), value / len(m.ids))
    monkeypatch.setattr(m, "points", points)
    rows = {s["sponsor_id"]: s["mount_point"] for s in venue_plan.suggestions(m, {})["suggestions"]}
    assert rows == {"zentrix": left.id, "quilla": right.id, "lunora": None}


def test_the_challenge_flag_names_a_zone_with_gaps_and_its_challenge(show):
    flag = venue_plan.suggestions(venue_plan.model(), {})["challenge"]
    gaps = [g for g in show_pulse.compute()["gaps"] if g["zone"] == flag["zone"]]
    assert flag["gaps"] == len(gaps) > 0 and flag["gain"] > 0
    assert flag["challenge"] and flag["zone"] in flag["challenge"]
    ch = db.get("challenges", "id", flag["challenge_id"])
    assert ch["status"] == "active" and ch["gap_key"] == gaps[0]["key"]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(own_show):
    with TestClient(app) as c:
        yield c


def _dump(path):
    con = sqlite3.connect(path / "afterglow.db")
    try:
        return "\n".join(con.iterdump())
    finally:
        con.close()


ESTIMATE = {"sponsor_id": "lunora", "x": 25.0, "y": 2.0, "facing_deg": 180.0}


def test_layers_do_not_change_any_number_and_reads_write_nothing(client, own_show):
    def numbers():
        return (client.get("/api/venue").json(), client.get("/api/venue/suggestions").json(),
                client.post("/api/venue/estimate", json=ESTIMATE).json())
    before, stored = numbers(), _dump(own_show)
    points = client.get("/api/venue/viewpoints").json()["viewpoints"]
    for p in points[:10]:
        assert client.get(f"/api/venue/clips/{p['clip_id']}/hits").status_code == 200
    assert numbers() == before
    assert _dump(own_show) == stored                                      # no GET and no estimate wrote anything


def test_estimate_answers_fast_and_checks_its_input(client):
    body = client.post("/api/venue/estimate", json=ESTIMATE).json()
    assert body["delta"] == pytest.approx(body["points"] - body["actual_points"], abs=0.11)
    assert sum(z["points"] for z in body["by_zone"]) == pytest.approx(body["points"], abs=0.5)
    assert body["segment"] == "Stage wall 13" and body["taken_by"] is None
    times = []
    for i in range(20):
        t = time.perf_counter()
        client.post("/api/venue/estimate", json={**ESTIMATE, "x": 12 + i / 2})
        times.append(time.perf_counter() - t)
    assert sorted(times)[10] < 0.05
    assert client.post("/api/venue/estimate", json={**ESTIMATE, "x": 11}).json()["taken_by"] == "zentrix"
    assert client.post("/api/venue/estimate", json={**ESTIMATE, "sponsor_id": "nobody"}).status_code == 404
    assert client.post("/api/venue/estimate", json={"sponsor_id": "lunora"}).status_code == 422


def test_planned_positions_never_touch_the_actual_ones(client):
    def rows(kind):
        return db.query_all("SELECT * FROM banner_placements WHERE kind = ? ORDER BY sponsor_id", (kind,))
    actual, start = rows("actual"), client.get("/api/venue").json()
    assert len(actual) == 3 and rows("planned") == []
    put = client.put("/api/venue/planned/zentrix", json={"x": 15, "y": 2, "facing_deg": 180, "mount_point": "stage-inner-left"})
    assert put.status_code == 200, put.text
    assert put.json()["kind"] == "planned" and put.json()["place"] == "the stage wall left of the screen"
    assert client.put("/api/venue/planned/zentrix", json={"x": 13.1, "y": 2.1, "facing_deg": 180}).json()["x"] == 13.1
    assert rows("actual") == actual and len(rows("planned")) == 1
    kinds = [(b["sponsor_id"], b["kind"]) for b in client.get("/api/venue").json()["banners"]]
    assert ("zentrix", "planned") in kinds and len(kinds) == 4
    assert client.delete("/api/venue/planned").json() == {"deleted": 1}
    assert rows("actual") == actual and client.get("/api/venue").json() == start


def test_planned_positions_must_hang_on_a_free_wall(client):
    put = lambda sponsor, **body: client.put(f"/api/venue/planned/{sponsor}", json={"facing_deg": 180, **body})   # noqa: E731
    assert put("zentrix", x=20, y=15).status_code == 422                  # in the middle of the room
    assert put("zentrix", x=15, y=2, facing_deg=0).status_code == 422     # facing the wall
    assert put("zentrix", x=15, y=2, mount_point="nowhere").status_code == 422
    assert put("nobody", x=15, y=2).status_code == 404
    res = put("zentrix", x=29, y=2, mount_point="stage-right")
    assert res.status_code == 409 and "Quilla" in res.json()["detail"]
    assert put("zentrix", x=27.5, y=2).status_code == 409                 # it would overlap Quilla's banner
    assert db.count("banner_placements") == 3


def test_a_clip_shows_what_it_saw(client):
    points = client.get("/api/venue/viewpoints").json()["viewpoints"]
    seen = {"triangulated": None, "zone_estimate": None}
    for p in points:
        if seen[p["method"]] is None:
            seen[p["method"]] = client.get(f"/api/venue/clips/{p['clip_id']}/hits").json()
    t, z = seen["triangulated"], seen["zone_estimate"]
    assert len(t["rays"]) == venue_plan.RAYS and t["banners_seen"] >= 1
    assert any(h["source"] == "detected" for h in t["hits"]) and "(detected)" in t["saw"]
    assert z["position"] == "Position: estimated from the zone." and "(detected)" not in z["saw"]
    assert z["banners_seen"] == 0 and z["thumb_url"] is None              # a simulated clip has no video
    assert client.get("/api/venue/clips/nope/hits").status_code == 404
    assert client.get(f"/api/venue/clips/{z['clip_id']}/thumb").status_code == 404


def test_position_sentences_say_how_sure_they_are():
    assert venue_plan._position("zone_estimate", None, 0) == "Position: estimated from the zone."
    assert venue_plan._position("triangulated", 7.4, 2) == "Position: triangulated from 2 banners, error about 7 degrees."
    one = venue_plan._position("triangulated", 6.4, 1)
    assert "one banner" in one and "estimated" in one and "degrees" not in one       # one bearing cannot give a spot


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------
def test_nothing_on_the_plan_says_who_filmed(client):
    tickets = [r["code"] for r in db.query_all("SELECT code FROM tickets")]
    points = client.get("/api/venue/viewpoints").json()
    texts = [json.dumps(points), client.get("/api/venue").text, client.get("/api/venue/suggestions").text,
             client.get(f"/api/venue/clips/{points['viewpoints'][0]['clip_id']}/hits").text]
    assert set(points["viewpoints"][0]) == {"clip_id", "zone", "x", "y", "heading_deg", "fov_deg", "method", "song", "time_s"}
    for text in texts:
        assert "fan_id" not in text and "ticket" not in text.lower() and not any(t in text for t in tickets)
    for table in ("clip_viewpoints", "clip_hits", "wall_exposure"):
        columns = {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}
        assert not columns & {"fan_id", "ticket_code", "ticket"}


def test_zones_under_k_fans_and_private_clips_stay_out(client):
    clips = show_pulse.load_clips()
    fans = {z: len({c.fan_id for c in clips if c.zone == z}) for z in config.ZONES}
    assert fans["Back-Right"] == 4                                        # the seed's small zone
    body = client.get("/api/venue/viewpoints").json()
    shown = {p["clip_id"] for p in body["viewpoints"]}
    private = {r["clip_id"] for r in db.query_all("SELECT clip_id FROM passports WHERE consent_artist_use = 0")}
    small = {c.id for c in clips if c.zone == "Back-Right"}
    assert shown == {c.id for c in clips} - private - small
    assert body["hidden"] == len(clips) - len(shown)
    for cid in (next(iter(small)), next(iter(private & {c.id for c in clips}))):
        assert client.get(f"/api/venue/clips/{cid}/hits").status_code == 404


def test_no_exact_count_for_a_zone_under_k_fans(client):
    clips = show_pulse.load_clips()
    count = {z: sum(1 for c in clips if c.zone == z) for z in config.ZONES}
    zones = {z["zone"]: z for z in client.get("/api/venue").json()["zones"]}
    assert zones["Back-Right"]["clips"] is None and zones["Back-Right"]["count_text"] == "fewer than 5 fans"
    # Its partner zone gives only the shared total, so subtracting does not reveal Back-Right either.
    partner = next(z for z in zones.values() if z["clips"] is None and z["zone"] != "Back-Right")
    assert partner["count_text"] == f"{count['Back-Right'] + count[partner['zone']]} clips with Back-Right"
    assert partner["shade"] == zones["Back-Right"]["shade"]
    body = client.get("/api/venue/suggestions").json()
    sentences = [s["sentence"] for s in body["suggestions"]] + [body["challenge"]["sentence"]]
    for z in ("Back-Right", partner["zone"]):
        for s in sentences:
            assert f"{z}, where {count[z]} clips" not in s and f"% of the clips from {z}" not in s
    est = client.post("/api/venue/estimate", json=ESTIMATE).json()
    assert not any(z["zones"] == ["Back-Right"] for z in est["by_zone"])


def test_the_plan_follows_the_live_demo_and_the_version_token(client):
    before, version = client.get("/api/venue").json()["clips"], client.get("/api/pulse/version").json()["version"]
    filmed = 0
    for _ in range(6):
        r = client.post("/api/demo/live-tick?fans=8").json()
        filmed += sum(1 for e in r["events"] if e["kind"] == "completed")
    assert filmed and client.get("/api/venue").json()["clips"] == before + filmed
    assert client.get("/api/pulse/version").json()["version"] != version
