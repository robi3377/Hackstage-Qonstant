import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app import config, db, media, moment_scan, passport, pipeline
from app.main import app

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def video(synth, tmp_path_factory):
    """4 s clip filmed at 20:12:00 (720 s in: Low Orbit Love), Quilla Water banner."""
    path = tmp_path_factory.mktemp("pipeline") / "clip.mp4"
    synth.make_clip(path, duration=4.0, width=270, height=480, fps=20, sponsor="Quilla Water", seed=7,
                    filmed_at="2026-12-10T20:12:00+02:00")
    return path.read_bytes()


def upload(client, headers, data, **extra):
    res = client.post("/api/uploads", headers=headers, json={
        "filename": "clip.mp4", "total_bytes": len(data), "mime_type": "video/mp4", **extra})
    assert res.status_code == 201, res.text
    uid = res.json()["id"]
    assert client.put(f"/api/uploads/{uid}", params={"offset": 0}, content=data,
                      headers={**headers, "Content-Type": "application/octet-stream"}).status_code == 200
    res = client.post(f"/api/uploads/{uid}/complete", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def wait_for(client, headers, clip_id, statuses=("available", "failed"), timeout=60):
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        clip = client.get(f"/api/clips/{clip_id}", headers=headers).json()
        if not seen or seen[-1] != clip["status"]:
            seen.append(clip["status"])
        if clip["status"] in statuses:
            return clip, seen
        time.sleep(0.1)
    pytest.fail(f"clip {clip_id} did not reach {statuses}: {seen}")


@needs_ffmpeg
def test_upload_is_analyzed_in_the_background(client, make_fan, video):
    fan = make_fan(client)
    started = time.monotonic()
    clip = upload(client, fan["headers"], video)
    assert clip["status"] == "uploaded" and clip["scan"] is None and clip["points"] is None
    clip, _ = wait_for(client, fan["headers"], clip["id"])
    took = time.monotonic() - started

    assert clip["status"] == "available" and clip["status_label"] == "Available"
    assert took < 30, f"mock analysis took {took:.1f} s"
    assert clip["scan_mode"] == "mock" and clip["scan_label"] == "Simulated analysis"
    scan = clip["scan"]
    assert scan["_meta"]["simulated"] is True and scan["_meta"]["ai_generated"] is True
    assert scan["likely_song"]["title"] == "Low Orbit Love" == clip["song"]
    assert scan["likely_song"]["confidence"] == "high"          # time read from the video file
    assert [s["sponsor"] for s in scan["sponsors"]] == ["Quilla Water"]
    assert clip["quality_score"] == scan["quality"]["overall"]
    assert clip["scanned_at"] and clip["available_at"] and clip["scan_error"] is None

    p = clip["passport"]
    assert p["checked_after_scan"] is True and p["licensable"] is True and p["notes"] == []

    pts = clip["points"]
    assert pts["amount"] > 0 and pts["reason"] == "clip_quality" and not pts["expired"]
    assert pts["detail"]["quality"] == scan["quality"]["overall"]
    assert pts["detail"]["length_factor"] == pytest.approx(0.4, abs=0.02)     # 4 s of the full 10 s
    summary = client.get("/api/me/points", headers=fan["headers"]).json()
    assert summary["balance"] == summary["earned_total"] == pts["amount"]
    assert summary["cap"] == 500 and summary["cap_left"] == 500 - pts["amount"] and summary["expiry_days"] == 90

    listed = client.get("/api/me/clips", headers=fan["headers"]).json()
    assert listed[0]["id"] == clip["id"] and listed[0]["scan"] == scan and listed[0]["points"] == pts


@needs_ffmpeg
def test_status_is_visible_while_the_clip_is_analyzed(client, make_fan, video, monkeypatch):
    gate, inside = threading.Event(), threading.Event()
    real_scan = moment_scan.scan_file

    def slow_scan(*args, **kwargs):
        inside.set()
        gate.wait(20)
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(moment_scan, "scan_file", slow_scan)
    fan = make_fan(client)
    clip = upload(client, fan["headers"], video)
    assert inside.wait(20)
    now = client.get(f"/api/clips/{clip['id']}", headers=fan["headers"]).json()
    assert now["status"] == "analyzing" and now["status_label"] == "Analyzing" and now["scan"] is None
    assert client.get("/api/health").json()["scan_queue"] >= 1
    gate.set()
    clip, seen = wait_for(client, fan["headers"], clip["id"])
    assert clip["status"] == "available"
    assert seen == sorted(seen, key=pipeline.STEPS.index)       # only ever moves forward through the steps


def test_clip_status_is_private(client, make_fan):
    owner, other = make_fan(client), make_fan(client)
    clip_id = _insert_clip(owner["fan"]["fan_id"], status="available")
    assert client.get(f"/api/clips/{clip_id}", headers=owner["headers"]).status_code == 200
    assert client.get(f"/api/clips/{clip_id}", headers=other["headers"]).status_code == 404
    assert client.get(f"/api/clips/{clip_id}").status_code == 401
    assert client.get("/api/clips/no-such-clip", headers=owner["headers"]).status_code == 404


def _insert_clip(fan_id, *, status="uploaded", data=None, consent="artist_use") -> str:
    clip_id = uuid.uuid4().hex
    rel = f"uploads/{clip_id}.mp4"
    (config.settings.data_dir / rel).write_bytes(data or b"not a video")
    now = db.now_iso()
    with db.transaction() as conn:
        db.insert("clips", {"id": clip_id, "fan_id": fan_id, "source": "upload", "status": status,
                            "file_path": rel, "duration_s": 4.0, "show_offset_s": 720.0, "song": "Low Orbit Love",
                            "filmed_at_source": "file_metadata", "created_at": now, "updated_at": now}, conn=conn)
        passport.save_for_clip(conn, clip_id=clip_id, fan_id=fan_id, decision=passport.evaluate(
            consent_level=consent, age_group="adult", parent_consent=False, song="Low Orbit Love"))
    return clip_id


@needs_ffmpeg
def test_unreadable_video_fails_with_a_reason(make_fan, client):
    fan = make_fan(client)
    clip_id = _insert_clip(fan["fan"]["fan_id"])
    assert pipeline.process_clip(clip_id) == "failed"
    clip = client.get(f"/api/clips/{clip_id}", headers=fan["headers"]).json()
    assert clip["status"] == "failed" and clip["status_label"] == "Analysis failed"
    assert "could not be analyzed" in clip["scan_error"] and clip["scan"] is None and clip["points"] is None


@needs_ffmpeg
def test_unfinished_clips_are_picked_up_after_a_restart(make_fan, client, video):
    fan = make_fan(client)
    clip_id = _insert_clip(fan["fan"]["fan_id"], status="analyzing", data=video)   # the server died mid-scan
    assert pipeline.process_clip(clip_id) == "analyzing"                            # not claimable as is
    pipeline.stop()
    try:
        assert pipeline.recover() >= 1
        assert db.get("clips", "id", clip_id)["status"] == "uploaded"
        assert pipeline.process_clip(clip_id) == "available"
        assert pipeline.process_clip(clip_id) == "available"                        # never analyzed twice
    finally:
        pipeline.start()
    assert db.query_one("SELECT COUNT(*) AS n FROM points WHERE clip_id = ?", (clip_id,))["n"] == 1


@needs_ffmpeg
def test_faces_get_a_privacy_guard_note(make_fan, client, video, monkeypatch):
    real_mock = moment_scan.analyze_mock

    def with_faces(m, ctx):
        a = real_mock(m, ctx)
        return a.model_copy(update={"faces": a.faces.model_copy(update={"foreground_faces": True})})

    monkeypatch.setattr(moment_scan, "analyze_mock", with_faces)
    monkeypatch.setattr(config, "settings", __import__("dataclasses").replace(config.settings, max_frames=11))
    fan = make_fan(client)
    clip_id = _insert_clip(fan["fan"]["fan_id"], data=video)
    pipeline.stop()
    try:
        assert pipeline.process_clip(clip_id) == "available"
    finally:
        pipeline.start()
    clip = client.get(f"/api/clips/{clip_id}", headers=fan["headers"]).json()
    assert clip["scan"]["faces"]["foreground_faces"] is True
    assert clip["passport"]["notes"] == [passport.FACES_NOTE]
