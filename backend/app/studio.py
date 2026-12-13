"""Artist Studio (first version): one simple edit for a song, rendered with ffmpeg.

- GET  /api/studio/songs                  per song: usable clips, moments, angles, clips left out, edits
- GET  /api/studio/clips?song=...         the clips the artist may use for that song
- POST /api/studio/edits                  {"song", "clip_ids"?, "max_seconds"?, "blur_crowd"?, "subtitles"?}: render now
- GET  /api/studio/edits                  every edit, newest first
- GET  /api/studio/edits/{id}             one edit with its cuts and its safety checks
- GET  /api/studio/edits/{id}/video       the MP4
- GET  /api/studio/edits/{id}/provenance  the manifest read back from the file (C2PA, or the sidecar)

A clip is usable when it is available, has a video file (virtual clips have none), its
Clip Passport allows artist edits, and Privacy Guard has no reason to keep it out.

Every edit, also the Style DNA variants, goes through produce(): the Clip Passport is checked
again, the crowd's faces are blurred, the AI label is burned in, subtitles if asked, the file is
signed, and the finished file is read back. If one of these fails there is no edit.

The plan: clips that overlap in show time are angles of one moment. A moment with several
angles becomes a multi-angle segment: the video cuts between the angles every SHOT_S
seconds while the audio runs on from one angle without a break (ingested angles carry the
same music at the same offset, so it stays in sync). A single clip gives its best part
(Moment Scan's cut suggestion, at most SINGLE_MAX_S). The strongest segments are kept up
to max_seconds and put in show order.

Output: 720x1280, 30 fps, H.264 + AAC, "AI-generated - Afterglow" on screen for the
whole edit and in the file's metadata. No fan names, tickets or credits anywhere (a fixed
decision): fans get points and a personal highlight instead. The provenance (clip ids, the
cuts) is kept in the database only. Style DNA (3 variants, pairwise choices) is in style_dna.py.
"""

from __future__ import annotations

import json
import logging
import math
import subprocess
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db, media, passport, privacy_guard, provenance, subtitles

log = logging.getLogger("afterglow.studio")

EDIT_LABEL = config.AI_LABEL
WIDTH, HEIGHT, FPS = 720, 1280, 30
SHOT_S = 1.25                 # a cut between angles every this many seconds
SINGLE_MAX_S = 6.0            # the most of one single-angle clip in an edit
MULTI_MAX_S = 10.0            # the most of one multi-angle moment
MIN_OVERLAP_S = 1.0           # clips overlapping at least this long are angles of one moment
DEFAULT_MAX_SECONDS = 20.0
RENDER_TIMEOUT_S = 300
STYLE_VERSION = "studio-1"
# Demo clips carry their own "AI-generated - Afterglow" in this strip at the top, and in their metadata. An edit zooms
# and crops, which would cut that text in half, so the strip is left out: the edit has the same label for its whole length.
LABEL_STRIP = 0.066

_render_lock = threading.Lock()


@dataclass(frozen=True)
class Options:
    """What the artist can switch per edit. Blurring the crowd is on unless it is switched off."""
    blur_crowd: bool = True
    subtitles: bool = False


@dataclass
class StudioClip:
    id: str
    path: str
    start_s: float               # show time where the clip starts
    duration_s: float
    zone: str | None
    source: str
    quality: float
    energy: list[float]
    cut: tuple[float, float]
    has_audio: bool

    @classmethod
    def from_row(cls, r: dict, scan: dict) -> "StudioClip":
        """From a clips row and its Moment Scan record."""
        cut = scan.get("cut_suggestion") or {}
        signals = scan.get("signals") or {}
        return cls(
            id=r["id"], path=str(config.settings.data_dir / r["file_path"]), start_s=float(r["show_offset_s"]),
            duration_s=float(r["duration_s"]), zone=r["zone"], source=r["source"], quality=float(r["quality_score"] or 0.5),
            energy=[float(e) for e in signals.get("energy") or []],
            cut=(float(cut.get("start_s", 0.0)), float(cut.get("end_s", r["duration_s"]))),
            has_audio=bool(signals.get("has_audio", True)))

    @property
    def end_s(self) -> float:
        return self.start_s + self.duration_s

    def mean_energy(self, a: float, b: float) -> float:
        """Mean energy between clip seconds a and b."""
        lo, hi = max(0, int(a)), max(int(a) + 1, math.ceil(b))
        seg = self.energy[lo:hi] or self.energy or [0.0]
        return sum(seg) / len(seg)


# ---------------------------------------------------------------------------
# Clips the artist may use
# ---------------------------------------------------------------------------
def usable_clips(song: str, blur_crowd: bool = True, include_test: bool = False) -> tuple[list[StudioClip], list[dict]]:
    """(usable clips, clips left out with the reason) for one song. Clips without consent are in neither list,
    and neither are the synthetic test clips unless include_test (tests and the smoke flow only)."""
    rows = db.query_all(
        "SELECT c.id, c.file_path, c.show_offset_s, c.duration_s, c.zone, c.source, c.quality_score, c.scan_json "
        "FROM clips c JOIN passports p ON p.clip_id = c.id WHERE c.status = 'available' AND c.song = ? "
        "AND p.consent_artist_use = 1 AND c.source != 'simulated' AND c.file_path != '' "
        "AND c.show_offset_s IS NOT NULL" + db.no_test_clip("c", include_test) + " ORDER BY c.show_offset_s, c.id",
        (song,))
    usable, skipped = [], []
    for r in rows:
        scan = json.loads(r["scan_json"] or "{}")
        path = config.settings.data_dir / r["file_path"]
        if not path.is_file():
            skipped.append({"clip_id": r["id"], "reason": "The video file is missing."})
            continue
        unsafe = privacy_guard.why_not(r["id"], scan, blur_crowd)
        if unsafe:
            skipped.append({"clip_id": r["id"], "reason": unsafe})
            continue
        usable.append(StudioClip.from_row(r, scan))
    return usable, skipped


def group_moments(clips: list[StudioClip]) -> list[list[StudioClip]]:
    """Clips that overlap in show time by at least MIN_OVERLAP_S are angles of one moment."""
    groups: list[list[StudioClip]] = []
    for c in sorted(clips, key=lambda x: (x.start_s, x.id)):
        if groups and c.start_s <= max(o.end_s for o in groups[-1]) - MIN_OVERLAP_S:
            groups[-1].append(c)
        else:
            groups.append([c])
    return groups


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------
def _segment(group: list[StudioClip]) -> dict:
    if len(group) == 1:
        c = group[0]
        a, b = c.cut
        if b - a > SINGLE_MAX_S:                      # keep the most energetic SINGLE_MAX_S of the cut
            starts = [a + i * 0.5 for i in range(int((b - a - SINGLE_MAX_S) / 0.5) + 1)]
            a = max(starts, key=lambda s: c.mean_energy(s, s + SINGLE_MAX_S))
            b = a + SINGLE_MAX_S
        return {"kind": "single", "show_start_s": c.start_s + a, "show_end_s": c.start_s + b,
                "audio": (c, a, b), "shots": [(c, a, b)], "angles": 1,
                "score": c.mean_energy(a, b) * (0.5 + 0.5 * c.quality)}
    base = max(group, key=lambda c: (c.duration_s, c.quality, c.id))
    others = [c for c in group if c is not base]
    t0 = max(base.start_s, min(o.start_s for o in others))
    t1 = min(base.end_s, max(o.end_s for o in others))
    if t1 - t0 > MULTI_MAX_S:
        mid = (t0 + t1) / 2
        t0, t1 = mid - MULTI_MAX_S / 2, mid + MULTI_MAX_S / 2
    angles = sorted(group, key=lambda c: (c is not base, -c.quality, c.id))
    shots, i = [], 0
    n = max(1, round((t1 - t0) / SHOT_S))
    step = (t1 - t0) / n
    for k in range(n):
        a, b = t0 + k * step, t0 + (k + 1) * step
        covering = [c for c in angles if c.start_s <= a + 0.05 and c.end_s >= b - 0.05] or [base]
        c = covering[i % len(covering)]
        i += 1
        shots.append((c, a - c.start_s, b - c.start_s))
    return {"kind": "multi_angle", "show_start_s": t0, "show_end_s": t1,
            "audio": (base, t0 - base.start_s, t1 - base.start_s), "shots": shots,
            "angles": len({s[0].id for s in shots}),
            "score": base.mean_energy(t0 - base.start_s, t1 - base.start_s) * (1 + 0.15 * (len(group) - 1))
            * (0.5 + 0.5 * base.quality)}


def plan_edit(clips: list[StudioClip], max_seconds: float = DEFAULT_MAX_SECONDS) -> list[dict]:
    """Segments to render, in show order, at most max_seconds in total (at least one segment)."""
    segments = [_segment(g) for g in group_moments(clips)]
    chosen, total = [], 0.0
    for seg in sorted(segments, key=lambda s: -s["score"]):
        length = seg["show_end_s"] - seg["show_start_s"]
        if chosen and total + length > max_seconds + 0.01:
            continue
        chosen.append(seg)
        total += length
    return sorted(chosen, key=lambda s: s["show_start_s"])


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
class RenderError(RuntimeError):
    pass


@lru_cache(maxsize=512)
def _has_own_label(path: str) -> bool:
    return config.AI_LABEL in media.comment(Path(path))


def picture(clip: StudioClip) -> str:
    """The start of a shot's filter chain: the demo clip's own label strip is cut off (see LABEL_STRIP)."""
    return f"crop=iw:ih*{1 - LABEL_STRIP:.3f}:0:ih*{LABEL_STRIP:.3f}," if _has_own_label(clip.path) else ""


def overlays(song: str, srt: Path | None, captions: list[tuple[str, float, float]] | None = None) -> str:
    """The text on every edit: the AI label, the title and, if asked, the subtitles.
    `captions`: (text, from, to) in seconds, instead of one title for the whole edit."""
    font = media.find_font()
    title = {"size": 34, "x": "(w-text_w)/2", "y": "h-120", "font": font, "box": False}
    parts = [media.drawtext(EDIT_LABEL, size=30, x="36", y="104", font=font)]
    if captions is None:
        parts.append(media.drawtext(f"{config.SHOW['artist']} - {song}", **title))
    else:
        parts += [media.drawtext(text, **title) + f":enable='gte(t,{a:.3f})*lt(t,{b:.3f})'" for text, a, b in captions]
    if srt is not None:
        parts.append(subtitles.burn_filter(srt))
    return ",".join(parts)


def encode(inputs: list[str], filters: list[str], seconds: float, song: str, out_path, *, title: str | None = None,
           made_by: str = provenance.GENERATOR) -> None:
    """Run ffmpeg on a filter graph that ends in [vout] and [aout], with the label in the file's metadata."""
    default_title = f"{config.SHOW['artist']} - {song} (Afterglow edit)"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *inputs, "-filter_complex", ";".join(filters),
           "-map", "[vout]", "-map", "[aout]", "-t", f"{seconds:.3f}", *media.video_encoder(), "-pix_fmt", "yuv420p",
           "-r", str(FPS), "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", "-map_metadata", "-1",
           "-metadata", f"title={title or default_title}",
           "-metadata", f"comment={EDIT_LABEL}. Made by {made_by} from clips of a fictional show.",
           "-movflags", "+faststart", str(out_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=RENDER_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RenderError("Rendering took too long.") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip()[-300:]
        if "drawtext" in detail:
            raise RenderError("The on-screen AI label could not be drawn (no font found; set AFTERGLOW_FONT). "
                              "An edit is never published without it.")
        log.warning("ffmpeg failed: %s", detail)
        raise RenderError("The video tool could not cut this edit. Try again, or pick another song.")


def render(segments: list[dict], out_path, *, song: str, files: dict[str, str] | None = None,
           srt: Path | None = None, captions: list[tuple[str, float, float]] | None = None, title: str | None = None,
           made_by: str = provenance.GENERATOR) -> float:
    """Render the planned segments to out_path. `files`: the video to show per clip id (Privacy Guard's copies);
    the sound always comes from the clip itself. Returns the edit's duration in seconds."""
    if not media.ffmpeg_available():
        raise RenderError("ffmpeg is not installed on the server.")
    files = files or {}
    inputs: list[str] = []          # ffmpeg arguments; each shot and each audio piece is its own input
    count = 0                       # inputs so far (the next input's index)
    video_parts, audio_parts, filters = [], [], []
    total = 0.0
    for seg in segments:
        for clip, a, b in seg["shots"]:
            inputs += ["-ss", f"{max(0.0, a):.3f}", "-t", f"{b - a:.3f}", "-i", files.get(clip.id, clip.path)]
            label = f"v{len(video_parts)}"
            filters.append(f"[{count}:v]{picture(clip)}scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
                           f"crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS},format=yuv420p,"
                           f"trim=duration={b - a:.3f},setpts=PTS-STARTPTS[{label}]")
            video_parts.append(label)
            count += 1
        clip, a, b = seg["audio"]
        length = b - a
        total += length
        if clip.has_audio:
            inputs += ["-ss", f"{max(0.0, a):.3f}", "-t", f"{length:.3f}", "-i", clip.path]
        else:
            inputs += ["-f", "lavfi", "-t", f"{length:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
        label = f"a{len(audio_parts)}"
        filters.append(f"[{count}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,"
                       f"atrim=duration={length:.3f},asetpts=PTS-STARTPTS[{label}]")
        audio_parts.append(label)
        count += 1
    filters.append("".join(f"[{p}]" for p in video_parts) + f"concat=n={len(video_parts)}:v=1:a=0[vc]")
    filters.append(f"[vc]{overlays(song, srt, captions)}[vout]")
    filters.append("".join(f"[{p}]" for p in audio_parts) + f"concat=n={len(audio_parts)}:v=0:a=1[aout]")
    encode(inputs, filters, total, song, out_path, title=title, made_by=made_by)
    return round(total, 3)


def song_start(song: str) -> float:
    return float(next(s["start_s"] for s in config.SETLIST if s["title"] == song))


def stretches(segments: list[dict], song: str) -> list[subtitles.Stretch]:
    """Which part of the song is heard when, from the clips' place in the show."""
    out, t = [], 0.0
    for seg in segments:
        clip, a, b = seg["audio"]
        out.append(subtitles.Stretch(t, clip.start_s + a - song_start(song), b - a))
        t += b - a
    return out


def produce(*, song: str, clip_ids: list[str], options: Options, heard: list[subtitles.Stretch], track: bool, out: Path,
            draw: Callable[[Path, dict[str, str], Path | None], float],
            refuse: Callable[[list[str]], list[str]] = passport.without_consent, title: str | None = None,
            made_by: str = provenance.GENERATOR) -> tuple[float, dict]:
    """Make one edit that is safe to publish: draw(path, files, srt) renders it, the rest is the same for every edit.
    `refuse` says which clips the Clip Passport keeps out: for the artist, every clip without consent.
    Returns (seconds, what was done). Raises RenderError, and leaves no file, if any step fails."""
    raw = out.with_name(f"{out.stem}.raw.mp4")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        refused = refuse(clip_ids)
        if refused:
            raise RenderError(f"{len(refused)} of the clips may not be used in edits: their Clip Passport does not allow it.")
        files, faces = privacy_guard.safe_files(clip_ids) if options.blur_crowd else ({}, 0)
        lines = subtitles.for_edit(song, heard) if options.subtitles else []
        with tempfile.TemporaryDirectory(prefix="afterglow-") as tmp:
            srt = subtitles.write(lines, Path(tmp) / "edit.srt") if lines else None
            seconds = draw(raw, files, srt)
        facts = provenance.describe(song=song, clip_ids=clip_ids, track=track, blurred=options.blur_crowd,
                                    crowd_faces=faces, subtitle_lines=len(lines), title=title, made_by=made_by)
        kind, problem = provenance.attach(raw, out, facts)
        if EDIT_LABEL not in media.comment(out):
            raise RenderError("The finished file lost its AI label.")
    except privacy_guard.GuardError as exc:              # its messages are written for people
        out.unlink(missing_ok=True)
        raise RenderError(str(exc)) from exc
    except (media.MediaError, OSError) as exc:
        out.unlink(missing_ok=True)
        log.warning("an edit's files could not be read or written: %s", exc)
        raise RenderError("A video file for this edit could not be read on the server. Try again.") from exc
    except RenderError:
        out.unlink(missing_ok=True)
        raise
    finally:
        raw.unlink(missing_ok=True)
    return seconds, {
        "faces_blurred": options.blur_crowd, "crowd_faces": faces if options.blur_crowd else None, "ai_label": True,
        "provenance": kind, "provenance_note": problem, "subtitles": options.subtitles, "subtitle_lines": len(lines),
        "not_licensable_clips": len(passport.not_licensable(clip_ids))}


def _provenance(edit_id: str, song: str, segments: list[dict], clips: dict[str, StudioClip]) -> dict:
    used = sorted({c.id for seg in segments for c, _, _ in seg["shots"]} | {seg["audio"][0].id for seg in segments})
    return {
        "label": EDIT_LABEL, "ai_generated": True, "generator": "Afterglow Artist Studio v1 (ffmpeg)",
        "edit_id": edit_id, "artist": config.SHOW["artist"], "song": song, "created_at": db.now_iso(),
        "segments": [{
            "kind": s["kind"], "show_start_s": round(s["show_start_s"], 2), "show_end_s": round(s["show_end_s"], 2),
            "angles": s["angles"], "audio_from": s["audio"][0].id,
            "shots": [{"clip_id": c.id, "in_s": round(a, 3), "out_s": round(b, 3)} for c, a, b in s["shots"]],
        } for s in segments],
        "clips": [{"clip_id": cid, "source": clips[cid].source, "zone": clips[cid].zone} for cid in used],
        "fan_credits": "None, by design: fans get points and a personal highlight, not their name on posts.",
    }


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class StudioClipOut(BaseModel):
    id: str
    show_start_s: float
    duration_s: float
    zone: str | None
    source: str
    quality: float
    mean_energy: float
    moment: int = Field(description="Clips with the same number overlap in show time: angles of one moment.")
    angles: int


class StudioClipsOut(BaseModel):
    song: str
    clips: list[StudioClipOut]
    skipped: list[dict]
    moments: int
    multi_angle_moments: int


class StudioSong(BaseModel):
    song: str
    usable_clips: int
    moments: int
    multi_angle_moments: int
    skipped: int = Field(description="Clips with consent that cannot be used now (missing file, faces).")
    no_consent: int = Field(description="Clips the Clip Passport keeps out of edits and out of Clip Review.")
    no_consent_simulated: int
    edits: int


class EditIn(BaseModel):
    song: str
    clip_ids: list[str] | None = Field(default=None, description="Only these clips (default: every usable clip).")
    max_seconds: float = Field(default=DEFAULT_MAX_SECONDS, ge=3, le=60)
    blur_crowd: bool = Field(default=True, description="Blur the crowd's faces (Privacy Guard).")
    subtitles: bool = Field(default=False, description="Burn in the song's lyrics.")
    include_test: bool = Field(default=False, description="Tests and the smoke flow only: synthetic test clips may be used.")


class SafetyOut(BaseModel):
    """What was done to make the edit safe to publish."""
    faces_blurred: bool
    crowd_faces: int | None = Field(default=None, description="Crowd faces found and blurred, over all clips in the edit.")
    ai_label: bool
    provenance: str | None = Field(default=None, description='"c2pa", "sidecar", or null for edits from before Privacy Guard.')
    provenance_note: str | None = None
    subtitles: bool = False
    subtitle_lines: int = 0
    not_licensable_clips: int | None = Field(default=None, description="Clips in the edit that may not be licensed (for "
                                                                       "example from fans under 18). Above 0: do not license it.")


class EditOut(BaseModel):
    id: str
    song: str | None
    status: str
    ai_label: str
    duration_s: float | None
    clip_count: int
    segments: int
    multi_angle_segments: int
    video_url: str | None
    created_at: str
    error: str | None = None
    provenance: dict | None
    safety: SafetyOut
    batch_id: str | None = None
    style: dict | None = Field(default=None, description="Style DNA edits: the style measured from the cuts, "
                                                         "the facts of the plan. Null for simple edits.")


def _song_or_404(song: str) -> str:
    if song not in [s["title"] for s in config.SETLIST]:
        raise HTTPException(404, f"Unknown song. Choose one of: {', '.join(s['title'] for s in config.SETLIST)}.")
    return song


def _edit_out(row: dict) -> EditOut:
    prov = db.loads(row["provenance_json"], None)
    style = db.loads(row["style_vector"], {}) or {}
    segments = (prov or {}).get("segments") or []
    # Edits from before Privacy Guard have the label and nothing else, and say so.
    safety = db.loads(row["safety_json"], None) or {"faces_blurred": False, "ai_label": True}
    return EditOut(
        id=row["id"], song=row["song"], status=row["status"], ai_label=row["ai_label"],
        duration_s=style.get("duration_s"), clip_count=len(db.loads(row["clip_ids"], []) or []),
        segments=len(segments), multi_angle_segments=sum(1 for s in segments if s["kind"] == "multi_angle"),
        video_url=f"/api/studio/edits/{row['id']}/video" if row["status"] == "ready" else None,
        created_at=row["created_at"], error=style.get("error"), provenance=prov, safety=SafetyOut(**safety),
        batch_id=row["batch_id"],
        style={k: style.get(k) for k in ("realized", "target", "facts")} if style.get("realized") else None)


router = APIRouter(tags=["studio"])


@router.get("/api/studio/songs", response_model=list[StudioSong])
def studio_songs() -> list[StudioSong]:
    edits = {r["song"]: r["n"] for r in db.query_all(
        "SELECT song, COUNT(*) AS n FROM edits e WHERE status = 'ready'" + db.no_test_edit("e") + " GROUP BY song")}
    kept_out = passport.left_out_by_song()
    out = []
    for s in config.SETLIST:
        clips, skipped = usable_clips(s["title"])
        refused = kept_out.get(s["title"], {"count": 0, "simulated": 0})
        groups = group_moments(clips)
        out.append(StudioSong(song=s["title"], usable_clips=len(clips), moments=len(groups),
                              multi_angle_moments=sum(1 for g in groups if len(g) > 1), skipped=len(skipped),
                              no_consent=refused["count"], no_consent_simulated=refused["simulated"],
                              edits=edits.get(s["title"], 0)))
    return out


@router.get("/api/studio/clips", response_model=StudioClipsOut)
def studio_clips(song: str = Query(...), include_test: bool = Query(
        False, description="Tests and the smoke flow only: also list the synthetic test clips.")) -> StudioClipsOut:
    """Clips the artist may use for a song (Clip Passport: artist edits allowed). No fan details."""
    clips, skipped = usable_clips(_song_or_404(song), include_test=include_test)
    groups = group_moments(clips)
    out = []
    for i, g in enumerate(groups):
        for c in g:
            out.append(StudioClipOut(id=c.id, show_start_s=round(c.start_s, 2), duration_s=c.duration_s, zone=c.zone,
                                     source=c.source, quality=c.quality, mean_energy=round(c.mean_energy(0, c.duration_s), 3),
                                     moment=i + 1, angles=len(g)))
    return StudioClipsOut(song=song, clips=out, skipped=skipped, moments=len(groups),
                          multi_angle_moments=sum(1 for g in groups if len(g) > 1))


def create_edit(song: str, clip_ids: list[str] | None = None, max_seconds: float = DEFAULT_MAX_SECONDS,
                options: Options = Options(), include_test: bool = False) -> dict:
    """Plan and render one edit; store it in `edits`. Returns the edits row."""
    clips, skipped = usable_clips(song, options.blur_crowd, include_test)
    if clip_ids is not None:
        wanted = set(clip_ids)
        unknown = wanted - {c.id for c in clips}
        if unknown:
            raise HTTPException(422, f"{len(unknown)} of the chosen clips cannot be used for {song} "
                                     "(not available, not this song, or the Clip Passport does not allow artist edits).")
        clips = [c for c in clips if c.id in wanted]
    if not clips:
        raise HTTPException(409, f"No clips the artist may use for {song} yet."
                                 + (f" {len(skipped)} left out (see /api/studio/clips)." if skipped else ""))
    segments = plan_edit(clips, max_seconds)
    edit_id = uuid.uuid4().hex
    rel = f"renders/{edit_id}.mp4"
    by_id = {c.id: c for c in clips}
    provenance = _provenance(edit_id, song, segments, by_id)
    used = [c["clip_id"] for c in provenance["clips"]]
    style = {"version": STYLE_VERSION, "options": asdict(options), "shot_s": SHOT_S, "max_seconds": max_seconds,
             "multi_angle": any(s["kind"] == "multi_angle" for s in segments)}
    now = db.now_iso()
    db.insert("edits", {"id": edit_id, "batch_id": edit_id, "variant": 0, "song": song, "clip_ids": db.dumps(used),
                        "style_vector": db.dumps(style), "status": "rendering", "render_path": rel,
                        "ai_label": EDIT_LABEL, "provenance_json": db.dumps(provenance),
                        "created_at": now, "updated_at": now})
    try:
        with _render_lock:
            duration, safety = produce(
                song=song, clip_ids=used, options=options, heard=stretches(segments, song), track=False,
                out=config.settings.data_dir / rel,
                draw=lambda path, files, srt: render(segments, path, song=song, files=files, srt=srt))
        db.update("edits", "id", edit_id, {"status": "ready", "style_vector": db.dumps({**style, "duration_s": duration}),
                                           "safety_json": db.dumps(safety), "updated_at": db.now_iso()})
    except RenderError as exc:
        log.warning("edit %s failed: %s", edit_id, exc)
        db.update("edits", "id", edit_id, {"status": "failed", "updated_at": db.now_iso(),
                                           "style_vector": db.dumps({**style, "error": str(exc)})})
    return db.get("edits", "id", edit_id)


@router.post("/api/studio/edits", response_model=EditOut, status_code=201)
def post_edit(body: EditIn) -> EditOut:
    """Render one edit for a song now (a few seconds). Labeled 'AI-generated - Afterglow'; no fan credits."""
    row = create_edit(_song_or_404(body.song), body.clip_ids, body.max_seconds, Options(body.blur_crowd, body.subtitles),
                      include_test=body.include_test)
    if row["status"] != "ready":
        raise HTTPException(500, f"Rendering failed: {_edit_out(row).error}")
    return _edit_out(row)


@router.get("/api/studio/edits", response_model=list[EditOut])
def list_edits(song: str | None = None) -> list[EditOut]:
    hide = db.no_test_edit("e")                   # edits made from a synthetic test clip are not shown to the artist
    if song:
        rows = db.query_all(f"SELECT * FROM edits e WHERE song = ?{hide} ORDER BY created_at DESC, rowid DESC", (song,))
    else:
        rows = db.query_all(f"SELECT * FROM edits e WHERE 1 = 1{hide} ORDER BY created_at DESC, rowid DESC")
    return [_edit_out(r) for r in rows]


@router.get("/api/studio/edits/{edit_id}", response_model=EditOut)
def get_edit(edit_id: str) -> EditOut:
    row = db.get("edits", "id", edit_id)
    if not row:
        raise HTTPException(404, "Edit not found.")
    return _edit_out(row)


def _video_or_404(edit_id: str) -> Path:
    row = db.get("edits", "id", edit_id)
    path = config.settings.data_dir / (row["render_path"] or "") if row else None
    if not row or row["status"] != "ready" or not path.is_file():
        raise HTTPException(404, "Video not found.")
    return path


@router.get("/api/studio/edits/{edit_id}/video", response_class=FileResponse)
def edit_video(edit_id: str) -> FileResponse:
    return FileResponse(_video_or_404(edit_id), media_type="video/mp4")


@router.get("/api/studio/edits/{edit_id}/provenance")
def edit_provenance(edit_id: str) -> dict:
    """The provenance manifest, read back from the file and checked against it."""
    found = provenance.read(_video_or_404(edit_id))
    if not found:
        raise HTTPException(404, "This edit has no provenance manifest: it was made before Privacy Guard.")
    return found
