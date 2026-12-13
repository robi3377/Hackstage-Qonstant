import json
import subprocess
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, db, media, seed, studio
from app.main import app

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
SONG = "Low Orbit Love"


def clip(cid, start, dur=6.0, quality=0.8, energy=0.5, cut=None):
    return studio.StudioClip(id=cid, path=f"{cid}.mp4", start_s=start, duration_s=dur, zone="Front-Left",
                             source="upload", quality=quality, energy=[energy] * int(dur),
                             cut=cut or (0.0, dur), has_audio=True)


def test_overlapping_clips_are_angles_of_one_moment():
    groups = studio.group_moments([clip("c", 720), clip("a", 700), clip("b", 702), clip("d", 724.5)])
    assert [[c.id for c in g] for g in groups] == [["a", "b"], ["c", "d"]]       # d overlaps c by 1.5 s
    apart = studio.group_moments([clip("x", 700), clip("y", 705.5)])             # 0.5 s overlap: two moments
    assert [[c.id for c in g] for g in apart] == [["x"], ["y"]]


def test_multi_angle_segment_cuts_between_angles_with_one_audio():
    a, b = clip("a", 700, dur=8, quality=0.9), clip("b", 701, dur=6, quality=0.6)
    seg = studio._segment([a, b])
    assert seg["kind"] == "multi_angle" and seg["angles"] == 2
    assert seg["show_start_s"] == 701 and seg["show_end_s"] == 707                # where both filmed
    assert seg["audio"][0] is a                                                   # one continuous audio
    ids = [s[0].id for s in seg["shots"]]
    assert set(ids) == {"a", "b"} and all(x != y for x, y in zip(ids, ids[1:]))   # alternating cuts
    for c, start, end in seg["shots"]:
        assert 0 <= start < end <= c.duration_s + 1e-6
        assert abs((end - start) - studio.SHOT_S) < 0.3


def test_single_clip_keeps_its_most_energetic_part():
    c = clip("s", 300, dur=12)
    c.energy = [0.1] * 6 + [0.9] * 6
    seg = studio._segment([c])
    assert seg["kind"] == "single"
    assert seg["shots"][0][1] == 6.0 and seg["shots"][0][2] == 12.0               # SINGLE_MAX_S, the loud half


def test_plan_respects_max_seconds_and_show_order():
    clips = [clip(f"c{i}", 650 + i * 30, energy=0.2 + i * 0.1) for i in range(6)]
    plan = studio.plan_edit(clips, max_seconds=12)
    assert sum(s["show_end_s"] - s["show_start_s"] for s in plan) <= 12.01
    assert [s["show_start_s"] for s in plan] == sorted(s["show_start_s"] for s in plan)
    assert {s["shots"][0][0].id for s in plan} == {"c4", "c5"}                    # the strongest moments
    assert len(studio.plan_edit([clip("long", 0, dur=30)], max_seconds=3)) == 1   # never empty


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def upload_synthetic(client, synth, tmp_path, headers, name, *, start_s, seed_n, zone="Front-Left"):
    filmed_at = (config.show_start() + timedelta(seconds=start_s)).isoformat()
    path = tmp_path / name
    synth.make_clip(path, duration=6, width=180, height=320, fps=24, sponsor="Quilla Water", seed=seed_n,
                    filmed_at=filmed_at)
    return seed.api_upload(client, headers, path, filename=name, filmed_at=filmed_at, zone=zone, source="upload")


@needs_ffmpeg
def test_render_an_edit_through_the_api(client, make_fan, synth, tmp_path):
    fan_a, fan_b = make_fan(client), make_fan(client, zone="Back-Right")
    private = make_fan(client, consent="private")
    a = upload_synthetic(client, synth, tmp_path, fan_a["headers"], "angle-a.mp4", start_s=700, seed_n=7)
    b = upload_synthetic(client, synth, tmp_path, fan_b["headers"], "angle-b.mp4", start_s=701, seed_n=8,
                         zone="Back-Right")
    p = upload_synthetic(client, synth, tmp_path, private["headers"], "private.mp4", start_s=760, seed_n=9)
    done = seed.api_wait(client, [(fan_a["headers"], a["id"]), (fan_b["headers"], b["id"]),
                                  (private["headers"], p["id"])], timeout_s=120)
    assert all(c["status"] == "available" for c in done.values())

    listed = client.get("/api/studio/clips", params={"song": SONG}).json()
    mine = {c["id"]: c for c in listed["clips"] if c["id"] in (a["id"], b["id"])}
    assert len(mine) == 2 and mine[a["id"]]["moment"] == mine[b["id"]]["moment"] and mine[a["id"]]["angles"] >= 2
    assert p["id"] not in {c["id"] for c in listed["clips"]}                    # Passport: private
    text = json.dumps(listed)
    assert fan_a["ticket"] not in text and "fan" not in text.replace("fan_credits", "")

    songs = {s["song"]: s for s in client.get("/api/studio/songs").json()}
    assert songs[SONG]["usable_clips"] >= 2 and songs[SONG]["multi_angle_moments"] >= 1

    res = client.post("/api/studio/edits", json={"song": SONG, "clip_ids": [a["id"], b["id"]], "max_seconds": 10})
    assert res.status_code == 201, res.text
    edit = res.json()
    assert edit["status"] == "ready" and edit["ai_label"] == "AI-generated - Afterglow"
    assert edit["multi_angle_segments"] == 1 and edit["clip_count"] == 2 and 4 <= edit["duration_s"] <= 10
    prov = edit["provenance"]
    assert prov["ai_generated"] is True and prov["fan_credits"].startswith("None")
    for fan in (fan_a, fan_b):                                                  # no fan details anywhere
        assert fan["ticket"] not in json.dumps(edit)
    assert all(set(c) == {"clip_id", "source", "zone"} for c in prov["clips"])

    video = client.get(edit["video_url"])
    assert video.status_code == 200 and video.headers["content-type"] == "video/mp4"
    out = tmp_path / "edit.mp4"
    out.write_bytes(video.content)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format_tags=comment",
         "-of", "json", str(out)], capture_output=True, text=True, check=True).stdout)
    streams = probe["streams"]
    assert [s["codec_type"] for s in streams].count("audio") == 1
    video_stream = next(s for s in streams if s["codec_type"] == "video")
    assert (video_stream["width"], video_stream["height"]) == (720, 1280)
    assert "AI-generated - Afterglow" in probe["format"]["tags"]["comment"]

    assert client.get(f"/api/studio/edits/{edit['id']}").json()["id"] == edit["id"]
    assert edit["id"] in {e["id"] for e in client.get("/api/studio/edits", params={"song": SONG}).json()}

    assert client.post("/api/studio/edits", json={"song": SONG, "clip_ids": [p["id"]]}).status_code == 422
    assert client.post("/api/studio/edits", json={"song": SONG, "clip_ids": []}).status_code == 409
    assert client.post("/api/studio/edits", json={"song": "Not A Song"}).status_code == 404
    assert client.get("/api/studio/edits/nope/video").status_code == 404


@needs_ffmpeg
def test_an_edit_is_never_rendered_without_its_label(tmp_path, monkeypatch, synth):
    src = tmp_path / "x.mp4"
    synth.make_clip(src, duration=2, width=180, height=320, fps=24, seed=1)
    c = clip("x", 0, dur=2)
    c.path = str(src)
    monkeypatch.setattr(studio.media, "find_font", lambda: str(tmp_path / "missing-font.ttf"))
    with pytest.raises(studio.RenderError, match="AI label"):
        studio.render(studio.plan_edit([c]), tmp_path / "out.mp4", song=SONG)
