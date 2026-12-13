"""Resumable upload: 2 MB chunks that resume from the last received byte.

- POST   /api/uploads                 create an upload (file name, size, ...) -> id
- GET    /api/uploads/{id}            how many bytes the server has (the resume point)
- PUT    /api/uploads/{id}?offset=N   raw bytes starting at byte N (at most 2 MB)
- POST   /api/uploads/{id}/complete   check the file with ffprobe, create the clip and queue it
                                      for Moment Scan (pipeline.py)
- DELETE /api/uploads/{id}            cancel
- GET    /api/me/clips                the fan's clips: status, Moment Scan record, Clip Passport, points
- GET    /api/clips/{id}              one of the fan's clips (the fan page polls it while it is processed)

Bytes go straight into data/chunks/<id>.part as they arrive and progress is
saved every 256 KB. If the signal drops in the middle of a chunk, the bytes
that did arrive are kept and counted, so the phone resumes from the last
received byte, not from the start of the chunk.

Only one request writes to an upload at a time. After a signal drop the old
request can hang on a dead connection for minutes; a new PUT for the same
upload takes over and the old one stops writing. The .part file is only open
while bytes are written (never across an await), so a hanging request does not
keep it locked on Windows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field
from starlette.requests import ClientDisconnect

from . import config, db, fanlink, passport, pipeline, rewards
from .schemas import SCAN_LABELS, MomentScanRecord

log = logging.getLogger("afterglow.uploads")

SAVE_EVERY_BYTES = 256 * 1024
FFPROBE_TIMEOUT_S = 60
MIME_EXTENSIONS = {
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/3gpp": ".3gp", "video/x-matroska": ".mkv", "video/x-m4v": ".m4v",
}

_writers: dict[str, object] = {}          # upload id -> the request allowed to write it
_CANCELLED = object()
_complete_locks: dict[str, threading.Lock] = {}
_complete_locks_guard = threading.Lock()


class ProbeError(RuntimeError):
    """ffprobe could not read the file as a video."""


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------
ConsentLevel = Literal["private", "artist_use", "artist_license"]


class UploadCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=255, examples=["concert.mp4"])
    total_bytes: int = Field(gt=0, examples=[5_242_880])
    mime_type: str | None = Field(default=None, max_length=100, examples=["video/mp4"])
    filmed_at: AwareDatetime | None = Field(
        default=None, description="With filmed_at_source=device_clock: the file's last-modified time "
                                  "(end of recording). With simulated: the start time chosen in the demo.")
    filmed_at_source: Literal["device_clock", "simulated"] | None = None
    consent_level: ConsentLevel | None = Field(
        default=None, description="Defaults to the fan's Clip Passport choice.")
    zone: str | None = Field(default=None, description="Defaults to the zone on the fan's ticket.")
    source: Literal["upload", "synthetic", "ai_generated"] = Field(
        default="upload", description="Demo content only: simulated fans upload 'synthetic' (ffmpeg) or "
                                      "'ai_generated' (AI video tool) clips. Real fans always upload 'upload'.")


SOURCE_LABELS = {
    "upload": "Fan upload",
    "simulated": "Simulated clip (no video)",
    "synthetic": "Synthetic demo clip (ffmpeg)",
    "ai_generated": "AI-generated demo content",
    "asset": "Demo asset",
    "synthetic_test": "Synthetic test clip (ffmpeg)",
}


class UploadOut(BaseModel):
    id: str
    filename: str
    total_bytes: int
    received_bytes: int
    chunk_size: int
    status: str
    clip_id: str | None = None
    created_at: str
    updated_at: str


class ChunkOut(BaseModel):
    received_bytes: int
    total_bytes: int
    chunk_bytes: int
    complete: bool


class ClipOut(BaseModel):
    id: str
    upload_id: str | None
    filename: str | None
    status: str = Field(description="uploaded -> analyzing -> analyzed -> passport_checked -> available, or failed")
    status_label: str
    zone: str | None
    filmed_at: str | None
    filmed_at_source: str | None
    filmed_at_simulated: bool
    show_offset_s: float | None
    song: str | None
    duration_s: float | None
    width: int | None
    height: int | None
    sha256: str | None
    source: str = Field(description="upload, simulated, synthetic, ai_generated or synthetic_test (a test clip, "
                                    "kept out of artist- and fan-facing lists)")
    source_label: str = Field(description="e.g. 'AI-generated demo content' for clips made with an AI video tool")
    created_at: str
    passport: passport.PassportDecision | None
    scan_mode: str | None = Field(description="claude, mock or mock_fallback")
    scan_label: str | None = Field(description="'AI analysis' or 'Simulated analysis'")
    scan_error: str | None = Field(description="Why the analysis failed, or why Claude was not used")
    scanned_at: str | None
    available_at: str | None
    quality_score: float | None
    scan: MomentScanRecord | None
    points: rewards.ClipPoints | None
    challenges: list[rewards.ChallengeDone] = Field(description="Challenges this clip completed, with their points.")
    earned: str | None = Field(description='Everything the clip earned and why, in one line: "+40: steady shot during '
                                           'the Glass Tide chorus".')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _part_path(upload_id: str) -> Path:
    return config.settings.chunks_dir / f"{upload_id}.part"


def _owned_upload(upload_id: str, fan: dict) -> dict:
    up = db.get("uploads", "id", upload_id)
    if not up or up["fan_id"] != fan["id"]:
        raise HTTPException(404, "Upload not found.")
    return up


def _received(up: dict) -> int:
    """Bytes the server really has: never more than what is in the .part file."""
    if up["status"] != "receiving":
        return up["received_bytes"]
    path = _part_path(up["id"])
    on_disk = path.stat().st_size if path.exists() else 0
    return min(up["received_bytes"], on_disk)


def _upload_out(up: dict) -> UploadOut:
    clip = db.query_one("SELECT id FROM clips WHERE upload_id = ?", (up["id"],))
    return UploadOut(
        id=up["id"], filename=up["filename"], total_bytes=up["total_bytes"], received_bytes=_received(up),
        chunk_size=up["chunk_size"], status=up["status"], clip_id=clip["id"] if clip else None,
        created_at=up["created_at"], updated_at=up["updated_at"],
    )


def _resync(message: str, up: dict, status_code: int = 409) -> JSONResponse:
    """An error that tells the client where to resume."""
    return JSONResponse(status_code=status_code, content={
        "detail": message, "received_bytes": _received(up), "total_bytes": up["total_bytes"]})


def _write_at(path: Path, position: int, data: bytes) -> None:
    with open(path, "r+b") as f:
        f.seek(position)
        f.write(data)


def _save_progress(upload_id: str, chunk_offset: int, chunk_size: int, chunk_sha256: str) -> None:
    now = db.now_iso()
    with db.transaction() as conn:
        conn.execute("UPDATE uploads SET received_bytes = ?, updated_at = ? WHERE id = ?",
                     (chunk_offset + chunk_size, now, upload_id))
        conn.execute(
            "INSERT INTO upload_chunks(upload_id, byte_offset, size, sha256, received_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(upload_id, byte_offset) DO UPDATE SET size = excluded.size, "
            "sha256 = excluded.sha256, received_at = excluded.received_at",
            (upload_id, chunk_offset, chunk_size, chunk_sha256, now))


def _replace(src: Path, dest: Path) -> None:
    """os.replace with a few retries: on Windows, antivirus or sync tools can hold a file briefly."""
    for attempt in range(5):
        try:
            os.replace(src, dest)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2 * (attempt + 1))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _extension(up: dict) -> str:
    suffix = Path(up["filename"]).suffix.lower()
    if suffix in config.VIDEO_EXTENSIONS:
        return suffix
    return MIME_EXTENSIONS.get((up["mime_type"] or "").lower(), ".mp4")


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def probe_video(path: Path) -> dict:
    """Check with ffprobe that `path` is a playable video; return its basic facts."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration,format_name:format_tags=creation_time,title"
           ":stream=codec_type,codec_name,width,height:stream_tags=rotate:stream_side_data=rotation",
           "-of", "json", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("ffprobe timed out") from exc
    if proc.returncode != 0:
        raise ProbeError((proc.stderr or "ffprobe failed").strip().splitlines()[-1][:200])
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise ProbeError("no video stream")
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except ValueError:
        duration = 0.0
    if duration <= 0:
        raise ProbeError("no duration")
    width, height = video.get("width"), video.get("height")
    rotation = (video.get("tags") or {}).get("rotate")
    for side in video.get("side_data_list") or []:
        rotation = side.get("rotation", rotation)
    try:
        if width and height and abs(int(float(rotation or 0))) % 180 == 90:
            width, height = height, width   # portrait phone video stored as landscape + rotation
    except ValueError:
        pass
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    return {
        "duration_s": round(duration, 3),
        "width": width,
        "height": height,
        "video_codec": video.get("codec_name"),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "format": fmt.get("format_name"),
        "creation_time": tags.get("creation_time"),
        "title": tags.get("title"),
    }


def _filmed_at(up: dict, facts: dict) -> tuple[datetime, str]:
    """When filming started, and where that time came from.

    simulated (chosen in the demo) > the file's own creation_time > the phone's
    file time minus the duration > the upload time minus the duration.
    """
    duration = timedelta(seconds=facts["duration_s"])
    client = _parse_dt(up["filmed_at"])
    if up["filmed_at_source"] == "simulated" and client:
        moment, source = client, "simulated"
    elif (meta := _parse_dt(facts.get("creation_time"))) and meta.year >= 2000:
        moment, source = meta, "file_metadata"      # cameras write 1970/1904 when the clock is unset
    elif up["filmed_at_source"] == "device_clock" and client:
        moment, source = client - duration, "device_clock"
    else:
        moment, source = _parse_dt(up["created_at"]) - duration, "upload_time"
    return moment.astimezone(config.show_start().tzinfo), source


_CLIP_SELECT = (
    "SELECT c.*, u.filename AS filename, p.uses_json AS uses_json, "
    "pt.amount AS pt_amount, pt.reason AS pt_reason, pt.detail AS pt_detail, "
    "pt.created_at AS pt_created_at, pt.expires_at AS pt_expires_at, "
    "(SELECT json_group_array(json_object('title', ch.title, 'points', COALESCE(cp.amount, 0))) "
    " FROM challenge_events e JOIN challenges ch ON ch.id = e.challenge_id LEFT JOIN points cp "
    f" ON cp.challenge_id = e.challenge_id AND cp.fan_id = e.fan_id AND cp.reason = '{rewards.REASON_CHALLENGE}' "
    " WHERE e.clip_id = c.id AND e.event = 'completed') AS done_json FROM clips c "
    "LEFT JOIN uploads u ON u.id = c.upload_id LEFT JOIN passports p ON p.clip_id = c.id "
    f"LEFT JOIN points pt ON pt.clip_id = c.id AND pt.reason = '{rewards.REASON_CLIP}' ")


def _clip_out(row: dict) -> ClipOut:
    scan = MomentScanRecord.model_validate_json(row["scan_json"]) if row["scan_json"] else None
    points = rewards.clip_points_from(row["pt_amount"], row["pt_reason"], row["pt_detail"], row["pt_created_at"],
                                      row["pt_expires_at"])
    done = [rewards.ChallengeDone(**c) for c in db.loads(row["done_json"], [])]
    return ClipOut(
        id=row["id"], upload_id=row["upload_id"], filename=row["filename"], status=row["status"],
        status_label=pipeline.STATUS_LABELS.get(row["status"], row["status"]),
        zone=row["zone"], filmed_at=row["filmed_at"], filmed_at_source=row["filmed_at_source"],
        filmed_at_simulated=row["filmed_at_source"] == "simulated", show_offset_s=row["show_offset_s"],
        song=row["song"], duration_s=row["duration_s"], width=row["width"], height=row["height"],
        sha256=row["sha256"], source=row["source"], source_label=SOURCE_LABELS.get(row["source"], row["source"]),
        created_at=row["created_at"],
        passport=passport.decision_from_json(row["uses_json"]),
        scan_mode=row["scan_mode"], scan_label=SCAN_LABELS.get(row["scan_mode"]) if row["scan_mode"] else None,
        scan_error=row["scan_error"], scanned_at=row["scanned_at"], available_at=row["available_at"],
        quality_score=row["quality_score"], scan=scan,
        points=points, challenges=done, earned=rewards.clip_line(points, done),
    )


def get_clip(clip_id: str) -> ClipOut | None:
    row = db.query_one(_CLIP_SELECT + "WHERE c.id = ?", (clip_id,))
    return _clip_out(row) if row else None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
router = APIRouter(tags=["uploads"])
_RESYNC = {"description": "Body has `detail`, `received_bytes` and `total_bytes`: resume from received_bytes."}


@router.post("/api/uploads", response_model=UploadOut, status_code=201)
def create_upload(body: UploadCreate, fan: dict = Depends(fanlink.current_fan)) -> UploadOut:
    if body.total_bytes > config.UPLOAD_MAX_BYTES:
        raise HTTPException(413, f"Clips can be at most {config.UPLOAD_MAX_BYTES // (1024 * 1024)} MB.")
    name = Path(body.filename.replace("\\", "/")).name.strip() or "clip"
    mime = (body.mime_type or "").lower()
    if Path(name).suffix.lower() not in config.VIDEO_EXTENSIONS and not mime.startswith("video/"):
        raise HTTPException(415, "Only video files can be uploaded.")
    chosen = fanlink.passport_settings(fan).get("consent_level")
    if not chosen:
        raise HTTPException(409, "Accept your Clip Passport before uploading.")
    level = body.consent_level or chosen
    error = passport.consent_level_error(level, fan["age_group"])
    if error:
        raise HTTPException(422, error)
    zone = body.zone or fan["zone"]
    if zone is not None and zone not in config.ZONES:
        raise HTTPException(422, f"zone must be one of: {', '.join(config.ZONES)}")
    source = body.filmed_at_source or ("device_clock" if body.filmed_at else None)
    if source and not body.filmed_at:
        raise HTTPException(422, "filmed_at is required when filmed_at_source is set.")
    if body.source != "upload" and not fan["is_simulated"]:
        raise HTTPException(403, "Only simulated demo fans upload synthetic or AI-generated demo clips.")

    upload_id = uuid.uuid4().hex
    part = _part_path(upload_id)
    part.parent.mkdir(parents=True, exist_ok=True)
    part.touch()
    now = db.now_iso()
    db.insert("uploads", {
        "id": upload_id, "fan_id": fan["id"], "filename": name, "mime_type": body.mime_type,
        "total_bytes": body.total_bytes, "chunk_size": config.UPLOAD_CHUNK_BYTES, "received_bytes": 0,
        "zone": zone, "filmed_at": body.filmed_at.isoformat() if body.filmed_at else None,
        "filmed_at_source": source, "consent_level": level, "status": "receiving", "source": body.source,
        "created_at": now, "updated_at": now,
    })
    return _upload_out(db.get("uploads", "id", upload_id))


@router.get("/api/uploads/{upload_id}", response_model=UploadOut)
def get_upload(upload_id: str, fan: dict = Depends(fanlink.current_fan)) -> UploadOut:
    return _upload_out(_owned_upload(upload_id, fan))


@router.put("/api/uploads/{upload_id}", response_model=ChunkOut, responses={409: _RESYNC, 413: _RESYNC})
async def put_chunk(
    upload_id: str,
    request: Request,
    offset: int = Query(ge=0, description="Position of the body's first byte: the received_bytes from GET."),
    fan: dict = Depends(fanlink.current_fan),
):
    """Send raw bytes (`application/octet-stream`) starting at `offset`, at most `chunk_size` of them."""
    up = _owned_upload(upload_id, fan)
    if up["status"] != "receiving":
        return _resync(f"This upload is {up['status']}.", up)
    token = object()
    _writers[upload_id] = token   # takes over from an older request hanging on a dead connection
    total = up["total_bytes"]
    saved = 0
    too_large = superseded = False
    try:
        received = _received(up)
        if offset != received:
            return _resync(f"Resume from byte {received}.", up)
        limit = min(up["chunk_size"], total - offset)
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            return _resync(f"A chunk here can be at most {limit} bytes.", up, 413)

        path = _part_path(upload_id)
        path.touch(exist_ok=True)
        digest = hashlib.sha256()
        buffer = bytearray()

        def flush() -> None:
            nonlocal saved
            if buffer:
                _write_at(path, offset + saved, bytes(buffer))
                digest.update(buffer)
                saved += len(buffer)
                buffer.clear()
                _save_progress(upload_id, offset, saved, digest.hexdigest())

        try:
            async for piece in request.stream():
                if _writers.get(upload_id) is not token:
                    superseded = True
                    break
                room = limit - saved - len(buffer)
                if len(piece) > room:
                    buffer += piece[:room]
                    too_large = True
                    break
                buffer += piece
                if len(buffer) >= SAVE_EVERY_BYTES:
                    flush()
        except ClientDisconnect:
            pass  # the signal dropped: keep what arrived
        if _writers.get(upload_id) is token:
            flush()
        else:
            superseded = True
    finally:
        if _writers.get(upload_id) is token:
            del _writers[upload_id]

    if superseded:
        return _resync("Another request took over this upload.", db.get("uploads", "id", upload_id))
    if too_large:
        return _resync(f"A chunk here can be at most {limit} bytes; the extra bytes were ignored.",
                       db.get("uploads", "id", upload_id), 413)
    return ChunkOut(received_bytes=offset + saved, total_bytes=total, chunk_bytes=saved,
                    complete=offset + saved == total)


def _complete_lock(upload_id: str) -> threading.Lock:
    with _complete_locks_guard:
        return _complete_locks.setdefault(upload_id, threading.Lock())


@router.post("/api/uploads/{upload_id}/complete", response_model=ClipOut, responses={409: _RESYNC})
def complete_upload(upload_id: str, fan: dict = Depends(fanlink.current_fan)):
    """Check the file with ffprobe and turn it into a clip (status "uploaded") with its Clip Passport.
    Calling it again after success returns the same clip."""
    with _complete_lock(upload_id):
        up = _owned_upload(upload_id, fan)
        if up["status"] == "complete":
            row = db.query_one(_CLIP_SELECT + "WHERE c.upload_id = ?", (upload_id,))
            if row:
                return _clip_out(row)
        if up["status"] != "receiving":
            raise HTTPException(409, f"This upload is {up['status']}.")
        if _received(up) < up["total_bytes"]:
            return _resync(f"Upload incomplete: {_received(up)} of {up['total_bytes']} bytes received.", up)
        if shutil.which("ffprobe") is None:
            raise HTTPException(503, "ffprobe is not installed on the server, so the video cannot be "
                                     "checked yet. Try again later.")
        part = _part_path(upload_id)
        try:
            facts = probe_video(part)
        except ProbeError as exc:
            db.update("uploads", "id", upload_id, {"status": "failed", "updated_at": db.now_iso()})
            part.unlink(missing_ok=True)
            log.warning("upload %s is not a playable video: %s", upload_id, exc)
            raise HTTPException(422, "This file is not a playable video. Pick another file, or film the clip again.")

        clip_id = uuid.uuid4().hex
        ext = _extension(up)
        dest = config.settings.uploads_dir / f"{clip_id}{ext}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        _replace(part, dest)
        sha256 = _sha256_file(dest)
        filmed_at, source = _filmed_at(up, facts)
        clip_source = up["source"] or "upload"
        if clip_source == "synthetic" or (clip_source == "upload" and facts.get("title") == db.SYNTHETIC_TEST_TITLE):
            clip_source = db.TEST_SOURCE        # a test clip from scripts/make_synthetic_clip.py: kept out of lists
        offset_s = round(config.show_offset_s(filmed_at), 3)
        song_entry = config.song_at(offset_s + facts["duration_s"] / 2)   # the song at the clip's midpoint
        song = song_entry["title"] if song_entry else None
        decision = passport.evaluate(consent_level=up["consent_level"] or "private", age_group=fan["age_group"],
                                     parent_consent=bool(fan["parent_consent"]), song=song)
        now = db.now_iso()
        with db.transaction() as conn:
            db.insert("clips", {
                "id": clip_id, "fan_id": fan["id"], "upload_id": upload_id, "source": clip_source,
                "status": "uploaded", "zone": up["zone"], "filmed_at": filmed_at.isoformat(),
                "filmed_at_source": source, "show_offset_s": offset_s, "duration_s": facts["duration_s"],
                "width": facts["width"], "height": facts["height"], "file_path": f"uploads/{clip_id}{ext}",
                "song": song, "sha256": sha256, "created_at": now, "updated_at": now,
            }, conn=conn)
            passport.save_for_clip(conn, clip_id=clip_id, fan_id=fan["id"], decision=decision)
            db.update("uploads", "id", upload_id, {
                "status": "complete", "received_bytes": up["total_bytes"], "sha256": sha256, "updated_at": now,
            }, conn=conn)
        result = get_clip(clip_id)
    pipeline.enqueue(clip_id)          # Moment Scan runs in the background; the fan polls GET /api/clips/{id}
    return result


@router.delete("/api/uploads/{upload_id}", response_model=UploadOut)
def cancel_upload(upload_id: str, fan: dict = Depends(fanlink.current_fan)) -> UploadOut:
    up = _owned_upload(upload_id, fan)
    if up["status"] == "complete":
        raise HTTPException(409, "This upload is already a clip.")
    if up["status"] == "receiving":
        _writers[upload_id] = _CANCELLED   # a request still writing stops at its next piece
        db.update("uploads", "id", upload_id, {"status": "cancelled", "updated_at": db.now_iso()})
        try:
            _part_path(upload_id).unlink(missing_ok=True)
        except OSError:
            pass  # still open elsewhere (Windows); harmless leftover in data/chunks
    return _upload_out(db.get("uploads", "id", upload_id))


@router.get("/api/me/clips", response_model=list[ClipOut], tags=["uploads"])
def my_clips(fan: dict = Depends(fanlink.current_fan)) -> list[ClipOut]:
    rows = db.query_all(_CLIP_SELECT + "WHERE c.fan_id = ? ORDER BY c.created_at DESC, c.rowid DESC",
                        (fan["id"],))
    return [_clip_out(r) for r in rows]


@router.get("/api/clips/{clip_id}", response_model=ClipOut, tags=["clips"])
def clip_status(clip_id: str, fan: dict = Depends(fanlink.current_fan)) -> ClipOut:
    """Status and Moment Scan record of one of the fan's own clips. `scan` is null until the clip is analyzed;
    `scan._meta.mode` says whether Claude ("claude") or the simulated heuristic ("mock", "mock_fallback") made it."""
    row = db.query_one(_CLIP_SELECT + "WHERE c.id = ?", (clip_id,))
    if not row or row["fan_id"] != fan["id"]:
        raise HTTPException(404, "Clip not found.")
    return _clip_out(row)
