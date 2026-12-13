"""Fan Highlight: a short recap (15 to 20 seconds) made only from one fan's own clips, for that fan only.

- The clips: the fan's own, available, with a video, and allowed by the Clip Passport (a held clip, under 16 without a
  parent's confirmation, is not). "Private" clips are in: a recap shows them to nobody else. The same video twice counts once.
- The cut: the strongest window of each clip, strongest first. With few clips the windows get longer. When there is less
  footage than 15 seconds the recap is simply shorter, and the page says so; nothing is repeated to fill the time.
- Safety: the same step as every edit (studio.produce): crowd faces blurred, "AI-generated - Afterglow" on screen and in
  the metadata, a provenance manifest.
- Only for them: recaps are in their own table, so the Artist Studio never lists one, there is no name in the video, and
  the video's address is signed, works for an hour, and is given to the signed-in fan only. A new recap replaces the old.

Rendering runs in the background (one recap at a time); the page asks for the status.

- POST /api/me/highlight                  start making the recap (202)
- GET  /api/me/highlight                  which clips can be used, and the latest recap
- GET  /api/highlights/{id}/video?exp&sig the MP4
"""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db, fanlink, passport, privacy_guard, studio

log = logging.getLogger("afterglow.highlight")

MADE_BY = "Afterglow Fan Highlight"
TITLE = "My recap (Afterglow)"
TARGET_S, FULL_S = 18.0, 15.0      # what a recap aims for, and the shortest one that is not called short
MAX_SHOTS = 6
SHOT_S, SHOT_STEP_S = 3.0, 0.25    # the shortest shot; with few clips shots grow in these steps
MIN_FOOTAGE_S = 3.0

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recap")


# ---------------------------------------------------------------------------
# Choosing
# ---------------------------------------------------------------------------
def own_clips(fan_id: int, include_test: bool = False) -> list[studio.StudioClip]:
    """The fan's clips that can be in their recap, newest first. Synthetic test clips only with include_test."""
    rows = db.query_all(
        "SELECT c.* FROM clips c JOIN passports p ON p.clip_id = c.id WHERE c.fan_id = ? AND c.status = 'available' "
        "AND p.consent_processing = 1 AND c.source != 'simulated' AND c.file_path != '' AND c.show_offset_s IS NOT NULL"
        + db.no_test_clip("c", include_test) + " ORDER BY c.created_at DESC, c.rowid DESC", (fan_id,))
    seen, out = set(), []
    for r in rows:
        if r["sha256"] in seen or not (config.settings.data_dir / r["file_path"]).is_file():
            continue
        checked = privacy_guard.record(r["id"])
        if checked and checked["problem"]:                   # Privacy Guard could not make it safe
            continue
        if r["sha256"]:
            seen.add(r["sha256"])
        out.append(studio.StudioClip.from_row(r, db.loads(r["scan_json"], {}) or {}))
    return out


def _best_window(clip: studio.StudioClip, length: float) -> tuple[float, float]:
    """(start, score) of the most intense `length` seconds of a clip."""
    steps = int(max(0.0, clip.duration_s - length) / 0.5)
    start = max((i * 0.5 for i in range(steps + 1)), key=lambda a: clip.mean_energy(a, a + length))
    return start, clip.mean_energy(start, start + length) * (0.5 + 0.5 * clip.quality)


def plan(clips: list[studio.StudioClip]) -> list[dict]:
    """The shots, best moments first, as studio segments (each shot with its own sound). [] without enough footage."""
    if sum(c.duration_s for c in clips) < MIN_FOOTAGE_S:
        return []
    best = sorted(clips, key=lambda c: (-_best_window(c, min(SHOT_S, c.duration_s))[1], c.id))[:MAX_SHOTS]
    target = min(TARGET_S, sum(c.duration_s for c in best))
    length = SHOT_S
    while sum(min(length, c.duration_s) for c in best) < target - 0.01:
        length += SHOT_STEP_S
    shots = []
    for c in best:
        seconds = min(length, c.duration_s)
        a, score = _best_window(c, seconds)
        shots.append({"shots": [(c, a, a + seconds)], "audio": (c, a, a + seconds), "score": score})
    return sorted(shots, key=lambda s: -s["score"])


def _captions(shots: list[dict]) -> list[tuple[str, float, float]]:
    """The song of each shot, while the shot is on screen."""
    out, t = [], 0.0
    for s in shots:
        clip, a, b = s["audio"]
        song = config.song_at(clip.start_s + (a + b) / 2)
        if song:
            out.append((f"{config.SHOW['artist']} - {song['title']}", t, t + b - a))
        t += b - a
    return out


# ---------------------------------------------------------------------------
# Making
# ---------------------------------------------------------------------------
def _checked(clips: list[studio.StudioClip]) -> list[studio.StudioClip]:
    """The clips whose crowd faces are blurred, or that have none. One bad clip does not stop the recap."""
    return [c for c in clips if not privacy_guard.check(c.id)["problem"]]


def _make(fan_id: int, highlight_id: str, include_test: bool = False) -> None:
    rel = f"renders/recap-{highlight_id}.mp4"
    try:
        shots = plan(_checked(own_clips(fan_id, include_test)))
        if not shots:
            raise studio.RenderError("None of your clips could be used: their faces could not be checked.")
        used = [s["audio"][0].id for s in shots]
        captions = _captions(shots)
        songs = list(dict.fromkeys(text.split(" - ", 1)[1] for text, _, _ in captions))
        seconds, safety = studio.produce(
            song=", ".join(songs) or "outside the setlist", clip_ids=used, options=studio.Options(), heard=[], track=False,
            out=config.settings.data_dir / rel, refuse=passport.not_for_own_recap, title=TITLE, made_by=MADE_BY,
            draw=lambda path, files, srt: studio.render(shots, path, song="", files=files, srt=srt, captions=captions,
                                                        title=TITLE, made_by=MADE_BY))
        mine = {"status": "ready", "render_path": rel, "duration_s": seconds, "clip_ids": db.dumps(used),
                "safety_json": db.dumps(safety)}
    except (studio.RenderError, privacy_guard.GuardError) as exc:
        log.warning("recap %s failed: %s", highlight_id, exc)
        mine = {"status": "failed", "error": str(exc)[:300]}
    except Exception:                                        # a bug must not leave the page waiting forever
        log.exception("recap %s crashed", highlight_id)
        mine = {"status": "failed", "error": "The recap could not be made."}
    db.update("fan_highlights", "id", highlight_id, {**mine, "updated_at": db.now_iso()})


def _delete_video(row: dict | None) -> None:
    if row and row["render_path"]:
        video = config.settings.data_dir / row["render_path"]
        for path in (video, video.with_suffix(".provenance.json")):
            try:
                path.unlink(missing_ok=True)
            except OSError:                                  # still being watched (Windows): a leftover, never served again
                log.info("could not delete %s yet", path.name)


def start(fan_id: int, include_test: bool = False) -> dict:
    """Queue a new recap for a fan and return its row. While one is being made, that one is returned."""
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = db.get("fan_highlights", "fan_id", fan_id, conn=conn)
        if old and old["status"] == "rendering":
            return old
        highlight_id, now = uuid.uuid4().hex, db.now_iso()
        conn.execute("DELETE FROM fan_highlights WHERE fan_id = ?", (fan_id,))
        db.insert("fan_highlights", {"fan_id": fan_id, "id": highlight_id, "status": "rendering", "created_at": now,
                                     "updated_at": now}, conn=conn)
        row = db.get("fan_highlights", "fan_id", fan_id, conn=conn)
    _delete_video(old)
    _worker.submit(_make, fan_id, highlight_id, include_test)
    return row


def recover() -> int:
    """At server start: recaps that a restart interrupted are failed, so the page offers to make them again."""
    return db.execute("UPDATE fan_highlights SET status = 'failed', error = 'The server restarted. Make it again.', "
                      "updated_at = ? WHERE status = 'rendering'", (db.now_iso(),))


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class RecapOut(BaseModel):
    id: str
    status: str = Field(description="rendering, ready or failed")
    video_url: str | None = Field(description="Signed, works for an hour.")
    duration_s: float | None
    clips: int
    short: bool = Field(description=f"Shorter than {FULL_S:.0f} s because there was not more footage.")
    new_clips: int = Field(description="Clips added since it was made.")
    safety: studio.SafetyOut | None
    ai_label: str = config.AI_LABEL
    error: str | None
    created_at: str


class HighlightOut(BaseModel):
    usable_clips: int = Field(description="The fan's own clips a recap can be made from.")
    footage_s: float
    recap: RecapOut | None


def _video_path(highlight_id: str) -> str:
    return f"/api/highlights/{highlight_id}/video"


def _out(fan_id: int, include_test: bool = False) -> HighlightOut:
    clips = own_clips(fan_id, include_test)
    row = db.get("fan_highlights", "fan_id", fan_id)
    recap = None
    if row:
        ready = row["status"] == "ready"
        safety = db.loads(row["safety_json"], None)
        recap = RecapOut(
            id=row["id"], status=row["status"], duration_s=row["duration_s"], error=row["error"], created_at=row["created_at"],
            video_url=fanlink.signed_path(_video_path(row["id"])) if ready else None,
            clips=len(db.loads(row["clip_ids"], [])), short=ready and row["duration_s"] < FULL_S - 0.05,
            new_clips=len(db.query_all("SELECT id FROM clips WHERE fan_id = ? AND status = 'available' AND file_path != '' "
                                       "AND available_at > ?" + db.no_test_clip("clips", include_test),
                                       (fan_id, row["created_at"]))),
            safety=studio.SafetyOut(**safety) if safety else None)
    return HighlightOut(usable_clips=len(clips), footage_s=round(sum(c.duration_s for c in clips), 1), recap=recap)


router = APIRouter(tags=["fan highlight"])


_INCLUDE_TEST = Query(False, description="Tests and the smoke flow only: synthetic test clips count as the fan's clips.")


@router.get("/api/me/highlight", response_model=HighlightOut)
def get_highlight(fan: dict = Depends(fanlink.current_fan), include_test: bool = _INCLUDE_TEST) -> HighlightOut:
    return _out(fan["id"], include_test)


@router.post("/api/me/highlight", response_model=HighlightOut, status_code=202)
def make_highlight(fan: dict = Depends(fanlink.current_fan), include_test: bool = _INCLUDE_TEST) -> HighlightOut:
    """Start making a recap from the fan's own clips. Ask GET /api/me/highlight until it is ready."""
    if not plan(own_clips(fan["id"], include_test)):
        raise HTTPException(409, f"A recap needs at least {MIN_FOOTAGE_S:.0f} seconds of your own video. Film a clip first.")
    start(fan["id"], include_test)
    return _out(fan["id"], include_test)


@router.get("/api/highlights/{highlight_id}/video", response_class=FileResponse)
def highlight_video(highlight_id: str, exp: int = Query(), sig: str = Query(max_length=100)) -> FileResponse:
    """The recap. The address is signed because a <video> tag cannot log in; without a valid signature there is nothing."""
    row = db.get("fan_highlights", "id", highlight_id) if fanlink.path_is_signed(_video_path(highlight_id), exp, sig) else None
    path = config.settings.data_dir / row["render_path"] if row and row["status"] == "ready" else None
    if path is None or not path.is_file():
        raise HTTPException(404, "Video not found.")
    return FileResponse(Path(path), media_type="video/mp4", filename="afterglow-recap.mp4", content_disposition_type="inline",
                        headers={"Cache-Control": "private, max-age=3600", "Referrer-Policy": "no-referrer"})
