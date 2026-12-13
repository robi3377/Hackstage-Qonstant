"""Privacy Guard: blurs the faces of the crowd in a copy of the clip, which is what an edit is cut from.

Detection only. A small neural network (YuNet, bundled in app/models, run by OpenCV on this computer) says
where a face is, never whose. Boxes live in memory while a clip is processed; what is kept is the blurred
copy and one number, how many crowd faces it has.

1. detect(): faces in the clip, DETECT_FPS times per second.
2. link(): the same spot over time becomes a track, so a decision holds for a whole face and does not flicker.
3. crowd(): which tracks are crowd and which are the stage, from where the face is and how big it is:
   - below the stage line of the zone the fan filmed from: crowd;
   - above it, but bigger than a performer can look from that zone: a fan close to the camera, so crowd;
   - above it: the stage. In the front zones the longest-held big face is the performer; another big face
     next to it at the same time is crowd.
   When Moment Scan saw an audience face in the foreground and none of the above found it, every face is blurred.
   When the detector finds no face at all in such a clip, the clip is not safe to use and stays out of edits.
4. The faces are pixelated, blurred and written to data/blurred/<clip>.mp4 (video only, FPS frames per second).
   This happens on the video's own YUV planes, so the color of everything else does not change.

Known limit: there is no recognition, so a fan filmed from a front zone at the performer's size and height,
while the performer is out of the picture, is taken for the performer (unless Moment Scan flags it).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from . import config, db, media

log = logging.getLogger("afterglow.privacy")
cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)

MODEL = config.APP_DIR / "models" / "face_detection_yunet_2026may.onnx"
VERSION = "yunet-2026may-1"           # stored with each result: a new version checks every clip again
FPS = 30
DETECT_EVERY = 2                      # frames
LONG_SIDE = 1280                      # px of the blurred copy, the height of an edit
MIN_SCORE = 0.5
TIMEOUT_S = 600

# Share of the frame height above which the stage is, and the widest a performer's face gets (share of the width).
FRONT_ZONES = ("Front-Left", "Front-Right")
STAGE_LINE, STAGE_LINE_FRONT = 0.56, 0.72
STAGE_FACE, STAGE_FACE_FRONT = 0.13, 0.36
BAND_FACE = 0.10                      # front zones: smaller faces on the stage are the band behind the performer
BIG_FACE = 0.15                       # a real face this wide is easy to detect: an unsure one is a hand or a jacket
SURE = 0.82

GAP_S = 0.5                           # a face may be missed this long and still be the same track
HOLD_S = 0.25                         # blur a little before the first and after the last sighting
GROW = (1.5, 1.6)                     # the blurred ellipse, relative to the face box


class GuardError(RuntimeError):
    """The clip could not be made safe. An edit is never made from it."""


@dataclass
class Track:
    samples: list[tuple[int, np.ndarray, float]] = field(default_factory=list)    # frame, (x, y, w, h), score

    def add(self, i: int, box: np.ndarray, score: float) -> None:
        self.samples.append((i, box, score))

    @property
    def last(self) -> tuple[int, np.ndarray, float]:
        return self.samples[-1]

    @property
    def best(self) -> float:
        return max(s for _, _, s in self.samples)

    def width(self) -> float:
        return float(np.median([b[2] for _, b, _ in self.samples]))

    def center_y(self) -> float:
        return float(np.median([b[1] + b[3] / 2 for _, b, _ in self.samples]))

    def frames(self) -> set[int]:
        return {i for i, _, _ in self.samples}

    def at(self, i: int, hold: int) -> np.ndarray | None:
        """The box at frame i: interpolated between sightings, held for `hold` frames at both ends."""
        first, last = self.samples[0][0], self.samples[-1][0]
        if i < first - hold or i > last + hold:
            return None
        xs = [s[0] for s in self.samples]
        return np.array([np.interp(i, xs, [s[1][k] for s in self.samples]) for k in range(4)])


# ---------------------------------------------------------------------------
# Finding faces
# ---------------------------------------------------------------------------
def _detector(width: int, height: int):
    if not MODEL.is_file():
        raise GuardError("The face detection model is missing (backend/app/models).")
    return cv2.FaceDetectorYN.create(str(MODEL), "", (width, height), MIN_SCORE, 0.3, 5000)


def _color_tags(path: Path) -> str:
    """A setparams filter with the clip's color tags, so a player shows the copy exactly like the original."""
    proc = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json", "-show_entries",
                           "stream=color_range,color_space,color_primaries,color_transfer", str(path)],
                          capture_output=True, text=True, timeout=media.PROBE_TIMEOUT_S, check=False)
    tags = ((json.loads(proc.stdout or "{}").get("streams") or [{}])[0])
    names = {"color_range": "range", "color_space": "colorspace", "color_primaries": "color_primaries",
             "color_transfer": "color_trc"}
    known = [f"{names[k]}={v}" for k, v in tags.items() if k in names and v not in ("unknown", "reserved")]
    return f"setparams={':'.join(known)}" if known else "null"


def _decode(path: Path, width: int, height: int):
    """I420 frames (rows: Y, then U and V) at FPS, phone rotation applied."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:v:0", "-an",
           "-vf", f"fps={FPS},scale={width}:{height}:flags=bicubic,format=yuv420p", "-f", "rawvideo", "pipe:1"]
    # stderr is dropped: a full pipe that nobody reads would stop ffmpeg.
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    killer = threading.Timer(TIMEOUT_S, proc.kill)
    killer.start()
    size, count = width * height * 3 // 2, 0
    try:
        while len(buf := proc.stdout.read(size)) == size:
            count += 1
            yield np.frombuffer(buf, np.uint8).reshape(height * 3 // 2, width)
        if proc.wait() != 0 or not count:
            raise GuardError("The video could not be read for the face check.")
    finally:
        killer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def _same_place(a: np.ndarray, b: np.ndarray) -> bool:
    size = max(a[2], b[2])
    apart = np.hypot(a[0] + a[2] / 2 - b[0] - b[2] / 2, a[1] + a[3] / 2 - b[1] - b[3] / 2)
    return bool(apart < 0.8 * size and 0.5 < a[2] / max(b[2], 1e-6) < 2)


def link(found: list[tuple[int, list[tuple[np.ndarray, float]]]]) -> list[Track]:
    """Detections per frame -> tracks, by position and size only."""
    tracks: list[Track] = []
    for i, boxes in found:
        for box, score in sorted(boxes, key=lambda b: -b[1]):
            near = [t for t in tracks if 0 < i - t.last[0] <= GAP_S * FPS and _same_place(t.last[1], box)]
            if near:
                max(near, key=lambda t: t.last[0]).add(i, box, score)
            else:
                tracks.append(Track([(i, box, score)]))
    return tracks


# ---------------------------------------------------------------------------
# Crowd or stage
# ---------------------------------------------------------------------------
def _likely(t: Track) -> bool:
    """In the crowd a false alarm costs nothing but a soft patch, so a short or unsure sighting is enough."""
    return t.best >= 0.75 or (len(t.samples) >= 3 and t.best >= 0.6)


def _certain(t: Track) -> bool:
    """At stage height a false alarm would blur a banner or the performer's jacket, so it takes a sure face."""
    return t.best >= SURE and len(t.samples) >= 3 and float(np.mean([s for _, _, s in t.samples])) >= 0.72


def _on_top_of(a: Track, b: Track) -> bool:
    """a is a second box on b's face: its center is inside b's box most of the time they share."""
    other = {i: box for i, box, _ in b.samples}
    shared = [(box, other[i]) for i, box, _ in a.samples if i in other]
    inside = sum(1 for p, q in shared if q[0] <= p[0] + p[2] / 2 <= q[0] + q[2] and q[1] <= p[1] + p[3] / 2 <= q[1] + q[3])
    return bool(shared) and inside * 2 > len(shared)


def crowd(tracks: list[Track], width: int, height: int, zone: str | None,
          audience_face: bool = False) -> tuple[list[Track], Track | None]:
    """(tracks to blur, the performer's track or None)."""
    front = zone in FRONT_ZONES
    line = (STAGE_LINE_FRONT if front else STAGE_LINE) * height
    widest = (STAGE_FACE_FRONT if front else STAGE_FACE) * width
    blur, stage = [], []
    for t in tracks:
        if t.center_y() > line:
            if _likely(t) and (t.width() <= BIG_FACE * width or t.best >= SURE):
                blur.append(t)
        elif t.width() > widest:
            if _certain(t):
                blur.append(t)
        elif _certain(t):
            stage.append(t)
    performer = max(stage, key=lambda t: len(t.samples) * t.width(), default=None)
    if performer is not None and front:
        for t in stage:
            together = len(t.frames() & performer.frames())
            if t is not performer and t.width() > BAND_FACE * width and together >= 3 and not _on_top_of(t, performer):
                blur.append(t)
    if audience_face and not blur:          # somebody in the audience is visible and it is not clear who: blur everybody
        return [t for t in tracks if _likely(t)], None
    return blur, performer


# ---------------------------------------------------------------------------
# Blurring
# ---------------------------------------------------------------------------
def _ellipse(shape: tuple[int, int], box: np.ndarray, grow: tuple[float, float]) -> tuple[np.ndarray, tuple[int, int, int, int]] | None:
    """(soft mask, x0, y0, x1, y1) of an ellipse around a face box, cut to the frame."""
    h, w = shape
    cx, cy, rx, ry = box[0] + box[2] / 2, box[1] + box[3] / 2, box[2] * grow[0] / 2, box[3] * grow[1] / 2
    x0, y0, x1, y1 = max(0, int(cx - rx)), max(0, int(cy - ry)), min(w, int(cx + rx) + 1), min(h, int(cy + ry) + 1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    yy, xx = np.mgrid[y0:y1, x0:x1]
    r = np.sqrt(((xx - cx) / max(1.0, rx)) ** 2 + ((yy - cy) / max(1.0, ry)) ** 2)
    return np.clip((1.0 - r) / 0.15, 0, 1).astype(np.float32), (x0, y0, x1, y1)      # solid, soft only at the rim


def _hide_plane(plane: np.ndarray, boxes: list[np.ndarray], keep: np.ndarray | None) -> None:
    for box in boxes:
        soft = _ellipse(plane.shape, box, GROW)
        if soft is None:
            continue
        mask, (x0, y0, x1, y1) = soft
        safe = _ellipse(plane.shape, keep, (1.1, 1.1)) if keep is not None else None
        if safe is not None:
            full = np.zeros(plane.shape, np.float32)
            sx0, sy0, sx1, sy1 = safe[1]
            full[sy0:sy1, sx0:sx1] = safe[0]
            mask = mask * (1 - full[y0:y1, x0:x1])
        region = plane[y0:y1, x0:x1]
        # About 4 blocks across the face: eyes, nose and mouth are gone before the blur smooths the blocks.
        block = max(2.0, box[2] / 4)
        tiny = cv2.resize(region, (max(1, round((x1 - x0) / block)), max(1, round((y1 - y0) / block))), interpolation=cv2.INTER_AREA)
        flat = cv2.GaussianBlur(cv2.resize(tiny, (x1 - x0, y1 - y0), interpolation=cv2.INTER_LINEAR), (0, 0), block / 2)
        plane[y0:y1, x0:x1] = np.rint(region * (1 - mask) + flat * mask).astype(np.uint8)


def hide(frame: np.ndarray, boxes: list[np.ndarray], keep: np.ndarray | None = None) -> np.ndarray:
    """A copy of an I420 frame with every box pixelated and blurred. `keep`: the performer's face, left as it is."""
    out = frame.copy()
    height, width = frame.shape[0] * 2 // 3, frame.shape[1]
    _hide_plane(out[:height], boxes, keep)
    half = (None if keep is None else keep / 2)
    for k in range(2):                        # U and V, at half the size
        start = height * width + k * (height * width // 4)
        chroma = out.reshape(-1)[start:start + height * width // 4].reshape(height // 2, width // 2)
        _hide_plane(chroma, [b / 2 for b in boxes], half)
    return out


def blur_video(src: Path, dst: Path, zone: str | None, audience_face: bool = False) -> int:
    """Write a copy of src with the crowd's faces blurred to dst. Returns how many; 0 writes nothing."""
    info = media.probe(src)
    width, height = media._fit(info["width"], info["height"], LONG_SIDE)
    detector, found = _detector(width, height), []
    for i, frame in enumerate(_decode(src, width, height)):
        if i % DETECT_EVERY == 0:
            faces = detector.detect(cv2.cvtColor(frame, cv2.COLOR_YUV2BGR_I420))[1]
            found.append((i, [] if faces is None else [(f[:4].astype(float), float(f[14])) for f in faces]))
    blur, performer = crowd(link(found), width, height, zone, audience_face)
    if not blur:
        if audience_face:
            raise GuardError("Moment Scan saw an audience face in this clip, but no face was found to blur.")
        return 0
    hold = round(HOLD_S * FPS)
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(f"{dst.stem}.part.mp4")
    encoder = (["-c:v", "libx264", "-preset", "veryfast", "-crf", "16"] if "libx264" in media.video_encoder()
               else ["-c:v", "mpeg4", "-q:v", "2"])
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{width}x{height}", "-r", str(FPS),
           "-i", "pipe:0", "-an", "-vf", _color_tags(src), *encoder, "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(part)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        for i, frame in enumerate(_decode(src, width, height)):
            boxes = [b for b in (t.at(i, hold) for t in blur) if b is not None]
            keep = performer.at(i, 0) if performer is not None and boxes else None
            proc.stdin.write((hide(frame, boxes, keep) if boxes else frame).tobytes())
        proc.stdin.close()
        if proc.wait(TIMEOUT_S) != 0:
            raise GuardError("The blurred copy could not be written.")
        os.replace(part, dst)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuardError("The blurred copy could not be written.") from exc
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        part.unlink(missing_ok=True)
    return len(blur)


# ---------------------------------------------------------------------------
# One result per clip
# ---------------------------------------------------------------------------
_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


def audience_face(scan: dict) -> bool:
    return bool((scan.get("faces") or {}).get("foreground_faces"))


def record(clip_id: str) -> dict | None:
    """The stored result of the face check, or None if this version has not checked the clip yet."""
    row = db.get("face_checks", "clip_id", clip_id)
    if not row or row["version"] != VERSION:
        return None
    if row["file_path"] and not (config.settings.data_dir / row["file_path"]).is_file():
        return None
    return row


def check(clip_id: str) -> dict:
    """Check one clip and make its blurred copy if it has crowd faces. Done once; only a failed check runs again."""
    with _locks[clip_id]:
        done = record(clip_id)
        if done and not done["problem"]:
            return done
        clip = db.get("clips", "id", clip_id)
        if not clip or not clip["file_path"]:
            raise GuardError("The clip has no video to check for faces.")
        rel, faces, problem = f"blurred/{clip_id}.mp4", 0, None
        try:
            faces = blur_video(config.settings.data_dir / clip["file_path"], config.settings.data_dir / rel, clip["zone"],
                               audience_face(json.loads(clip["scan_json"] or "{}")))
        except (GuardError, media.MediaError, cv2.error) as exc:
            problem = str(exc)[:300]
            log.warning("clip %s: face check: %s", clip_id, problem)
        db.execute("INSERT INTO face_checks (clip_id, version, crowd_faces, file_path, problem, checked_at) "
                   "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(clip_id) DO UPDATE SET version = excluded.version, "
                   "crowd_faces = excluded.crowd_faces, file_path = excluded.file_path, problem = excluded.problem, "
                   "checked_at = excluded.checked_at",
                   (clip_id, VERSION, faces, rel if faces else None, problem, db.now_iso()))
        return record(clip_id)


def safe_files(clip_ids: list[str]) -> tuple[dict[str, str], int]:
    """({clip id: the video an edit may show}, crowd faces blurred in all). Raises GuardError if one is not safe."""
    files, faces = {}, 0
    for clip_id in dict.fromkeys(clip_ids):
        row = check(clip_id)
        if row["problem"]:
            raise GuardError(f"A clip could not be checked for faces: {row['problem']}")
        source = row["file_path"] or db.get("clips", "id", clip_id)["file_path"]
        files[clip_id] = str(config.settings.data_dir / source)
        faces += row["crowd_faces"]
    return files, faces


def why_not(clip_id: str, scan: dict, blur: bool) -> str | None:
    """Why a clip must stay out of an edit, or None. Cheap: reads the stored result, never checks a video."""
    flagged = audience_face(scan)
    if not blur:
        return "An audience face is in the foreground and Blur crowd is off." if flagged else None
    row = record(clip_id)
    if row and row["problem"]:
        return f"The face check failed: {row['problem']}"
    if flagged and not row:
        return "An audience face is in the foreground and the face check has not run yet."
    return None


def on_clip_available(clip_id: str) -> None:
    """Check a new clip right away, so the first edit does not wait for it. Only clips the artist may use."""
    allowed = db.query_one("SELECT 1 AS ok FROM clips c JOIN passports p ON p.clip_id = c.id WHERE c.id = ? AND "
                           "p.consent_artist_use = 1 AND c.source != 'simulated' AND c.file_path != ''", (clip_id,))
    if allowed:
        check(clip_id)


def check_all() -> int:
    """Check every usable clip that has no good result yet (for example from before this module). Returns how many."""
    rows = db.query_all("SELECT c.id FROM clips c JOIN passports p ON p.clip_id = c.id WHERE c.status = 'available' "
                        "AND p.consent_artist_use = 1 AND c.source != 'simulated' AND c.file_path != ''")
    todo = [r["id"] for r in rows if (record(r["id"]) or {"problem": "not checked"})["problem"]]
    for clip_id in todo:
        check(clip_id)
    return len(todo)


def warm_up() -> None:
    """check_all() in the background at server start (scripts/run.sh sets AFTERGLOW_WARMUP=1)."""
    def run() -> None:
        try:
            log.info("face check: %d clips checked", check_all())
        except Exception:                     # an edit checks its own clips again anyway
            log.exception("the face check at startup stopped")
    threading.Thread(target=run, name="face-check", daemon=True).start()
