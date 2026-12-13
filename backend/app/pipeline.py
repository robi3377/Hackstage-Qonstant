"""Processing queue: every uploaded clip is analyzed once by Moment Scan, in the background.

    uploaded -> analyzing -> analyzed -> passport_checked -> available     (or failed)

- uploaded: the file is complete, checked with ffprobe, and has its Clip Passport.
- analyzing: Moment Scan runs (frames and signals, then Claude or the mock).
- analyzed: the validated record is stored in clips.scan_json.
- passport_checked: the Clip Passport is evaluated again with what the scan found
  (the song from the filming time; foreground faces get a Privacy Guard note).
- available: points are awarded and the clip counts in the fan's history; then the
  Challenge Matcher completes the fan's accepted challenges and closes covered gaps, the
  Venue Plan adds where it was filmed from and the walls it points at, and Privacy Guard
  looks for crowd faces and makes the blurred copy that edits use.
- failed: the video could not be analyzed; the reason is in clips.scan_error.

Worker threads (config.SCAN_WORKERS) take clip ids from a queue. A clip is
claimed with a conditional UPDATE, so it is never analyzed twice at the same
time. At startup, clips that a restart left unfinished go back to "uploaded"
and into the queue (the scan cache makes a repeat cheap).
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading

from . import challenges, config, db, media, moment_scan, passport, privacy_guard, rewards, venue_plan

log = logging.getLogger("afterglow.pipeline")

STATUSES = db.CLIP_STATUSES
STATUS_LABELS = {
    "uploaded": "Uploaded",
    "analyzing": "Analyzing",
    "analyzed": "Analyzed",
    "passport_checked": "Passport checked",
    "available": "Available",
    "failed": "Analysis failed",
    "rejected": "Rejected",
}
STEPS = ("uploaded", "analyzing", "analyzed", "passport_checked", "available")
UNFINISHED = ("analyzing", "analyzed", "passport_checked")


def _set(clip_id: str, values: dict) -> None:
    db.update("clips", "id", clip_id, {**values, "updated_at": db.now_iso()})


def _fail(clip_id: str, reason: str) -> str:
    _set(clip_id, {"status": "failed", "scan_error": reason[:300]})
    return "failed"


def _sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def process_clip(clip_id: str) -> str:
    """Run one clip through the whole pipeline. Returns its final status."""
    now = db.now_iso()
    claimed = db.execute(
        "UPDATE clips SET status = 'analyzing', scan_started_at = ?, scan_error = NULL, updated_at = ? "
        "WHERE id = ? AND status = 'uploaded'", (now, now, clip_id))
    if not claimed:
        row = db.get("clips", "id", clip_id)
        return row["status"] if row else "missing"
    clip = db.get("clips", "id", clip_id)

    try:
        path = config.settings.data_dir / clip["file_path"]
        sha = clip["sha256"] or _sha256(path)
        record = moment_scan.scan_file(path, sha, moment_scan.context_for_clip(clip),
                                       frames_dir=config.settings.frames_dir / clip_id)
    except (media.MediaError, OSError) as exc:
        log.warning("clip %s: analysis failed: %s", clip_id, exc)
        return _fail(clip_id, f"The video could not be analyzed: {exc}")
    except Exception:                       # a bug must not stop the worker
        log.exception("clip %s: analysis crashed", clip_id)
        return _fail(clip_id, "The analysis failed unexpectedly.")

    _set(clip_id, {"status": "analyzed", "scan_json": record.to_json(), "scan_mode": record.meta.mode,
                   "scan_error": record.meta.fallback_reason, "scanned_at": record.meta.scanned_at,
                   "quality_score": record.quality.overall})
    try:
        passport.recheck_after_scan(clip, song=record.likely_song.title,
                                    foreground_faces=record.faces.foreground_faces)
        _set(clip_id, {"status": "passport_checked"})
        rewards.award_for_clip(clip_id)
        _set(clip_id, {"status": "available", "available_at": db.now_iso()})
    except Exception:
        log.exception("clip %s: passport check or points failed", clip_id)
        return _fail(clip_id, "The analysis finished, but checking the Clip Passport or the points failed.")
    try:
        challenges.on_clip_available(clip_id)    # completes accepted challenges, closes covered gaps
    except Exception:                            # the clip stays available either way
        log.exception("clip %s: updating the challenges failed", clip_id)
    try:
        venue_plan.on_clip_available(clip_id)    # where it was filmed from and which walls it points at
    except Exception:
        log.exception("clip %s: updating the venue plan failed", clip_id)
    try:
        privacy_guard.on_clip_available(clip_id)   # an edit checks again, so a failure here never lets a face through
    except Exception:
        log.exception("clip %s: the face check failed", clip_id)
    log.info("clip %s available (%s, %d ms)", clip_id, record.meta.mode, record.meta.analysis_ms)
    return "available"


# ---------------------------------------------------------------------------
# Background workers
# ---------------------------------------------------------------------------
class _Workers:
    def __init__(self) -> None:
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    @property
    def running(self) -> bool:
        return bool(self._threads)

    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    def enqueue(self, clip_id: str) -> bool:
        with self._lock:
            if clip_id in self._pending:
                return False
            self._pending.add(clip_id)
        self._queue.put(clip_id)
        return True

    def start(self, count: int) -> bool:
        with self._lock:
            if self._threads:
                return False
            self._threads = [threading.Thread(target=self._run, name=f"moment-scan-{i}", daemon=True)
                             for i in range(count)]
            for t in self._threads:
                t.start()
            return True

    def stop(self, timeout: float = 15.0) -> None:
        with self._lock:
            threads, self._threads = self._threads, []
            while True:                     # queued clips stay "uploaded" and are picked up at the next start
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            self._pending.clear()
        for _ in threads:
            self._queue.put(None)
        for t in threads:
            t.join(timeout)

    def _run(self) -> None:
        while True:
            clip_id = self._queue.get()
            if clip_id is None:
                return
            try:
                process_clip(clip_id)
            except Exception:
                log.exception("clip %s: worker error", clip_id)
            finally:
                with self._lock:
                    self._pending.discard(clip_id)


_workers = _Workers()


def enqueue(clip_id: str) -> bool:
    """Queue a clip for analysis (ignored if it is already queued)."""
    return _workers.enqueue(clip_id)


def pending() -> int:
    return _workers.pending()


def recover() -> int:
    """Put clips that a restart left unfinished back in the queue. Returns how many were queued."""
    placeholders = ", ".join("?" for _ in UNFINISHED)
    db.execute(f"UPDATE clips SET status = 'uploaded', updated_at = ? WHERE status IN ({placeholders})",
               (db.now_iso(), *UNFINISHED))
    rows = db.query_all("SELECT id FROM clips WHERE status = 'uploaded' ORDER BY created_at, rowid")
    return sum(enqueue(r["id"]) for r in rows)


def start(workers: int | None = None) -> None:
    """Start the workers and queue every unfinished clip (once: calling it again does nothing)."""
    if not _workers.start(workers or config.SCAN_WORKERS):
        return
    queued = recover()
    if queued:
        log.info("Moment Scan: %d clip(s) queued at startup", queued)


def stop() -> None:
    _workers.stop()
