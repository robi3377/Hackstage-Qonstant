"""Role dashboards: the fan funnel, Moment Scan status and cost, edits ready to post (with simulated reach)."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app import dashboards, db, moment_scan, style_dna
from app.main import app
from conftest import isolated_data, seeded_copy


@pytest.fixture()
def client(tmp_path):
    with isolated_data(tmp_path), TestClient(app) as c:
        yield c


def _clip(meta: dict | None, *, status="available", width=720, height=1280, duration_s=10.0) -> str:
    clip_id = uuid.uuid4().hex
    now = db.now_iso()
    db.insert("clips", {"id": clip_id, "source": "synthetic", "status": status, "file_path": f"x/{clip_id}.mp4",
                        "width": width, "height": height, "duration_s": duration_s, "created_at": now, "updated_at": now,
                        "scan_json": db.dumps({"_meta": meta}) if meta is not None else None})
    return clip_id


def _meta(mode="mock", **extra) -> dict:
    return {"mode": mode, "model": "claude-opus-5-5" if mode == "claude" else None, "analysis_ms": 1500,
            "frames_analyzed": 10, "cached": False, "virtual": False, **extra}


# ---------------------------------------------------------------------------
# Funnel
# ---------------------------------------------------------------------------
def test_funnel_counts_fans_at_each_step_and_the_share_that_went_on(seeded_template, tmp_path, make_fan):
    with seeded_copy(seeded_template, tmp_path), TestClient(app) as c:
        before = {s["key"]: s for s in c.get("/api/dashboard/funnel").json()["steps"]}
        assert list(before) == ["tickets", "accounts", "filmed", "took_challenge"]
        assert before["accounts"]["simulated"] == 30 and before["filmed"]["simulated"] == 30   # the seed's fans
        fan = make_fan(c)                                     # a real fan: a ticket and an account, no clip yet
        challenge = db.query_one("SELECT id FROM challenges WHERE status = 'active' LIMIT 1")["id"]
        db.insert("challenge_events", {"challenge_id": challenge, "fan_id": fan["fan"]["fan_id"], "event": "accepted",
                                       "created_at": db.now_iso()})
        out = c.get("/api/dashboard/funnel").json()
    steps = {s["key"]: s for s in out["steps"]}
    assert steps["tickets"]["count"] == before["tickets"]["count"] + 1
    assert steps["accounts"]["count"] == before["accounts"]["count"] + 1
    assert steps["accounts"]["simulated"] == 30                                   # the new one is real
    assert steps["filmed"]["count"] == before["filmed"]["count"]                  # it has not filmed
    assert steps["took_challenge"]["count"] == before["took_challenge"]["count"] + 1
    assert steps["tickets"]["from_previous"] is None
    for prev, step in zip(out["steps"], out["steps"][1:]):
        assert step["from_previous"] == pytest.approx(step["count"] / prev["count"], abs=1e-4)
    assert out["points"]["cap"] == 500 and out["points"]["earned"] >= 0


# ---------------------------------------------------------------------------
# Moment Scan status
# ---------------------------------------------------------------------------
def test_scan_status_estimates_the_cost_until_claude_has_answered(client):
    _clip(_meta(analysis_ms=1500))
    _clip(_meta(analysis_ms=2500))
    _clip(_meta(analysis_ms=0, cached=True))                 # a cached analysis takes no time and sends nothing
    _clip(_meta(virtual=True, analysis_ms=0, frames_analyzed=0))
    _clip(None, status="failed")
    out = client.get("/api/dashboard/scan").json()
    kinds = {k["key"]: k for k in out["kinds"]}
    assert out["mode"] == "mock" and out["real_ai"] is False
    assert kinds["mock"]["clips"] == 3 and kinds["mock"]["cached"] == 1 and kinds["mock"]["avg_s"] == pytest.approx(2.0)
    assert kinds["mock"]["cost_usd"] == 0 and kinds["virtual"]["clips"] == 1 and kinds["virtual"]["cost_usd"] is None
    assert out["failed"] == 1 and out["with_video"] == 3
    cost = out["cost"]
    assert cost["basis"] == "estimate" and cost["spent_usd"] == 0
    per_in = moment_scan.image_tokens(720, 1280) * 10 + moment_scan.text_tokens(10.0, 10)
    assert cost["image_tokens_per_clip"] == 448 * 10                       # 432 x 768 frames: 16 x 28 tiles
    assert cost["per_clip_usd"] == pytest.approx(moment_scan.cost_usd("claude-opus-5-5", per_in, 1000), abs=1e-4)
    assert cost["all_with_video_usd"] == pytest.approx(cost["per_clip_usd"] * 3, abs=0.01)
    assert 0.02 < cost["per_clip_usd"] < 0.10                              # cents per clip, not dollars


def test_scan_status_measures_the_cost_from_claudes_own_token_counts(client):
    _clip(_meta("claude", input_tokens=6000, output_tokens=900, analysis_ms=8000))
    _clip(_meta("claude", input_tokens=4000, output_tokens=1100, analysis_ms=6000))
    _clip(_meta("claude", input_tokens=6000, output_tokens=900, cached=True))              # billed once, earlier
    _clip(_meta("mock_fallback", input_tokens=1200, output_tokens=300, fallback_reason="Claude's answer was cut off"))
    out = client.get("/api/dashboard/scan").json()
    kinds = {k["key"]: k for k in out["kinds"]}
    assert kinds["claude"]["clips"] == 3 and kinds["claude"]["avg_s"] == pytest.approx(7.0)
    cost = out["cost"]
    assert cost["basis"] == "measured" and cost["basis_clips"] == 2
    assert cost["per_clip_usd"] == pytest.approx((5000 * 4 + 1000 * 20) / 1e6, abs=1e-4)
    spent = (6000 * 4 + 900 * 20 + 4000 * 4 + 1100 * 20 + 1200 * 4 + 300 * 20) / 1e6   # the fallback's answer too
    assert cost["spent_usd"] == pytest.approx(spent, abs=1e-4) and cost["spent_estimated"] is False
    assert out["fallback_reasons"] == [{"reason": "Claude's answer was cut off", "clips": 1}]


# ---------------------------------------------------------------------------
# Edits ready to post
# ---------------------------------------------------------------------------
SAFE = {"faces_blurred": True, "crowd_faces": 3, "ai_label": True, "provenance": "c2pa", "subtitles": False,
        "subtitle_lines": 0, "not_licensable_clips": 0}


def _edit(song="Glass Tide", safety=SAFE, realized=None) -> str:
    edit_id = uuid.uuid4().hex
    now = db.now_iso()
    style = {"version": style_dna.STYLE_VERSION, "duration_s": 12.0}
    if realized:
        style["realized"] = realized
    db.insert("edits", {"id": edit_id, "batch_id": edit_id, "variant": 0, "song": song, "status": "ready",
                        "render_path": f"renders/{edit_id}.mp4", "style_vector": db.dumps(style),
                        "provenance_json": db.dumps({"segments": []}),
                        "safety_json": db.dumps(safety) if safety is not None else None,
                        "created_at": now, "updated_at": now})
    return edit_id


def test_an_edit_is_ready_to_post_only_with_every_privacy_guard_step(client):
    safe = _edit()
    old = _edit(safety=None)                                  # from before Privacy Guard: the label and nothing else
    no_blur = _edit(safety={**SAFE, "faces_blurred": False})
    out = client.get("/api/dashboard/posts").json()
    by_id = {e["id"]: e for e in out["edits"]}
    assert by_id[safe]["ready"] and by_id[safe]["missing"] == []
    assert by_id[old]["missing"] == ["the crowd blur", "a provenance manifest"] and not by_id[old]["ready"]
    assert by_id[no_blur]["missing"] == ["the crowd blur"]
    assert out["ready"] == 1 and out["not_ready"] == 2 and out["edits"][0]["id"] == safe   # ready ones first
    assert out["simulated_reach"] is True and out["note"].startswith("Simulated")
    assert out["views"] == by_id[safe]["views"] and out["likes"] == by_id[safe]["likes"]


def test_simulated_reach_is_fixed_per_edit_and_plausible():
    seen = [dashboards.simulated_reach(uuid.uuid4().hex) for _ in range(300)]
    assert dashboards.simulated_reach("same-edit") == dashboards.simulated_reach("same-edit")
    assert all(1000 <= v <= 48000 and 0.03 * v <= likes <= 0.13 * v for v, likes in seen)
    assert len({v for v, _ in seen}) > 100


def test_ready_edits_are_ordered_by_their_style_dna_match(client, monkeypatch):
    neutral = {k: 0.5 for k in style_dna.KEYS}
    fast, slow = _edit(realized={**neutral, "cut_rate": 0.9}), _edit(realized={**neutral, "cut_rate": 0.1})
    assert client.get("/api/dashboard/posts").json()["ordered_by"] == "newest"     # nothing learned yet
    # Five choices, each for the faster of two edits: the artist likes fast cuts.
    rows = [{"a": {**neutral, "cut_rate": 0.8}, "b": {**neutral, "cut_rate": 0.2}, "winner": "a"}] * 5
    monkeypatch.setattr(style_dna, "choices", lambda artist=style_dna.ARTIST: rows)
    out = client.get("/api/dashboard/posts").json()
    assert out["ordered_by"] == "style" and out["n_choices"] == 5
    assert [e["id"] for e in out["edits"]] == [fast, slow]
    assert out["edits"][0]["match"] > 0.5 > out["edits"][1]["match"]
