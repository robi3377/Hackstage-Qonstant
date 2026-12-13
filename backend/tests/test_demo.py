"""The live demo tick and the bandit simulation, on a private copy of the seeded demo show."""

import json

import pytest
from conftest import seeded_copy
from fastapi.testclient import TestClient

from app import challenges, db, demo, show_pulse
from app.main import app


@pytest.fixture(scope="module")
def client(seeded_template, tmp_path_factory):
    with seeded_copy(seeded_template, tmp_path_factory.mktemp("demo-data")), TestClient(app) as c:
        yield c


def test_live_ticks_move_the_loop_until_gaps_close(client, make_fan):
    real = make_fan(client, zone="Stands")
    real_events_before = db.query_one("SELECT COUNT(*) AS n FROM challenge_events WHERE fan_id = ?",
                                      (real["fan"]["fan_id"],))["n"]
    gaps_before = {g["key"] for g in client.get("/api/pulse").json()["gaps"]}
    version = client.get("/api/pulse/version").json()["version"]
    kinds, closed, ticks = set(), [], []
    for _ in range(14):
        res = client.post("/api/demo/live-tick", params={"fans": 8})
        assert res.status_code == 200, res.text
        tick = res.json()
        ticks.append(tick)
        assert tick["simulated"] is True and tick["fans"] and all(f.startswith("Simulated fan in ") for f in tick["fans"])
        assert tick["open_gaps_after"] <= tick["open_gaps_before"]
        kinds |= {e["kind"] for e in tick["events"]}
        closed += [e for e in tick["events"] if e["kind"] == "completed" and e["gap_closed"]]
        if len(closed) >= 2 and "ignored" in kinds:
            break
    assert [t["tick"] for t in ticks] == list(range(ticks[0]["tick"], ticks[0]["tick"] + len(ticks)))
    assert {"accepted", "ignored", "completed"} <= kinds, kinds
    assert closed, "no gap closed in 14 ticks"
    assert all(e["points"] and e["points"] > 0 for e in closed)
    assert client.get("/api/pulse/version").json()["version"] != version

    gaps_after = {g["key"] for g in client.get("/api/pulse").json()["gaps"]}
    assert len(gaps_after) < len(gaps_before) and gaps_after < gaps_before      # gaps only closed
    for e in closed:                                                             # its challenge is gone for everyone
        row = db.get("challenges", "id", e["challenge_id"])
        assert row["status"] == "closed" and row["closed_reason"] == "covered"
        assert row["gap_key"] not in gaps_after

    clips = db.query_all("SELECT c.source, c.scan_json, f.is_simulated FROM clips c JOIN fans f ON f.id = c.fan_id "
                         "WHERE c.created_at >= (SELECT MIN(created_at) FROM challenge_events WHERE event = 'accepted')")
    assert clips and all(c["source"] == "simulated" and c["is_simulated"] == 1 for c in clips)
    assert all(json.loads(c["scan_json"])["_meta"]["virtual"] is True for c in clips)
    real_events_after = db.query_one("SELECT COUNT(*) AS n FROM challenge_events WHERE fan_id = ?",
                                     (real["fan"]["fan_id"],))["n"]
    assert real_events_after == real_events_before                               # real fans are never touched
    sim = client.get("/api/challenges/summary").json()["funnel"]["simulated"]
    assert sim["shown"] >= sim["accepted"] >= sim["completed"] >= len(closed) and sim["ignored"] > 0


def test_live_tick_respects_the_caps(client):
    for _ in range(3):
        client.post("/api/demo/live-tick", params={"fans": 12})
    for fan in db.query_all("SELECT id FROM fans WHERE is_simulated = 1"):
        states = challenges.fan_states(fan["id"])
        open_taken = [cid for cid, st in states.items() if st.open_taken
                      and db.get("challenges", "id", cid)["status"] == "active"]
        offers = [cid for cid, st in states.items() if st.offer]
        assert len(open_taken) <= challenges.matcher.MAX_OPEN
        assert len(offers) <= challenges.matcher.MAX_OFFERS
    assert client.post("/api/demo/live-tick", params={"fans": 0}).status_code == 422


def test_bandit_simulation_endpoint(client):
    res = client.get("/api/demo/bandit-simulation")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["simulated"] is True and "not a measured result" in body["note"]
    assert set(body["policies"]) == {"thompson", "relevance", "random"}
    assert body["gaps"] == 100 and body["rounds"] == demo.SIM_ROUNDS and body["runs"] == demo.SIM_RUNS
    ts, rnd = body["policies"]["thompson"], body["policies"]["random"]
    assert len(ts["mean"]) == len(ts["p10"]) == len(ts["p90"]) == demo.SIM_ROUNDS
    assert all(lo <= m <= hi for lo, m, hi in zip(ts["p10"], ts["mean"], ts["p90"]))
    assert sum(ts["mean"]) > sum(rnd["mean"])
    assert {"attention", "taste", "difficulty"} <= set(body["assumptions"])
    assert show_pulse.compute()["totals"]["clips"] > 0
