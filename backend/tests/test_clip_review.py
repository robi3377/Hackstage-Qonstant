"""Clip Review (stage 5b): features, the online Bayesian logistic regression, the queue, undo, the API."""

import sqlite3

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import clip_review as cr
from app import config, db
from conftest import seeded_copy


@pytest.fixture(scope="module")
def review_data(seeded_template, tmp_path_factory):
    """The seeded show, with 30 of its simulated clips turned into "video" clips (a placeholder file each):
    24 the fans allowed for artist use, 6 they did not."""
    dest = tmp_path_factory.mktemp("clip-review")
    with seeded_copy(seeded_template, dest) as path:
        rows = db.query_all("SELECT c.id, p.consent_artist_use AS ok FROM clips c JOIN passports p ON p.clip_id = c.id "
                            "WHERE c.status = 'available' ORDER BY c.id")
        approved = [r["id"] for r in rows if r["ok"]][:24]
        private = [r["id"] for r in rows if not r["ok"]][:6]
        assert len(approved) == 24 and len(private) == 6
        for cid in approved + private:
            rel = f"uploads/review-test-{cid}.mp4"
            (path / rel).parent.mkdir(parents=True, exist_ok=True)
            (path / rel).write_bytes(b"\x00\x00\x00\x18ftypmp42 placeholder")
            db.execute("UPDATE clips SET source = 'synthetic', file_path = ? WHERE id = ?", (rel, cid))
        yield {"path": path, "approved": approved, "private": private}


@pytest.fixture()
def fresh(review_data):
    cr.reset()
    yield review_data
    cr.reset()


def _stability(clip_id: str) -> float:
    row = db.query_one("SELECT scan_json FROM clips WHERE id = ?", (clip_id,))
    return cr.raw_features(db.loads(row["scan_json"]), None, None, None)["stability"]


def _sim_clips(video_ids: set[str]) -> list[str]:
    rows = cr._approved_rows(with_video=False)
    return [r["id"] for r in rows if r["id"] not in video_ids]


def test_features_are_scaled_and_one_hot(fresh):
    row = cr._approved_rows(with_video=True)[0]
    cf = cr._features(row)
    assert cf.x.shape == (cr.DIM,) and cf.x[cr.INDEX["bias"]] == 1.0
    base = [cf.x[cr.INDEX[k]] for k, _ in cr.BASE_FEATURES]
    assert all(-1.0 <= v <= 1.0 for v in base)
    assert cf.x[cr.INDEX[f"zone:{row['zone']}"]] == 1.0
    assert sum(cf.x[cr.INDEX[f"zone:{z}"]] for z in config.ZONES) == 1.0
    assert 0.05 <= cf.raw["stage"] <= 0.95


def test_after_ten_shaky_rejections_stable_clips_rank_higher(fresh, monkeypatch):
    """Neutral prior (no head start for steady clips): what the ranking shows is learned."""
    monkeypatch.setattr(cr, "PRIOR_MEAN", {})
    video = set(fresh["approved"])
    sims = sorted(_sim_clips(video), key=_stability)
    shaky, steady = sims[:5], sims[-5:]
    assert max(_stability(c) for c in shaky) < 0.5 < min(_stability(c) for c in steady)
    for a, b in zip(shaky, steady):                         # 10 simulated decisions, alternating
        cr.record(a, "nope", ["Shaky"], simulated=True)
        cr.record(b, "like", simulated=True)
    model = cr.current_model()
    assert model.m[cr.INDEX["stability"]] > 1.0

    q = cr.queue(n=24)
    ranked = [c["clip_id"] for c in q["cards"] if c["pick"] == "score"]
    stab = {c: _stability(c) for c in video}
    stable = [c for c in ranked if stab[c] >= 0.7]
    wobbly = [c for c in ranked if stab[c] <= 0.45]
    assert stable and wobbly
    pos = {c: i for i, c in enumerate(ranked)}
    assert np.mean([pos[c] for c in stable]) < np.mean([pos[c] for c in wobbly])
    scores = cr.scores(list(video))
    assert min(scores[c] for c in stable) > max(scores[c] for c in wobbly)
    assert "shaky" in q["sentence"] and "10 simulated" in q["sentence"]

    # An artist with the opposite taste ends up with the opposite order: the data, not the prior, decides.
    cr.reset()
    for a, b in zip(shaky, steady):
        cr.record(a, "like", simulated=True)
        cr.record(b, "nope", ["Not our look"], simulated=True)
    flipped = cr.scores(list(video))
    assert np.mean([flipped[c] for c in stable]) < np.mean([flipped[c] for c in wobbly])


def test_a_reason_teaches_more_than_the_swipe_alone(fresh):
    clip = sorted(_sim_clips(set(fresh["approved"])), key=_stability)[0]
    base = cr.Model.prior().m[cr.INDEX["stability"]]
    cr.record(clip, "nope", simulated=True)
    plain = cr.current_model().m[cr.INDEX["stability"]] - base
    cr.reset()
    cr.record(clip, "nope", ["Shaky"], simulated=True)
    with_reason = cr.current_model().m[cr.INDEX["stability"]] - base
    assert with_reason > plain + 0.2
    cr.reset()
    cr.record(clip, "nope", ["Not our look"], simulated=True)            # counts only: no feature moves
    assert cr.current_model().m[cr.INDEX["stability"]] - base == pytest.approx(plain)


def test_undo_restores_the_previous_weights(fresh):
    ids = fresh["approved"]
    cr.record(ids[0], "like")
    cr.record(ids[1], "nope", ["Shaky", "Wrong moment"], "Too far from the stage")
    before = cr.stored_weights()
    model_before = cr.current_model()
    cr.record(ids[2], "nope", ["Bad sound"])
    assert cr.stored_weights() != before
    out = cr.undo()
    assert out["undone"]["clip_id"] == ids[2] and out["n_decisions"] == 2
    assert cr.stored_weights() == before
    after = cr.current_model()
    assert np.array_equal(after.m, model_before.m) and np.array_equal(after.q, model_before.q)
    assert ids[2] in [c["clip_id"] for c in cr.queue(n=24)["cards"]]          # the undone clip comes back
    cr.undo()
    cr.undo()
    assert cr.stored_weights()["mean"] == [round(float(v), 6) for v in cr.Model.prior().m]
    with pytest.raises(cr.ReviewError):
        cr.undo()


def test_only_passport_approved_clips_appear(fresh):
    q = cr.queue(n=20)
    seen = {c["clip_id"] for c in q["cards"]}
    assert q["total"] == 24 and len(seen) == 20
    assert seen <= set(fresh["approved"]) and not seen & set(fresh["private"])
    with TestClient(__import__("app.main", fromlist=["app"]).app) as client:
        for cid in fresh["private"]:
            assert client.get(f"/api/artist/review/clips/{cid}/video").status_code == 404
            res = client.post("/api/artist/review", json={"clip_id": cid, "decision": "like"})
            assert res.status_code == 404
        assert client.get(f"/api/artist/review/clips/{fresh['approved'][0]}/video").status_code == 200
    every = cr.queue(n=20)
    while every["cards"]:                                  # review everything: still never a private clip
        for c in every["cards"]:
            assert c["clip_id"] not in fresh["private"]
            cr.record(c["clip_id"], "like")
        every = cr.queue(n=20)
    assert every["remaining"] == 0 and every["reviewed"] == 24


def test_reviewed_clips_do_not_come_back_and_the_last_one_can_be_amended(fresh):
    q = cr.queue(n=3)
    first = q["cards"][0]["clip_id"]
    cr.record(first, "nope")
    assert first not in [c["clip_id"] for c in cr.queue(n=24)["cards"]]
    amended = cr.record(first, "nope", ["Too dark"], "Lights were off")       # the sheet's "Save"
    assert amended["amended"] and amended["reasons"] == ["Too dark"]
    assert cr.preferences()["history"][0]["note"] == "Lights were off"
    with pytest.raises(cr.ReviewError) as err:
        cr.record(first, "like")
    assert err.value.status == 409
    second = cr.queue(n=1)["cards"][0]["clip_id"]
    cr.record(second, "like")
    with pytest.raises(cr.ReviewError):                                        # only the last one
        cr.record(first, "nope", ["Shaky"])
    with pytest.raises(cr.ReviewError):
        cr.record(second, "like", ["Shaky"])                                   # reasons are for skips


def test_the_note_is_capped_at_140_characters(fresh):
    from app.main import app
    ids = fresh["approved"]
    with TestClient(app) as client:
        too_long = client.post("/api/artist/review", json={"clip_id": ids[0], "decision": "nope", "note": "x" * 141})
        assert too_long.status_code == 422
        ok = client.post("/api/artist/review", json={"clip_id": ids[0], "decision": "nope", "note": "x" * 140,
                                                     "reasons": ["Stage blocked"]})
        assert ok.status_code == 201, ok.text
        assert len(ok.json()["note"]) == 140
    with pytest.raises(cr.ReviewError):
        cr.record(ids[1], "nope", note="y" * 141)
    with pytest.raises(sqlite3.IntegrityError):                                  # the table refuses it too
        db.execute("INSERT INTO clip_reviews (artist, clip_id, decision, note, created_at) VALUES (?, ?, 'nope', ?, ?)",
                   ("Someone", ids[2], "z" * 141, db.now_iso()))


def test_queue_explores_about_one_card_in_five(fresh):
    picks = [c["pick"] for c in cr.queue(n=20)["cards"]]
    assert 1 <= picks.count("explore") <= 9 and picks.count("score") >= 11
    assert cr.queue(n=20)["cards"] == cr.queue(n=20)["cards"]                 # a refresh does not reshuffle


def test_api_flow_preferences_simulate_and_reset(fresh):
    from app.main import app
    with TestClient(app) as client:
        q = client.get("/api/artist/review/queue?n=5").json()
        assert len(q["cards"]) == 5 and q["sentence"].startswith("Ranked by Moment Scan quality")
        card = q["cards"][0]
        assert card["video_url"].endswith("/video") and card["song"] and card["zone"]
        assert client.post("/api/artist/review", json={"clip_id": card["clip_id"], "decision": "like"}).status_code == 201
        sim = client.post("/api/demo/review/simulate?n=10").json()
        assert sim["made"] == 10 and sim["simulated"] and sim["n_decisions"] == 11
        prefs = client.get("/api/artist/preferences").json()
        assert prefs["n_decisions"] == 11 and prefs["n_simulated"] == 10
        assert len(prefs["top_clips"]) == 5 and len(prefs["history"]) == 11
        assert prefs["sentence"].startswith("Ranked by your 11 decisions (10 simulated)")
        assert client.get("/api/artist/review/queue?n=20").json()["reviewed"] == 1   # simulated clips aside
        assert client.post("/api/artist/review/undo").json()["undone"]["simulated"] is True
        reset = client.post("/api/artist/preferences/reset").json()
        assert reset["deleted"] == 10
        assert client.get("/api/artist/preferences").json()["n_decisions"] == 0
        assert client.post("/api/artist/review/undo").status_code == 409
