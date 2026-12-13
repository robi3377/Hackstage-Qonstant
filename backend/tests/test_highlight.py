"""Fan Highlight: a recap is made only from the fan's own clips, best moments first, safe, and for that fan only."""

import json
import secrets
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, fanlink, highlight, media, passport, privacy_guard, provenance, studio
from app.main import app
from conftest import isolated_data

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


def studio_clip(name: str, seconds: float, energy: list[float], start: float = 270.0) -> studio.StudioClip:
    return studio.StudioClip(id=name, path=f"{name}.mp4", start_s=start, duration_s=seconds, zone="Stands", source="upload",
                             quality=0.8, energy=energy, cut=(0.0, seconds), has_audio=True)


# -------------------------------------------------------------------- the plan
def total(shots: list[dict]) -> float:
    return sum(b - a for s in shots for _, a, b in s["shots"])


def test_best_moments_come_first():
    quiet = studio_clip("quiet", 8, [0.2] * 8, start=10)                 # earlier in the show, but weaker
    loud = studio_clip("loud", 12, [0.3] * 6 + [0.95] * 4 + [0.3] * 2, start=900)
    shots = highlight.plan([quiet, loud])
    assert [s["audio"][0].id for s in shots] == ["loud", "quiet"]
    _, a, b = highlight.plan([loud, *(studio_clip(f"c{i}", 9, [0.4] * 9) for i in range(5))])[0]["audio"]
    assert 6.0 <= a and b <= 10.0                                         # the loud seconds of the loud clip


@pytest.mark.parametrize("lengths", [[30], [9, 9], [6, 12, 4], [5] * 5, [20] * 9, [4, 4, 4, 30]])
def test_a_recap_is_15_to_20_seconds_when_there_is_enough_footage(lengths):
    shots = highlight.plan([studio_clip(f"c{i}", n, [0.5] * n) for i, n in enumerate(lengths)])
    assert 15.0 <= total(shots) <= 20.0 and len(shots) <= highlight.MAX_SHOTS
    for s in shots:
        (clip, a, b), = s["shots"]
        assert 0 <= a < b <= clip.duration_s + 1e-6


def test_little_footage_makes_a_short_recap_and_repeats_nothing():
    shots = highlight.plan([studio_clip("a", 4, [0.5] * 4), studio_clip("b", 5, [0.6] * 5)])
    assert total(shots) == 9.0 and len(shots) == 2
    assert highlight.plan([studio_clip("a", 2, [0.5] * 2)]) == [] == highlight.plan([])


# ------------------------------------------------------------------- the video
@pytest.fixture(scope="module")
def data(tmp_path_factory):
    with isolated_data(tmp_path_factory.mktemp("highlight")) as path, TestClient(app) as client:
        yield client, path


def add_clip(fan: dict, path: Path, *, seconds: float = 4.0, offset: float = 270.0, energy: float = 0.6, consent="private",
             parent=False, age="adult", source="upload", sha=None) -> str:
    """A small real video in the fan's name, already analyzed."""
    clip_id, now = uuid.uuid4().hex, db.now_iso()
    (path / "uploads").mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=180x320:r=24:d={seconds}", "-f", "lavfi", "-i",
                    f"sine=frequency=330:duration={seconds}", *media.video_encoder(), "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(path / "uploads" / f"{clip_id}.mp4")], check=True)
    song = (config.song_at(offset + seconds / 2) or {}).get("title")
    scan = {"signals": {"energy": [energy] * round(seconds), "has_audio": True}, "faces": {"foreground_faces": False}}
    with db.transaction() as conn:
        db.insert("clips", {"id": clip_id, "fan_id": fan["fan"]["fan_id"], "source": source, "status": "available", "zone": "Stands",
                            "show_offset_s": offset, "duration_s": seconds, "file_path": f"uploads/{clip_id}.mp4",
                            "sha256": sha or secrets.token_hex(32), "song": song, "quality_score": 0.8, "scan_mode": "mock",
                            "scan_json": json.dumps(scan), "available_at": now, "created_at": now, "updated_at": now}, conn=conn)
        passport.save_for_clip(conn, clip_id=clip_id, fan_id=fan["fan"]["fan_id"], decision=passport.evaluate(
            consent_level=consent, age_group=age, parent_consent=parent, song=song))
    return clip_id


def make_recap(client, fan: dict) -> dict:
    res = client.post("/api/me/highlight", headers=fan["headers"])
    assert res.status_code == 202, res.text
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        recap = client.get("/api/me/highlight", headers=fan["headers"]).json()["recap"]
        if recap["status"] != "rendering":
            return recap
        time.sleep(0.2)
    raise AssertionError("the recap was not finished in time")


@needs_ffmpeg
def test_only_the_fans_own_clips_and_only_for_them(data, make_fan, tmp_path):
    client, path = data
    fan, other = make_fan(client, consent="private"), make_fan(client)
    weak = add_clip(fan, path, energy=0.2, offset=20.0)
    strong = add_clip(fan, path, energy=0.9, offset=1000.0)
    foreign = add_clip(other, path, energy=1.0, consent="artist_license")
    recap = make_recap(client, fan)
    assert recap["status"] == "ready" and recap["error"] is None
    stored = db.get("fan_highlights", "fan_id", fan["fan"]["fan_id"])
    assert json.loads(stored["clip_ids"]) == [strong, weak]              # private clips are in, best first, nobody else's
    assert foreign not in stored["clip_ids"]
    assert recap["clips"] == 2 and recap["short"] and abs(recap["duration_s"] - 8) < 0.1

    # Safe like every edit: label, blur, manifest. No name, ticket or handle anywhere.
    assert recap["safety"]["ai_label"] and recap["safety"]["faces_blurred"] and recap["safety"]["provenance"]
    assert recap["ai_label"] == "AI-generated - Afterglow"
    video = client.get(recap["video_url"])
    assert video.status_code == 200 and video.headers["content-type"] == "video/mp4"
    assert client.get(recap["video_url"], headers={"Range": "bytes=0-99"}).status_code == 206       # iPhones ask for ranges
    saved = tmp_path / "recap.mp4"
    saved.write_bytes(video.content)
    assert "AI-generated - Afterglow" in media.comment(saved) and "Fan Highlight" in media.comment(saved)
    manifest = provenance.read(saved)
    assert manifest["state"] == "Valid" and manifest["manifest"]["title"] == "My recap (Afterglow)"
    for secret in (fan["ticket"], fanlink.handles()[fan["fan"]["fan_id"]], weak, strong):
        assert secret.encode() not in video.content

    # Only for them: not in the studio, not for another fan, not without a valid signature.
    assert client.get("/api/studio/edits").json() == []
    assert client.get("/api/me/highlight", headers=other["headers"]).json()["recap"] is None
    assert client.get("/api/me/highlight").status_code == client.post("/api/me/highlight").status_code == 401
    bare, _, query = recap["video_url"].partition("?")
    exp = dict(p.split("=") for p in query.split("&"))["exp"]
    assert client.get(bare).status_code == 422
    assert client.get(f"{bare}?exp={exp}&sig=nope").status_code == 404
    assert client.get(recap["video_url"].replace(f"exp={exp}", f"exp={int(exp) + 1}")).status_code == 404
    old = fanlink.signed_path(bare, now=time.time() - 7200)
    assert client.get(old).status_code == 404

    # A new recap replaces the old one, file included.
    add_clip(fan, path, seconds=8.0, energy=0.7, offset=1010.0)
    assert client.get("/api/me/highlight", headers=fan["headers"]).json()["usable_clips"] == 3
    again = make_recap(client, fan)
    assert again["id"] != recap["id"] and again["clips"] == 3 and not again["short"]
    assert client.get(recap["video_url"]).status_code == 404
    assert not (config.settings.data_dir / stored["render_path"]).exists()


@needs_ffmpeg
def test_held_simulated_and_repeated_clips_stay_out(data, make_fan):
    client, path = data
    fan = make_fan(client)
    nothing = client.post("/api/me/highlight", headers=fan["headers"])
    assert nothing.status_code == 409 and "Film a clip first" in nothing.json()["detail"]
    add_clip(fan, path, age="under16", parent=False, consent="artist_use")       # held: no parent confirmed
    add_clip(fan, path, source="simulated")
    assert client.post("/api/me/highlight", headers=fan["headers"]).status_code == 409
    sha = secrets.token_hex(32)
    first, second = add_clip(fan, path, sha=sha), add_clip(fan, path, sha=sha)
    assert [c.id for c in highlight.own_clips(fan["fan"]["fan_id"])] in ([first], [second])


@needs_ffmpeg
def test_a_clip_that_cannot_be_made_safe_is_left_out(data, make_fan, monkeypatch):
    client, path = data
    fan = make_fan(client)
    good, bad = add_clip(fan, path), add_clip(fan, path, energy=0.9)
    real = privacy_guard.blur_video
    monkeypatch.setattr(privacy_guard, "blur_video", lambda src, *a: (_ for _ in ()).throw(privacy_guard.GuardError("no"))
                        if bad in str(src) else real(src, *a))
    recap = make_recap(client, fan)
    assert recap["status"] == "ready" and recap["clips"] == 1
    assert json.loads(db.get("fan_highlights", "fan_id", fan["fan"]["fan_id"])["clip_ids"]) == [good]


def test_a_restart_does_not_leave_a_recap_waiting(data, make_fan):
    client, _ = data
    fan = make_fan(client)
    now = db.now_iso()
    db.insert("fan_highlights", {"fan_id": fan["fan"]["fan_id"], "id": "r1", "status": "rendering", "created_at": now,
                                 "updated_at": now})
    assert highlight.recover() == 1
    recap = client.get("/api/me/highlight", headers=fan["headers"]).json()["recap"]
    assert recap["status"] == "failed" and recap["video_url"] is None and "again" in recap["error"]


def test_the_fan_page_files_are_compressed():
    with TestClient(app) as client:
        icons = client.get("/app/vendor/lucide/lucide.min.js", headers={"Accept-Encoding": "gzip"})
    assert icons.headers["content-encoding"] == "gzip"
