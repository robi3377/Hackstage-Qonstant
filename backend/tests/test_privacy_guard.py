"""Privacy Guard (stage 7): crowd faces come out blurred, the stage does not; a clip without consent never gets into
an edit or the review queue; every edit has its label, its provenance manifest and, if asked, subtitles.

The faces are drawn by this file (ellipses and shading). No photo of anybody, real or generated, is used."""

import json
import subprocess
from datetime import timedelta
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import clip_review, config, db, fanlink, media, passport, privacy_guard as pg, provenance, seed, studio
from app import style_dna as sd
from app.main import app
from conftest import isolated_data

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
W, H, FPS = 720, 1280, 24
SONG = "Low Orbit Love"


# ----------------------------------------------------------------- drawn faces
def draw_face(size: int) -> tuple[np.ndarray, np.ndarray]:
    """(BGR image, mask) of a drawn face, `size` px wide."""
    w = size * 4
    h = int(w * 1.3)
    yy, xx = np.mgrid[0:h, 0:w]
    shade = 1.08 - 0.45 * (((xx - w * 0.45) / (w * 0.6)) ** 2 + ((yy - h * 0.45) / (h * 0.75)) ** 2)
    img = np.full((h, w, 3), (150, 175, 215), np.float32) * shade[..., None].astype(np.float32)

    def blob(cx, cy, rx, ry, color, soft=0.0, half=False):
        layer = np.zeros((h, w), np.float32)
        cv2.ellipse(layer, (int(cx * w), int(cy * h)), (max(1, int(rx * w)), max(1, int(ry * h))), 0, 180 if half else 0, 360, 1, -1)
        if soft:
            layer = cv2.GaussianBlur(layer, (0, 0), soft * w)
        img[:] = img * (1 - layer[..., None]) + np.array(color, np.float32) * layer[..., None]

    for x in (0.3, 0.7):
        blob(x, 0.42, 0.13, 0.06, (95, 115, 150), 0.02)
        blob(x, 0.42, 0.085, 0.032, (235, 235, 240))
        blob(x, 0.42, 0.036, 0.03, (40, 45, 60))
        blob(x, 0.335, 0.11, 0.016, (35, 40, 60), 0.006)
    blob(0.5, 0.57, 0.05, 0.1, (125, 150, 190), 0.02)
    for x in (0.46, 0.54):
        blob(x, 0.63, 0.022, 0.012, (60, 75, 110), 0.004)
    blob(0.5, 0.76, 0.16, 0.035, (70, 70, 165), 0.006)
    blob(0.5, 0.76, 0.12, 0.008, (40, 35, 80))
    blob(0.5, 0.2, 0.5, 0.2, (25, 28, 40), half=True)
    mask = np.zeros((h, w), np.uint8)
    cv2.ellipse(mask, (w // 2, h // 2), (int(w * 0.46), int(h * 0.47)), 0, 0, 360, 255, -1)
    small = (size, int(size * 1.3))
    return (cv2.resize(img.clip(0, 255).astype(np.uint8), small, interpolation=cv2.INTER_AREA),
            cv2.resize(mask, small, interpolation=cv2.INTER_AREA))


def face_clip(path: Path, faces: list[tuple[float, float, float]], seconds: float = 2.0) -> Path:
    """A clip with drawn faces at (center x, center y, width), as shares of the frame, drifting a little."""
    drawn = [(draw_face(round(size * W)), cx, cy) for cx, cy, size in faces]
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0",
         "-f", "lavfi", "-t", f"{seconds}", "-i", "sine=frequency=220:sample_rate=44100", *media.video_encoder(),
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], stdin=subprocess.PIPE)
    rng = np.random.default_rng(5)
    back = cv2.resize(rng.integers(15, 70, (40, 24, 3), np.uint8), (W, H), interpolation=cv2.INTER_CUBIC)
    for i in range(round(seconds * FPS)):
        frame = back.copy()
        for (img, mask), cx, cy in drawn:
            h, w = mask.shape
            x, y = int(cx * W - w / 2 + 6 * np.sin(i / 8)), int(cy * H - h / 2)
            a = (mask / 255.0)[..., None]
            frame[y:y + h, x:x + w] = (frame[y:y + h, x:x + w] * (1 - a) + img * a).astype(np.uint8)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0
    return path


def frames_of(path: Path, every: int = 6) -> list[np.ndarray]:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"select=not(mod(n\\,{every})),format=bgr24",
                          "-fps_mode", "passthrough", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return list(np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3))


def faces_found(image: np.ndarray) -> list[tuple[float, float]]:
    """Centers (shares of the frame) of the faces the detector is fairly sure about."""
    found = pg._detector(W, H).detect(image)[1]
    return [] if found is None else [((f[0] + f[2] / 2) / W, (f[1] + f[3] / 2) / H) for f in found if f[14] >= 0.6]


def detail(image: np.ndarray, cx: float, cy: float, size: float) -> float:
    """How much fine detail the middle of a face has (variance of the Laplacian)."""
    half = int(size * W * 0.35)
    x, y = int(cx * W), int(cy * H)
    return float(cv2.Laplacian(cv2.cvtColor(image[y - half:y + half, x - half:x + half], cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())


# -------------------------------------------------------------- crowd or stage
def track(cx, cy, width, score=0.9, start=0, n=15):
    box = np.array([cx * W - width * W / 2, cy * H - width * W * 0.65, width * W, width * W * 1.3])
    return pg.Track([(start + 2 * i, box.copy(), score) for i in range(n)])


def test_where_a_face_is_and_how_big_decides_crowd_or_stage():
    performer, fan, selfie = track(0.5, 0.4, 0.05), track(0.2, 0.8, 0.06), track(0.4, 0.45, 0.3)
    blur, star = pg.crowd([performer, fan, selfie], W, H, "Back-Left")
    assert blur == [fan, selfie] and star is performer                   # a big face at stage height is a fan up close
    close, band, neighbour = track(0.5, 0.4, 0.25, n=40), track(0.1, 0.6, 0.05), track(0.85, 0.5, 0.2)
    blur, star = pg.crowd([close, band, neighbour], W, H, "Front-Left")
    assert blur == [neighbour] and star is close                         # front zones: performer and band stay
    assert pg.crowd([track(0.5, 0.4, 0.25)], W, H, None)[1] is None      # an unknown zone gets the strict limits


def test_unsure_detections_blur_small_crowd_faces_but_not_banners_or_hands():
    banner, hand = track(0.3, 0.2, 0.3, score=0.75), track(0.5, 0.85, 0.32, score=0.76)
    dim_face = track(0.7, 0.8, 0.05, score=0.62)
    assert pg.crowd([banner, hand, dim_face], W, H, "Back-Left")[0] == [dim_face]
    assert pg.crowd([track(0.7, 0.8, 0.05, score=0.55)], W, H, "Back-Left")[0] == []


def test_an_audience_face_that_cannot_be_told_apart_blurs_everybody():
    alone = track(0.5, 0.4, 0.25)                                        # looks like the performer from a front zone
    assert pg.crowd([alone], W, H, "Front-Left")[0] == []
    blur, star = pg.crowd([alone], W, H, "Front-Left", audience_face=True)      # but Moment Scan saw a fan's face
    assert blur == [alone] and star is None


def test_a_track_survives_a_short_gap_and_is_held_at_both_ends():
    box = np.array([100.0, 900.0, 60.0, 80.0])
    tracks = pg.link([(0, [(box, 0.9)]), (2, []), (4, [(box + [8, 0, 0, 0], 0.9)]), (40, [(box, 0.9)])])
    assert [len(t.samples) for t in tracks] == [2, 1]                    # 36 frames later it is another track
    assert tracks[0].at(2, 0)[0] == 104 and tracks[0].at(10, 8) is not None and tracks[0].at(13, 8) is None


# -------------------------------------------------------------------- blurring
@needs_ffmpeg
def test_synthetic_crowd_faces_come_out_blurred_and_the_stage_stays_sharp(tmp_path):
    performer, fan, other = (0.5, 0.35, 0.1), (0.25, 0.8, 0.14), (0.72, 0.75, 0.07)
    src = face_clip(tmp_path / "in.mp4", [performer, fan, other])
    before = frames_of(src)
    assert all(len(faces_found(f)) == 3 for f in before)                 # the detector sees all three
    assert pg.blur_video(src, tmp_path / "out.mp4", "Back-Left") == 2
    after = frames_of(tmp_path / "out.mp4")
    for image in after:
        left = faces_found(image)
        assert len(left) == 1 and abs(left[0][1] - performer[1]) < 0.03  # only the performer is still a face
        for cx, cy, size in (fan, other):
            assert detail(image, cx, cy, size) < 0.1 * detail(before[0], cx, cy, size)
        assert detail(image, *performer) > 0.7 * detail(before[0], *performer)
    assert not list(tmp_path.glob("*.part.mp4"))


@needs_ffmpeg
def test_nothing_is_written_without_crowd_faces_and_a_missed_audience_face_is_an_error(tmp_path):
    src = face_clip(tmp_path / "stage.mp4", [(0.5, 0.35, 0.1)], seconds=1)
    assert pg.blur_video(src, tmp_path / "out.mp4", "Back-Left") == 0 and not (tmp_path / "out.mp4").exists()
    empty = face_clip(tmp_path / "empty.mp4", [], seconds=1)
    with pytest.raises(pg.GuardError, match="no face was found"):
        pg.blur_video(empty, tmp_path / "out.mp4", "Back-Left", audience_face=True)


# --------------------------------------------------- through the app, end to end
@pytest.fixture(scope="module")
def show(tmp_path_factory):
    """Two clips the artist may use (one with crowd faces), one Private, one by a 16-year-old (no licensing)."""
    mp = pytest.MonkeyPatch()
    mp.setattr(fanlink, "PBKDF2_ITERATIONS", 1_000)
    tmp = tmp_path_factory.mktemp("guard-clips")
    with isolated_data(tmp_path_factory.mktemp("guard-data")), TestClient(app) as client:
        clips, waiting = {}, []
        for i, (name, consent, born, faces) in enumerate((
                ("crowd", "artist_license", 1990, [(0.5, 0.35, 0.1), (0.3, 0.8, 0.14)]),
                ("teen", "artist_use", 2009, [(0.5, 0.35, 0.1)]),
                ("private", "private", 1990, [(0.5, 0.35, 0.1)]))):
            code = f"AG-GUARD-{i}"
            db.insert("tickets", {"code": code, "kind": "issued", "created_at": db.now_iso()})
            res = client.post("/api/fanlink/register", json={"ticket_code": code, "password": "concert-pass-1",
                                                             "birth_year": born, "zone": "Back-Left"})
            headers = {"Authorization": f"Bearer {res.json()['token']}"}
            assert client.put("/api/me/passport", json={"consent_level": consent}, headers=headers).status_code == 200
            path = face_clip(tmp / f"{name}.mp4", faces, seconds=6)
            filmed = (config.show_start() + timedelta(seconds=650 + 70 + 10 * i)).isoformat()        # a chorus
            clip = seed.api_upload(client, headers, path, filename=path.name, filmed_at=filmed, zone="Back-Left", source="upload")
            clips[name] = clip["id"]
            waiting.append((headers, clip["id"]))
        done = seed.api_wait(client, waiting, timeout_s=120)
        assert all(c["status"] == "available" for c in done.values())
        yield client, clips
        sd._jobs.join()
    mp.undo()


def make(client, **options) -> dict:
    res = client.post("/api/studio/edits", json={"song": SONG, "max_seconds": 14, **options})
    assert res.status_code == 201, res.text
    return res.json()


def video(client, edit, path: Path) -> Path:
    path.write_bytes(client.get(edit["video_url"]).content)
    return path


@needs_ffmpeg
def test_a_clip_without_consent_never_reaches_an_edit_or_the_review_queue(show, monkeypatch):
    client, clips = show
    queue = client.get("/api/artist/review/queue", params={"n": 20}).json()
    assert {c["clip_id"] for c in queue["cards"]} == {clips["crowd"], clips["teen"]}
    assert queue["left_out"] == {"count": 1, "simulated": 0}
    assert client.get(f"/api/artist/review/clips/{clips['private']}/video").status_code == 404
    assert client.post("/api/artist/review", json={"clip_id": clips["private"], "decision": "like"}).status_code == 404
    song = next(s for s in client.get("/api/studio/songs").json() if s["song"] == SONG)
    assert song["usable_clips"] == 2 and song["no_consent"] == 1 and song["no_consent_simulated"] == 0

    edit = make(client)
    assert clips["private"] not in json.dumps(edit) and edit["clip_count"] == 2
    assert client.post("/api/studio/edits", json={"song": SONG, "clip_ids": [clips["private"]]}).status_code == 422
    assert pg.record(clips["private"]) is None                           # its video is not even looked at

    # Even if a planner picked it by mistake, the last step asks the Clip Passport again.
    real = studio.usable_clips(SONG)[0]
    sneaked = studio.StudioClip(**{**real[0].__dict__, "id": clips["private"]})
    monkeypatch.setattr(studio, "usable_clips", lambda song, blur_crowd=True, include_test=False: ([sneaked], []))
    before = set(config.settings.renders_dir.glob("*"))
    res = client.post("/api/studio/edits", json={"song": SONG})
    assert res.status_code == 500 and "Clip Passport does not allow" in res.json()["detail"]
    assert set(config.settings.renders_dir.glob("*")) == before          # and leaves no file


@needs_ffmpeg
def test_an_edit_shows_no_crowd_face_unless_the_artist_switches_the_blur_off(show, tmp_path):
    client, clips = show
    safe = make(client, clip_ids=[clips["crowd"]])
    assert safe["safety"]["faces_blurred"] and safe["safety"]["crowd_faces"] == 1
    shown = [faces_found(f) for f in frames_of(video(client, safe, tmp_path / "safe.mp4"), every=15)]
    assert all(y < 0.5 for faces in shown for _, y in faces) and any(shown)     # the performer is there, the crowd is not
    raw = make(client, clip_ids=[clips["crowd"]], blur_crowd=False)
    assert raw["safety"]["faces_blurred"] is False and raw["safety"]["crowd_faces"] is None
    assert any(y > 0.6 for f in frames_of(video(client, raw, tmp_path / "raw.mp4"), every=15) for _, y in faces_found(f))


@needs_ffmpeg
def test_a_flagged_clip_is_used_only_blurred_and_only_after_its_check(show):
    client, clips = show
    row = db.get("clips", "id", clips["crowd"])
    scan = json.loads(row["scan_json"])
    db.update("clips", "id", clips["crowd"], {"scan_json": db.dumps({**scan, "faces": {"foreground_faces": True}})})
    try:
        usable = lambda blur: {c.id for c in studio.usable_clips(SONG, blur)[0]}      # noqa: E731
        assert clips["crowd"] in usable(True) and clips["crowd"] not in usable(False)
        db.execute("UPDATE face_checks SET version = 'old' WHERE clip_id = ?", (clips["crowd"],))
        assert clips["crowd"] not in usable(True)
        assert pg.check_all() == 1 and clips["crowd"] in usable(True)
    finally:
        db.update("clips", "id", clips["crowd"], {"scan_json": row["scan_json"]})


def test_no_face_data_is_stored(show):
    columns = {r["name"] for r in db.query_all("PRAGMA table_info(face_checks)")}
    assert columns == {"clip_id", "version", "crowd_faces", "file_path", "problem", "checked_at"}


@needs_ffmpeg
def test_every_edit_carries_a_valid_manifest_that_leads_to_no_fan(show, tmp_path):
    client, clips = show
    edit = make(client)
    assert edit["safety"]["provenance"] == "c2pa" and edit["safety"]["ai_label"]
    assert edit["ai_label"] == "AI-generated - Afterglow"
    assert edit["safety"]["not_licensable_clips"] == 1                   # the 16-year-old's clip: never licensed
    found = client.get(f"/api/studio/edits/{edit['id']}/provenance").json()
    assert found["kind"] == "c2pa" and found["state"] == "Valid" and "not trusted" in found["signed_by"]
    facts = next(a["data"] for a in found["manifest"]["assertions"] if a["label"] == provenance.ASSERTION)
    assert facts["label"] == "AI-generated - Afterglow" and facts["who"]["artist"] == "Mira Vale"
    assert facts["sources"] == [{"kind": "fan clip, used with the fan's consent", "count": 2}]
    assert facts["privacy"]["crowd_faces_blurred"] and facts["privacy"]["face_recognition"] is False
    assert any("YuNet" in t["tool"] for t in facts["ai_tools"])
    path = video(client, edit, tmp_path / "edit.mp4")
    public = json.dumps(found) + path.read_bytes().decode("latin-1")
    for secret in (*clips.values(), "AG-GUARD", "Back-Left"):
        assert secret not in public
    assert "AI-generated - Afterglow" in media.comment(path)

    data = bytearray(path.read_bytes())                                  # change the video: the manifest says so
    at = data.rindex(b"mdat") + 2000
    data[at:at + 64] = bytes(64)
    path.write_bytes(data)
    assert provenance.read(path)["state"] == "Invalid"


@needs_ffmpeg
def test_the_sidecar_takes_over_when_signing_fails(show, monkeypatch):
    client, _ = show
    def broken(*_args):
        raise RuntimeError("no native library here")
    monkeypatch.setattr(provenance, "_sign", broken)
    edit = make(client)
    assert edit["safety"]["provenance"] == "sidecar" and "no native library" in edit["safety"]["provenance_note"]
    found = client.get(f"/api/studio/edits/{edit['id']}/provenance").json()
    assert found["kind"] == "sidecar" and found["state"] == "Valid" and found["signed_by"] is None
    assert [a["label"] for a in found["manifest"]["assertions"]] == ["c2pa.actions.v2", provenance.ASSERTION]


@needs_ffmpeg
def test_subtitles_are_burned_in_only_when_asked(show, tmp_path):
    client, clips = show
    plain, subtitled = (make(client, clip_ids=[clips["teen"]], subtitles=on) for on in (False, True))
    assert plain["safety"]["subtitles"] is False and subtitled["safety"]["subtitle_lines"] >= 1
    a, b = (frames_of(video(client, e, tmp_path / f"{i}.mp4"), every=30)[-1].astype(int) for i, e in enumerate((plain, subtitled)))
    changed = np.abs(a - b).mean(axis=2) > 60
    rows = np.where(changed.any(axis=1))[0]
    assert changed.sum() > 500 and rows.min() > 0.6 * H and rows.max() < 0.8 * H       # only the subtitle band
    assert (b[changed] > 200).all(axis=1).any()                                         # white text


def test_licensing_rules_stay_with_the_passport():
    teen = passport.evaluate(consent_level="artist_use", age_group="16to17", parent_consent=False, song=SONG)
    assert teen.uses["artist_edits"].allowed and not teen.licensable


def test_edits_from_before_privacy_guard_say_so(show):
    client, _ = show
    now = db.now_iso()
    db.insert("edits", {"id": "old-edit", "batch_id": "old", "variant": 0, "song": SONG, "status": "failed",
                        "created_at": now, "updated_at": now})
    old = client.get("/api/studio/edits/old-edit").json()["safety"]
    assert old["faces_blurred"] is False and old["provenance"] is None and old["ai_label"] is True


def test_the_review_queue_counts_what_the_passport_keeps_out(show):
    assert clip_review.queue()["left_out"]["count"] == passport.left_out()["count"] == 1
