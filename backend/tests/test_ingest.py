import importlib.util
import json
import subprocess
import sys

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import config, db, media
from app.main import app

pytestmark = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")

_spec = importlib.util.spec_from_file_location("afterglow_ingest_assets", config.SCRIPTS_DIR / "ingest_assets.py")
ingest = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ingest           # dataclasses look their module up while the module loads
_spec.loader.exec_module(ingest)

QUIET_UNTIL_S = 20          # the test track: quiet for 20 s, then loud for 20 s


def _ffmpeg(*args):
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def make_clip(path, *, tone=None, seconds=3):
    """A small landscape clip like the AI video generator's, with its own (different) sound or none."""
    video = ["-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={seconds}"]
    audio = ["-f", "lavfi", "-i", f"sine=frequency={tone}:duration={seconds}"] if tone else []
    _ffmpeg(*video, *audio, *media.video_encoder(), "-pix_fmt", "yuv420p",
            *(["-c:a", "aac", "-shortest"] if tone else []), str(path))


@pytest.fixture(scope="module")
def assets(tmp_path_factory):
    root = tmp_path_factory.mktemp("assets")
    clips, music = root / "clips", root / "music"
    clips.mkdir()
    music.mkdir()
    make_clip(clips / "peak_x.mp4", tone=300)           # one moment, two angles (moment_groups.json)
    make_clip(clips / "peak_y.mp4", tone=700)
    make_clip(clips / "wave_a.mp4", tone=500)           # one moment, two angles (shared prefix)
    make_clip(clips / "wave_b.mp4", tone=900)
    make_clip(clips / "calm.mp4")                       # no sound of its own
    (clips / "moment_groups.json").write_text(json.dumps({
        "groups": {"peak": {"energy": "high", "clips": [{"file": "peak_x.mp4", "zone": "Front-Left"},
                                                        {"file": "peak_y.mp4", "zone": "Back-Right", "crop_x": 0.3}]}},
        "clips": {"calm.mp4": {"energy": "calm", "zone": "Stands"}, "wave_a.mp4": {"zone": "Back-Left"}},
    }), encoding="utf-8")
    _ffmpeg("-f", "lavfi", "-i",
            f"aevalsrc='if(lt(t,{QUIET_UNTIL_S}),0.03,0.5)*sin(2*PI*440*t)':s=44100:d=40",
            "-c:a", "aac", "-b:a", "128k", str(music / "Glass Tide.m4a"))
    return clips, music


@pytest.fixture(scope="module")
def ingested(assets):
    clips, music = assets
    with TestClient(app) as client:
        first = ingest.run(clips, music, client=client, log=lambda *_: None)
        count = db.count("clips")
        plan = db.get("meta", "key", ingest.PLAN_KEY)["value"]
        second = ingest.run(clips, music, client=client, log=lambda *_: None)
        api = {}
        for r in first:
            fan = db.query_one("SELECT f.ticket_code FROM clips c JOIN fans f ON f.id = c.fan_id WHERE c.id = ?",
                               (r["clip_id"],))
            from app import seed
            headers = seed.api_login(client, fan["ticket_code"])
            api[r["file"]] = client.get(f"/api/clips/{r['clip_id']}", headers=headers).json()
    return {"first": {r["file"]: r for r in first}, "second": second, "count": count, "plan": plan,
            "count_after": db.count("clips"), "plan_after": db.get("meta", "key", ingest.PLAN_KEY)["value"],
            "api": api}


def test_every_clip_goes_through_the_fan_flow(ingested):
    first = ingested["first"]
    assert set(first) == {"peak_x.mp4", "peak_y.mp4", "wave_a.mp4", "wave_b.mp4", "calm.mp4"}
    for name, r in first.items():
        assert r["status"] == "uploaded" and r["clip_status"] == "available", (name, r)
        clip = ingested["api"][name]
        assert clip["source"] == "ai_generated" and clip["source_label"] == "AI-generated demo content"
        assert clip["song"] == "Glass Tide" and clip["zone"] == r["zone"]
        assert clip["filmed_at_source"] == "simulated"
        assert abs(clip["show_offset_s"] - (210 + r["offset_s"])) < 0.01     # song start + track offset
        assert clip["scan"]["_meta"]["virtual"] is False
    assert first["peak_x.mp4"]["zone"] == "Front-Left" and first["calm.mp4"]["zone"] == "Stands"


def test_normalized_clips_have_exactly_one_audio_stream(ingested):
    for name in ingested["first"]:
        facts = ingest.verify_output(config.settings.data_dir / "ingest" / name)
        assert facts["audio_streams"] == 1 and (facts["width"], facts["height"]) == (720, 1280)
    first = ingested["first"]
    assert first["peak_x.mp4"]["crowd_layer"] is True
    assert first["calm.mp4"]["crowd_layer"] is False
    assert all(r["visible_label"] for r in first.values()) or not media.find_font()


def test_angles_of_a_moment_share_the_music_section(ingested):
    first = ingested["first"]
    for a, b in (("peak_x.mp4", "peak_y.mp4"), ("wave_a.mp4", "wave_b.mp4")):
        assert (first[a]["track"], first[a]["offset_s"]) == (first[b]["track"], first[b]["offset_s"])
        assert first[a]["ticket_code"] != first[b]["ticket_code"]              # different fans
        assert first[a]["zone"] != first[b]["zone"]
    # their own sounds differed (300 Hz vs 700 Hz); now the audio matches
    x = media._decode_audio(config.settings.data_dir / "ingest" / "peak_x.mp4")
    y = media._decode_audio(config.settings.data_dir / "ingest" / "peak_y.mp4")
    n = min(len(x), len(y))
    assert np.corrcoef(x[:n], y[:n])[0, 1] > 0.9
    # different moments, different sections (no overlap), chosen by energy
    windows = sorted({(r["offset_s"], r["offset_s"] + r["duration_s"]) for r in first.values()})
    assert len(windows) == 3
    assert all(windows[i][1] <= windows[i + 1][0] for i in range(len(windows) - 1))
    assert first["peak_x.mp4"]["offset_s"] >= QUIET_UNTIL_S                    # loud half
    assert first["calm.mp4"]["offset_s"] + first["calm.mp4"]["duration_s"] <= QUIET_UNTIL_S   # quiet half


def test_ingest_is_idempotent(ingested):
    assert ingested["count_after"] == ingested["count"]
    assert ingested["plan_after"] == ingested["plan"]
    second = ingested["second"]
    assert len(second) == 5 and all(r["status"] == "skipped (already ingested)" for r in second)
    assert {r["clip_id"] for r in second} == {r["clip_id"] for r in ingested["first"].values()}


def test_moments_from_manifest_and_prefixes(tmp_path):
    for name in ("solo_a.mp4", "drop_a.mp4", "drop_b.mp4", "drop_c.mp4", "intro.mp4", "x_1.mp4"):
        (tmp_path / name).write_bytes(b"")
    (tmp_path / "moment_groups.json").write_text(json.dumps({
        "groups": {"opening": {"energy": "calm", "clips": ["intro.mp4", "x_1.mp4", "missing.mp4"]}}}),
        encoding="utf-8")
    moments = {m.key: m for m in ingest.load_moments(tmp_path, log=lambda *_: None)}
    assert sorted(moments) == ["clip:solo_a.mp4", "group:drop", "group:opening"]
    assert [c.path.name for c in moments["group:drop"].clips] == ["drop_a.mp4", "drop_b.mp4", "drop_c.mp4"]
    assert moments["group:opening"].energy == "calm"
    assert moments["group:drop"].energy is None                                  # measured from motion later

    (tmp_path / "moment_groups.json").write_text(json.dumps({
        "groups": {"one": {"clips": ["intro.mp4"]}, "two": {"clips": ["intro.mp4"]}}}), encoding="utf-8")
    with pytest.raises(ingest.IngestError):
        ingest.load_moments(tmp_path, log=lambda *_: None)


def test_verify_output_rejects_a_second_audio_stream(tmp_path):
    src = tmp_path / "two_audio.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=24:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=300:duration=1", "-f", "lavfi", "-i", "sine=frequency=600:duration=1",
            "-map", "0:v", "-map", "1:a", "-map", "2:a", *media.video_encoder(), "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(src))
    with pytest.raises(ingest.IngestError, match="2 audio streams"):
        ingest.verify_output(src)


def test_tracks_are_matched_to_setlist_songs(tmp_path):
    for name in ("Neon Tide.m4a", "Afterglow.m4a", "Mystery.m4a"):
        _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-c:a", "aac", str(tmp_path / name))
    tracks = {t.path.name: t.song for t in ingest.discover_tracks(tmp_path, log=lambda *_: None)}
    assert tracks == {"Neon Tide.m4a": "Neon Ferry", "Afterglow.m4a": "Afterglow", "Mystery.m4a": "Glass Tide"}
