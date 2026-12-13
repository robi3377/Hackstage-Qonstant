import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import db, passport, rewards
from app.main import app

NOW = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)


def _fan(age_group="adult", parent=False) -> int:
    code = f"AG-TEST-{secrets.token_hex(4).upper()}"
    now = db.now_iso()
    db.insert("tickets", {"code": code, "kind": "issued", "created_at": now})
    return db.insert("fans", {"ticket_code": code, "age_group": age_group, "parent_consent": int(parent),
                              "created_at": now})


def _clip(fan_id, *, quality=0.8, duration=12.0, sha=None, age_group="adult", parent=False) -> str:
    clip_id = uuid.uuid4().hex
    now = db.now_iso()
    with db.transaction() as conn:
        db.insert("clips", {"id": clip_id, "fan_id": fan_id, "source": "upload", "status": "passport_checked",
                            "file_path": f"uploads/{clip_id}.mp4", "duration_s": duration, "quality_score": quality,
                            "sha256": sha or secrets.token_hex(32), "song": "Glass Tide",
                            "created_at": now, "updated_at": now}, conn=conn)
        passport.save_for_clip(conn, clip_id=clip_id, fan_id=fan_id, decision=passport.evaluate(
            consent_level="artist_use", age_group=age_group, parent_consent=parent, song="Glass Tide"))
    return clip_id


def same(q: float) -> rewards.Scores:
    return rewards.Scores(q, q, q)


def test_points_formula():
    assert rewards.points_for(same(1.0), 30) == (50, 1.0)
    assert rewards.points_for(same(0.8), 10) == (40, 1.0)
    assert rewards.points_for(same(0.8), 5) == (20, 0.5)
    assert rewards.points_for(same(0.8), 1) == (12, 0.3)          # short clips keep at least 30%
    assert rewards.points_for(same(0.0), 30) == (1, 1.0)          # a usable clip earns at least 1 point
    assert rewards.points_for(same(1.7), 30) == (50, 1.0)
    assert [rewards.points_for(rewards.Scores(*x), 12)[0] for x in ((1, 0, 0), (0, 1, 0), (0, 0, 1))] == [15, 15, 20]


@pytest.mark.parametrize("scores, seconds, text", [
    ((0.9, 0.5, 0.6, "the Glass Tide chorus"), 12, "steady shot during the Glass Tide chorus"),
    ((0.9, 0.9, 0.9, "the Afterglow final chorus"), 12, "steady, sharp shot at the peak of the Afterglow final chorus"),
    ((0.8, 0.2, 0.5, "the Neon Ferry verse"), 4, "steady but blurry shot during the Neon Ferry verse, only 4 s long"),
    ((0.5, 0.5, 0.5, None), 12, "clip outside the setlist"),
    ((0.1, 0.2, 0.5, None), 12, "shaky, blurry shot outside the setlist"),
])
def test_the_reason_is_one_plain_line(scores, seconds, text):
    assert rewards.why(rewards.Scores(*scores), seconds) == text


def test_the_reason_names_the_moment_moment_scan_found():
    scan = {"quality": {"stability": 0.9, "sharpness": 0.5},
            "key_moments": [{"t_s": 1.0, "energy": 0.3}, {"t_s": 6.0, "energy": 0.6}]}
    got = rewards.Scores.of({"scan_json": json.dumps(scan), "quality_score": 0.1, "show_offset_s": 263.0})
    assert got == rewards.Scores(0.9, 0.5, 0.6, "the Glass Tide chorus")          # 269 s: the chorus starts at 267 s
    amount, _ = rewards.points_for(got, 12)
    detail = rewards.PointsDetail(why=rewards.why(got, 12))
    assert rewards.note_for(amount, detail) == "+33: steady shot during the Glass Tide chorus"


def test_one_line_adds_the_challenges_a_clip_completed():
    def points(amount, **detail):
        return rewards.ClipPoints(amount=amount, reason="clip_quality", created_at="x", expires_at="y", expired=False,
                                  detail=rewards.PointsDetail(**detail),
                                  note=rewards.note_for(amount, rewards.PointsDetail(**detail)))
    done = rewards.ChallengeDone(title="Glass Tide chorus 1", points=47)
    shot = points(40, why="steady shot during the Glass Tide chorus")
    assert rewards.clip_line(shot, []) == "+40: steady shot during the Glass Tide chorus"
    assert rewards.clip_line(shot, [done]) == "+87: steady shot during the Glass Tide chorus, challenge completed"
    assert rewards.clip_line(shot, [done, done]).endswith(", 2 challenges completed")
    assert rewards.clip_line(points(0, duplicate_of="c"), [done]) == \
        "+47: challenge completed, no points: the same video was uploaded before"
    assert rewards.clip_line(None, []) is None


def test_award_once_per_clip_with_90_day_expiry():
    fan = _fan()
    clip = _clip(fan, quality=0.62, duration=20)
    first = rewards.award_for_clip(clip, now=NOW)
    assert first.amount == 31 and first.expires_at == (NOW + timedelta(days=90)).isoformat()
    assert first.note == "+31: clip outside the setlist"
    again = rewards.award_for_clip(clip, now=NOW)
    assert again.amount == 31
    assert db.query_one("SELECT COUNT(*) AS n FROM points WHERE clip_id = ?", (clip,))["n"] == 1


def test_cap_of_500_points_per_ticket():
    fan = _fan()
    db.insert("points", {"fan_id": fan, "amount": 480, "reason": "challenge_test",
                         "created_at": NOW.isoformat(), "expires_at": (NOW + timedelta(days=90)).isoformat()})
    partial = rewards.award_for_clip(_clip(fan, quality=1.0), now=NOW)
    assert partial.amount == 20 and partial.detail.capped and partial.detail.requested == 50
    assert partial.note.endswith("up to the cap of 500 per ticket")
    nothing = rewards.award_for_clip(_clip(fan, quality=1.0), now=NOW)
    assert nothing.amount == 0 and "maximum of 500" in nothing.note
    s = rewards.summary(fan, now=NOW)
    assert s.earned_total == s.balance == 500 and s.cap_left == 0


def test_points_expire_after_90_days_but_still_count_toward_the_cap():
    fan = _fan()
    rewards.award_for_clip(_clip(fan, quality=1.0), now=NOW)
    later = rewards.award_for_clip(_clip(fan, quality=0.5), now=NOW + timedelta(days=30))
    at_60 = rewards.summary(fan, now=NOW + timedelta(days=60))
    assert at_60.balance == 75 and at_60.next_expiry_at == (NOW + timedelta(days=90)).isoformat()
    assert at_60.next_expiry_amount == 50
    at_100 = rewards.summary(fan, now=NOW + timedelta(days=100))
    assert at_100.balance == later.amount == 25 and at_100.earned_total == 75
    assert [e.expired for e in at_100.entries] == [False, True]
    at_200 = rewards.summary(fan, now=NOW + timedelta(days=200))
    assert at_200.balance == 0 and at_200.next_expiry_at is None and at_200.cap_left == 425


def test_the_same_video_earns_points_once():
    fan, other = _fan(), _fan()
    sha = secrets.token_hex(32)
    assert rewards.award_for_clip(_clip(fan, sha=sha), now=NOW).amount > 0
    again = rewards.award_for_clip(_clip(fan, sha=sha), now=NOW)
    shared = rewards.award_for_clip(_clip(other, sha=sha), now=NOW)
    assert again.amount == shared.amount == 0 and again.detail.duplicate_of
    assert again.note == "No points: the same video was uploaded before"


def test_held_clip_earns_nothing():
    fan = _fan(age_group="under16", parent=False)
    held = rewards.award_for_clip(_clip(fan, age_group="under16", parent=False), now=NOW)
    assert held.amount == 0 and held.detail.held and "parent or guardian" in held.note


def test_points_endpoint(make_fan):
    with TestClient(app) as client:
        fan = make_fan(client)
        rewards.award_for_clip(_clip(fan["fan"]["fan_id"], quality=0.9, duration=10))
        assert client.get("/api/me/points").status_code == 401
        body = client.get("/api/me/points", headers=fan["headers"]).json()
    assert body["balance"] == body["earned_total"] == 45 and body["cap"] == 500 and body["cap_left"] == 455
    [entry] = body["entries"]
    assert entry["song"] == "Glass Tide" and entry["reason_label"] == "Clip quality" and entry["expired"] is False


@pytest.mark.parametrize("quality, duration, expected", [(0.5, 10, 25), (0.5, 2, 8)])
def test_rounding(quality, duration, expected):
    assert rewards.points_for(same(quality), duration)[0] == expected


def _points(fan: int, amount: int, created: datetime) -> None:
    db.insert("points", {"fan_id": fan, "amount": amount, "reason": "test", "created_at": created.isoformat(),
                         "expires_at": (created + timedelta(days=90)).isoformat()})


def test_a_reward_spends_the_points_that_expire_first():
    fan = _fan()
    _points(fan, 100, NOW)
    _points(fan, 100, NOW + timedelta(days=10))
    with pytest.raises(HTTPException) as short:
        rewards.claim(fan, "early-entry", now=NOW + timedelta(days=11))
    assert short.value.status_code == 409 and "100 more points" in short.value.detail
    store = rewards.claim(fan, "setlist-print", now=NOW + timedelta(days=11))             # 80 points
    assert store.balance == 120 and store.simulated
    got = {i.id: i for i in store.items}
    assert got["setlist-print"].claimed_at and got["first-demo"].short_by == 30
    s = rewards.summary(fan, now=NOW + timedelta(days=11))
    assert (s.balance, s.spent, s.earned_total, s.cap_left) == (120, 80, 200, 300)        # no new room under the cap
    assert s.next_expiry_amount == 20 and s.next_expiry_at == (NOW + timedelta(days=90)).isoformat()
    assert rewards.summary(fan, now=NOW + timedelta(days=91)).balance == 100              # only the 20 left over expire
    with pytest.raises(HTTPException) as twice:
        rewards.claim(fan, "setlist-print", now=NOW + timedelta(days=12))
    assert twice.value.status_code == 409 and "already" in twice.value.detail


def test_store_endpoints(make_fan):
    with TestClient(app) as client:
        fan = make_fan(client)
        _points(fan["fan"]["fan_id"], 90, datetime.now(timezone.utc).replace(microsecond=0))
        assert client.get("/api/rewards").status_code == client.post("/api/rewards/setlist-print/claim").status_code == 401
        body = client.get("/api/rewards", headers=fan["headers"]).json()
        assert 3 <= len(body["items"]) <= 4 and body["simulated"] and "invented" in body["note"]
        bought = client.post("/api/rewards/setlist-print/claim", headers=fan["headers"])
        assert bought.status_code == 200 and bought.json()["balance"] == 10
        assert client.post("/api/rewards/nothing/claim", headers=fan["headers"]).status_code == 404
