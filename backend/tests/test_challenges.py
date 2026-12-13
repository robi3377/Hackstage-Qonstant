"""Challenge Matcher on a private copy of the seeded demo show (13 designed gaps, 3 sponsored challenges)."""

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from conftest import seeded_copy
from fastapi.testclient import TestClient

from app import challenges, config, db, matcher, media, rewards, seed, show_pulse
from app.main import app

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
DESIGNED = {show_pulse.gap_key(*cell) for cell in seed.BLIND_CELLS}


@pytest.fixture(scope="module")
def client(seeded_template, tmp_path_factory):
    with seeded_copy(seeded_template, tmp_path_factory.mktemp("challenges-data")), TestClient(app) as c:
        yield c


def gap(zone="Front-Left", song="Paper Comets", section="bridge", start=590, end=600, score=0.6):
    return {"key": f"{zone}|{song}|{section}", "zone": zone, "song": song, "section": section, "kind": "bridge",
            "section_index": 5, "start_s": 577, "end_s": 602, "focus_start_s": start, "focus_end_s": end,
            "covered_s": 0, "score": score, "label": f"{song} {section}"}


def active(key):
    return db.query_one("SELECT * FROM challenges WHERE gap_key = ? AND status = 'active'", (key,))


def profile_for(fan, *, shake=0.05, sharpness=500.0):
    """A seed-style profile for a test fan, so seed.insert_virtual_clip can film for them."""
    return {"fan_id": fan["fan"]["fan_id"], "zone": fan["fan"]["zone"], "consent_level": "artist_license",
            "age_group": "adult", "parent_consent": False, "shake": shake, "sharpness": sharpness}


def film(fan, start, duration=8.0, zone=None, **quality):
    """A virtual clip (no video) by a test fan, then the same hook as the pipeline."""
    p = profile_for(fan, **quality)
    item = {"id": uuid.uuid4().hex, "index": int(start * 10), "zone": zone or p["zone"], "start_s": start,
            "duration_s": duration}
    seed.insert_virtual_clip(item, p)
    challenges.on_clip_available(item["id"])
    return item["id"]


def test_designed_gaps_become_challenges_with_moment_titles(client):
    public = client.get("/api/challenges").json()
    gaps = [c for c in public if c["source"] == "show_pulse"]
    assert {f"{c['zone']}|{c['song']}|{c['section']}" for c in gaps} == DESIGNED
    glass = next(c for c in gaps if c["zone"] == "Back-Left" and c["song"] == "Glass Tide")
    assert glass["title"] == "Glass Tide chorus 1, from Back-Left, 20 s"
    assert glass["window_s"] == 20 and 267 <= glass["window_start_s"] < glass["window_end_s"] <= 298
    assert glass["sponsored"] is False and glass["my_status"] is None and glass["stats"]["shown"] == 0
    scores = [c["gap_score"] for c in gaps]
    assert scores == sorted(scores, reverse=True)                        # most important first
    sponsored = [c for c in public if c["sponsored"]]
    assert {c["sponsor"] for c in sponsored} == {s["name"] for s in config.SPONSORS}
    zentrix = next(c for c in sponsored if c["sponsor"] == "Zentrix Energy")
    assert zentrix["zone"] is None and zentrix["budget_points"] == 400 and zentrix["budget_left"] == 400
    assert zentrix["sponsor_color"] == "#ff5a1f" and zentrix["window_label"] == "18:07–18:46"


def test_sync_opens_one_challenge_per_gap_and_closes_the_rest(client):
    g = gap()
    challenges.sync({"gaps": [g]})
    first = active(g["key"])
    assert first["title"] == "Paper Comets bridge, from Front-Left, 10 s" and first["section"] == "bridge"
    assert first["reward_points"] == 20 + 18 and (first["window_start_s"], first["window_end_s"]) == (590, 600)
    assert challenges.sync({"gaps": [g]})["created"] == 0                # still one active challenge for that gap
    challenges.sync({"gaps": [], "moments": [{"song": "Paper Comets", "section": "bridge", "high": True}]})
    assert active(g["key"]) is None
    assert db.get("challenges", "id", first["id"])["closed_reason"] == "covered"
    challenges.sync({"gaps": [g]})                                       # open again -> a new challenge
    again = active(g["key"])
    assert again["id"] != first["id"]
    challenges.sync()                                                    # back to the real gaps: not one any more
    assert db.get("challenges", "id", again["id"])["closed_reason"] == "not_a_gap"
    assert {r["gap_key"] for r in db.query_all("SELECT gap_key FROM challenges WHERE status = 'active' "
                                               "AND source = 'show_pulse'")} == DESIGNED


def test_a_fan_sees_a_few_matched_offers_within_the_caps(client, make_fan):
    fan = make_fan(client, zone="Back-Left")
    mine = client.get("/api/challenges", headers=fan["headers"]).json()
    assert len(mine) == matcher.MAX_OFFERS and all(c["offered"] and c["my_status"] == "new" for c in mine)
    assert all(c["zone"] in (None, "Back-Left") for c in mine)            # only what they can film
    for c in mine:
        assert c["match"] and 0 <= c["match"]["relevance"] <= 1 and 0 <= c["match"]["sampled_rate"] <= 1
        if c["zone"]:
            assert "you're in Back-Left" in c["match"]["reasons"]
        assert c["reward_for_you"] == min(c["reward_points"], c["budget_left"] or c["reward_points"])
    shown = db.query_one("SELECT COUNT(*) AS n FROM challenge_events WHERE fan_id = ? AND event = 'shown'",
                         (fan["fan"]["fan_id"],))["n"]
    assert shown == matcher.MAX_OFFERS
    again = client.get("/api/challenges", headers=fan["headers"]).json()
    assert [c["id"] for c in again] == [c["id"] for c in mine]           # offers stay put between refreshes

    a, b, c = (x["id"] for x in mine)
    assert client.post(f"/api/challenges/{a}/accept", headers=fan["headers"]).json()["my_status"] == "accepted"
    assert client.post(f"/api/challenges/{b}/accept", headers=fan["headers"]).status_code == 200
    res = client.post(f"/api/challenges/{c}/accept", headers=fan["headers"])
    assert res.status_code == 409 and f"{matcher.MAX_OPEN} challenges open" in res.json()["detail"]
    dropped = client.post(f"/api/challenges/{a}/dismiss", headers=fan["headers"]).json()
    assert dropped["my_status"] == "dropped"
    assert client.post(f"/api/challenges/{c}/accept", headers=fan["headers"]).status_code == 200
    assert client.post(f"/api/challenges/{a}/accept", headers=fan["headers"]).status_code == 409   # dropped for good

    elsewhere = next(x for x in client.get("/api/challenges").json() if x["zone"] not in (None, "Back-Left"))
    res = client.post(f"/api/challenges/{elsewhere['id']}/accept", headers=fan["headers"])
    assert res.status_code == 409 and "for fans in" in res.json()["detail"]


def test_no_offers_once_the_ticket_has_its_points(client, make_fan):
    fan = make_fan(client, zone="Stands")
    db.insert("points", {"fan_id": fan["fan"]["fan_id"], "amount": config.POINTS_CAP_PER_TICKET,
                         "reason": rewards.REASON_CLIP, "created_at": db.now_iso(),
                         "expires_at": "2099-01-01T00:00:00+00:00"})
    assert client.get("/api/challenges", headers=fan["headers"]).json() == []
    theirs = next(c for c in client.get("/api/challenges").json() if c["zone"] in (None, "Stands"))
    res = client.post(f"/api/challenges/{theirs['id']}/accept", headers=fan["headers"])
    assert res.status_code == 409 and "maximum" in res.json()["detail"]


def test_offers_lapse_then_come_back_and_not_for_me_is_final(client, make_fan):
    fan = make_fan(client, zone="Stands")
    row = db.query_one("SELECT f.*, t.zone FROM fans f JOIN tickets t ON t.code = f.ticket_code WHERE f.id = ?",
                       (fan["fan"]["fan_id"],))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = {cid for cid, st in challenges.offers_for(row, now=now).items() if st.offer}
    assert len(first) == matcher.MAX_OFFERS
    later = now + timedelta(seconds=challenges.OFFER_TTL_S + 1)
    second = {cid for cid, st in challenges.offers_for(row, now=later).items() if st.offer}
    assert not first & second                                            # lapsed, cooling down: others instead
    expired = {r["challenge_id"] for r in db.query_all(
        "SELECT challenge_id FROM challenge_events WHERE fan_id = ? AND event = 'expired'", (row["id"],))}
    assert expired == first
    no_for_me = next(iter(second))
    client.post(f"/api/challenges/{no_for_me}/dismiss", headers=fan["headers"])
    much_later = later + timedelta(seconds=challenges.OFFER_TTL_S + challenges.OFFER_COOLDOWN_S + 1)
    third = {cid for cid, st in challenges.offers_for(row, now=much_later).items() if st.offer}
    assert third & first                                                 # lapsed offers can come back
    assert no_for_me not in third                                        # "Not for me" never does


def test_the_bandit_counts_come_from_the_events(client, make_fan):
    cid = db.insert("challenges", {"title": "Counting", "zone": "Front-Right", "song": "Glass Tide",
                                   "section": "chorus 1", "reward_points": 20, "gap_score": 0.5, "status": "closed",
                                   "source": "manual", "created_at": db.now_iso(), "updated_at": db.now_iso()})
    fans = [make_fan(client, zone="Front-Right")["fan"]["fan_id"] for _ in range(4)]
    script = {fans[0]: ["shown", "accepted", "completed"], fans[1]: ["shown", "expired", "shown", "dismissed"],
              fans[2]: ["shown", "accepted", "dismissed"], fans[3]: ["shown", "dismissed", "accepted", "completed"]}
    for fan_id, evs in script.items():
        for e in evs:
            db.insert("challenge_events", {"challenge_id": cid, "fan_id": fan_id, "event": e,
                                           "created_at": db.now_iso()})
    s = challenges.arm_stats()[cid]
    assert (s.shown, s.accepted, s.ignored, s.completed, s.dropped) == (5, 3, 3, 2, 1)
    assert challenges.fan_states(fans[3])[cid].status == "completed"     # "Not for me", then took it after all
    assert challenges.fan_states(fans[2])[cid].status == "dropped"
    out = next(c for c in client.get("/api/challenges", params={"status": "all"}).json() if c["id"] == cid)
    assert out["stats"]["completed"] == 2 and 0 < out["stats"]["expected_rate"] < 1


def test_sponsored_challenges_spend_their_budget_and_close(client, make_fan):
    bad = {"sponsor": "Real Brand", "song": "Glass Tide", "section": "chorus 1", "reward_points": 30,
           "budget_points": 60}
    assert client.post("/api/challenges/sponsored", json=bad).status_code == 422
    assert client.post("/api/challenges/sponsored", json={**bad, "sponsor": "Quilla Water",
                                                          "section": "chorus 9"}).status_code == 422
    assert client.post("/api/challenges/sponsored", json={**bad, "sponsor": "Quilla Water",
                                                          "budget_points": 10}).status_code == 422
    res = client.post("/api/challenges/sponsored", json={**bad, "sponsor": "Quilla Water", "title": "Quilla test"})
    assert res.status_code == 201, res.text
    sp = res.json()
    assert sp["sponsored"] and sp["zone"] is None and (sp["window_start_s"], sp["window_end_s"]) == (267, 298)
    fans = [make_fan(client, zone=z) for z in ("Front-Left", "Stands", "Back-Right")]
    for f in fans:
        assert client.post(f"/api/challenges/{sp['id']}/accept", headers=f["headers"]).status_code == 200
    film(fans[0], 270.0)                                                 # any zone counts
    film(fans[1], 280.0)
    done = client.get("/api/challenges", headers=fans[0]["headers"]).json()
    mine = next(c for c in done if c["id"] == sp["id"])
    assert mine["my_status"] == "completed" and mine["points"]["amount"] == 30
    closed = db.get("challenges", "id", sp["id"])
    assert closed["status"] == "closed" and closed["closed_reason"] == "budget"
    assert challenges.budget_left(closed) == 0 and challenges.spent(sp["id"]) == 60
    summary = client.get("/api/challenges/summary").json()
    row = next(s for s in summary["sponsored"] if s["id"] == sp["id"])
    assert row["spent"] == 60 and row["completed"] == 2 and row["status"] == "closed"


def test_a_shaky_clip_does_not_fill_a_gap(client, make_fan):
    fan = make_fan(client, zone="Front-Right")
    ch = next(c for c in client.get("/api/challenges").json() if c["zone"] == "Front-Right" and not c["sponsored"])
    client.post(f"/api/challenges/{ch['id']}/accept", headers=fan["headers"])
    clip_id = film(fan, ch["window_start_s"] + 2, shake=0.9, sharpness=5.0)
    assert db.get("clips", "id", clip_id)["quality_score"] < show_pulse.USEFUL_QUALITY
    res = client.post(f"/api/challenges/{ch['id']}/complete", json={"clip_id": clip_id}, headers=fan["headers"])
    assert res.status_code == 422 and "too shaky" in res.json()["detail"]
    assert db.get("challenges", "id", ch["id"])["status"] == "active"   # the gap is still open


def upload(client, headers, data, filmed_at, zone=None):
    res = client.post("/api/uploads", headers=headers, json={
        "filename": "challenge.mp4", "total_bytes": len(data), "mime_type": "video/mp4",
        "filmed_at": filmed_at, "filmed_at_source": "simulated", "zone": zone})
    assert res.status_code == 201, res.text
    uid = res.json()["id"]
    assert client.put(f"/api/uploads/{uid}", params={"offset": 0}, content=data,
                      headers={**headers, "Content-Type": "application/octet-stream"}).status_code == 200
    res = client.post(f"/api/uploads/{uid}/complete", headers=headers)
    assert res.status_code == 200, res.text
    clip_id = res.json()["id"]
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        clip = client.get(f"/api/clips/{clip_id}", headers=headers).json()
        if clip["status"] in ("available", "failed"):
            assert clip["status"] == "available", clip
            return clip
        time.sleep(0.1)
    pytest.fail("clip not available in time")


@pytest.fixture(scope="module")
def video(synth, tmp_path_factory):
    path = tmp_path_factory.mktemp("challenge") / "clip.mp4"
    synth.make_clip(path, duration=6.0, width=270, height=480, fps=20, sponsor="Zentrix Energy", seed=21)
    return path.read_bytes()


@needs_ffmpeg
def test_an_uploaded_clip_closes_its_gap_live(client, make_fan, video):
    key = "Back-Left|Glass Tide|chorus 1"
    ch = next(c for c in client.get("/api/challenges").json() if f"{c['zone']}|{c['song']}|{c['section']}" == key)
    fan = make_fan(client, zone="Back-Left")
    version = client.get("/api/pulse/version").json()["version"]
    res = client.post(f"/api/challenges/{ch['id']}/accept", headers=fan["headers"])
    assert res.status_code == 200 and res.json()["my_status"] == "accepted" and res.json()["accepted_count"] >= 1

    clip = upload(client, fan["headers"], video, ch["suggested_filmed_at"])
    assert clip["zone"] == "Back-Left" and ch["window_start_s"] <= clip["show_offset_s"] < ch["window_end_s"]

    pulse = client.get("/api/pulse").json()
    assert key not in {g["key"] for g in pulse["gaps"]}                  # Show Pulse updated, gap closed
    assert client.get("/api/pulse/version").json()["version"] != version  # the dashboard's poll sees it
    mine = {c["id"]: c for c in client.get("/api/challenges", headers=fan["headers"]).json()}
    done = mine[ch["id"]]
    assert done["my_status"] == "completed" and done["completed_clip_id"] == clip["id"]
    assert done["status"] == "closed" and done["closed_reason"] == "covered"
    assert done["points"]["amount"] == ch["reward_points"] and "challenge" in done["points"]["note"]
    assert ch["id"] not in {c["id"] for c in client.get("/api/challenges").json()}     # gone for everyone
    again = client.post(f"/api/challenges/{ch['id']}/complete", json={"clip_id": clip["id"]}, headers=fan["headers"])
    assert again.status_code == 200 and again.json()["points"]["amount"] == ch["reward_points"]   # once

    other = make_fan(client, zone="Back-Left")                           # too late for someone else
    assert client.post(f"/api/challenges/{ch['id']}/accept", headers=other["headers"]).status_code == 409
    assert client.post(f"/api/challenges/{ch['id']}/complete", json={"clip_id": clip["id"]},
                       headers=other["headers"]).status_code == 409
    ch2 = next(c for c in client.get("/api/challenges").json() if c["zone"] == "Back-Left")
    res = client.post(f"/api/challenges/{ch2['id']}/complete", json={"clip_id": clip["id"]}, headers=fan["headers"])
    assert res.status_code == 422 and "does not cover" in res.json()["detail"]
    res = client.post(f"/api/challenges/{ch2['id']}/complete", json={"clip_id": clip["id"]},
                      headers=other["headers"])
    assert res.status_code == 404                                        # not their clip


def test_challenge_endpoints_need_a_valid_challenge_and_login(client, make_fan):
    fan = make_fan(client)
    assert client.post("/api/challenges/999999/accept", headers=fan["headers"]).status_code == 404
    assert client.post("/api/challenges/999999/dismiss", headers=fan["headers"]).status_code == 404
    assert client.post("/api/challenges/1/accept").status_code == 401
    assert client.get("/api/challenges", params={"status": "nope"}).status_code == 422
    assert client.get("/api/challenges", headers={"Authorization": "Bearer bad.token"}).status_code == 401


def test_challenge_points_respect_the_cap_and_are_given_once(client, make_fan):
    fan = make_fan(client)
    fan_id = fan["fan"]["fan_id"]
    now = db.now_iso()
    db.insert("points", {"fan_id": fan_id, "amount": config.POINTS_CAP_PER_TICKET - 10, "reason": "clip_quality",
                         "created_at": now, "expires_at": "2099-01-01T00:00:00+00:00"})
    ch_id = db.insert("challenges", {"title": "Test challenge", "reward_points": 38, "status": "closed",
                                     "source": "manual", "created_at": now, "updated_at": now})
    first = rewards.award_for_challenge(fan_id, ch_id, "Test challenge", 38)
    assert first.amount == 10 and first.detail.capped and "capped" in first.note
    second = rewards.award_for_challenge(fan_id, ch_id, "Test challenge", 38)
    assert second.amount == 10
    assert db.query_one("SELECT COUNT(*) AS n FROM points WHERE fan_id = ? AND reason = 'challenge'",
                        (fan_id,))["n"] == 1
    assert rewards.summary(fan_id).cap_left == 0


def test_summary_splits_real_and_simulated_fans(client):
    s = client.get("/api/challenges/summary").json()
    assert s["caps"] == {"max_offers": matcher.MAX_OFFERS, "max_open": matcher.MAX_OPEN,
                         "points_cap": config.POINTS_CAP_PER_TICKET, "offer_ttl_s": challenges.OFFER_TTL_S,
                         "offer_cooldown_s": challenges.OFFER_COOLDOWN_S}
    f = s["funnel"]
    assert f["real"]["shown"] > 0 and f["simulated"]["shown"] == 0      # only test fans so far
    assert f["all"]["shown"] == f["real"]["shown"] + f["simulated"]["shown"]
    assert s["open"]["sponsored"] >= 3 - 1 and s["closed"]["covered"] >= 1
    assert all(0 < fam["expected_rate"] < 1 for fam in s["families"])


def test_challenges_without_a_window_are_listed_and_drafts_are_not(client, make_fan):
    now = db.now_iso()
    open_id = db.insert("challenges", {"title": "Film the crowd any time", "reward_points": 25, "status": "active",
                                       "source": "manual", "created_at": now, "updated_at": now})
    draft_id = db.insert("challenges", {"title": "Not published yet", "reward_points": 25, "status": "draft",
                                        "source": "manual", "created_at": now, "updated_at": now})
    res = client.get("/api/challenges", params={"status": "all"})
    by_id = {c["id"]: c for c in res.json()}
    assert draft_id not in by_id
    c = by_id[open_id]
    assert c["window_start_s"] is None and c["suggested_filmed_at"] is None and c["window_label"] == "Any time"
    fan = make_fan(client)
    assert client.post(f"/api/challenges/{draft_id}/accept", headers=fan["headers"]).status_code == 404
    assert client.post(f"/api/challenges/{open_id}/accept", headers=fan["headers"]).status_code == 200
    mine = {c["id"]: c for c in client.get("/api/challenges", headers=fan["headers"]).json()}
    assert mine[open_id]["my_status"] == "accepted" and mine[open_id]["window_label"] == "Any time"
    db.execute("UPDATE challenges SET status = 'closed' WHERE id = ?", (open_id,))
