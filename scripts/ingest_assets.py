#!/usr/bin/env python3
"""Ingest the demo's AI-generated clips (assets/clips/) through the same API flow as a fan.

    python scripts/ingest_assets.py              (from the project root or backend/)
    python scripts/ingest_assets.py --dry-run    (only print the plan)

For every video in assets/clips/:

1. Normalize with ffmpeg: vertical 720x1280 (scaled to fill the frame, then cropped
   around `crop_x`), at most 15 s, at most 30 fps, H.264 + AAC, the visible label
   "AI-generated - Afterglow". The generator's own metadata is dropped; ours is written
   (the label, where video and audio came from, creation_time = the filming time).
2. Audio: the clip's own generated sound is ALWAYS replaced by a section of a track from
   assets/music/ (AI video tools make different sound for every clip, which would break
   the Moment Scan audio signals and the sync in Artist Studio). If the clip had sound,
   it stays only as a quiet background layer, 18 dB under the music.
   - Clips that show the same moment from different angles get the same track and the
     exact same start offset, so their audio matches and Studio can cut between them.
     Groups come from assets/clips/moment_groups.json, or from file names with a shared
     prefix: peak_a.mp4, peak_b.mp4, peak_c.mp4.
   - Other moments get other offsets: calm clips from quiet sections, energetic clips
     from loud ones (the energy comes from moment_groups.json, or from the clip's motion).
3. The track's setlist song, a zone and a filming time (song start + offset) are
   assigned, and a simulated fan from that zone is picked (different fans for the
   angles of one moment).
4. ffprobe check: exactly one audio stream, one video stream, 720x1280, at most 15 s.
5. Upload through the API as that fan: log in, 2 MB chunks, complete. The clip then
   goes through Moment Scan, the Clip Passport and points like any fan clip. Source
   "ai_generated", shown as "AI-generated demo content".

Idempotent: a file already ingested (same file name) is skipped. The plan (track and
offset of every moment) is kept in the database, so a re-run, or a clip added later,
never moves a moment that is already there.

Tracks: assets/music/*.mp3|wav|m4a|aac|ogg|flac. Each is matched to a setlist song by
assets/music/tracks.json ({"file.mp3": "Song title"}), else by exact title, else by
the first word ("Neon Tide.mp3" -> "Neon Ferry"), else to the next song without a track.
The filming time is the position in the track: the track plays from the song's start.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "backend"))

import numpy as np  # noqa: E402

from app import config, db, media, seed  # noqa: E402

CLIP_EXTENSIONS = (".mp4", ".mov", ".m4v", ".webm", ".mkv")
MUSIC_EXTENSIONS = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")
WIDTH, HEIGHT = 720, 1280
MAX_SECONDS = 15.0
MAX_FPS = 30.0
CROWD_GAIN_DB = -18.0
CROWD_MIN_DBFS = -55.0          # quieter than this counts as "no sound"
ENERGIES = ("calm", "medium", "high")
WINDOW_MARGIN_S = 3.0           # different moments on one track stay at least this far apart
TRACK_SPREAD_DB = 1.5           # cost per moment already placed on a track (spreads moments over tracks)
SECTION_MIN_DBFS = -45.0        # a music section must not contain seconds quieter than this
TRACK_EDGE_S = 3                # sections stay this far from a track's start and end (fades)
SOURCE = "ai_generated"
CLIP_LABEL = "AI-generated demo content"
PLAN_KEY = "ingest_plan"


class IngestError(RuntimeError):
    pass


@dataclass
class ClipSpec:
    path: Path
    zone: str | None = None
    crop_x: float = 0.5


@dataclass
class Moment:
    key: str
    clips: list[ClipSpec]
    energy: str | None = None          # calm / medium / high; None = measure it


@dataclass
class Track:
    path: Path
    song: str
    loudness_db: np.ndarray = field(repr=False)

    @property
    def seconds(self) -> int:
        return len(self.loudness_db)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def discover_clips(clips_dir: Path) -> list[Path]:
    return sorted(p for p in clips_dir.iterdir() if p.is_file() and p.suffix.lower() in CLIP_EXTENSIONS)


def _spec(path: Path, settings: dict) -> ClipSpec:
    zone = settings.get("zone")
    if zone is not None and zone not in config.ZONES:
        raise IngestError(f"{path.name}: zone must be one of {', '.join(config.ZONES)}")
    crop_x = float(settings.get("crop_x", 0.5))
    if not 0.0 <= crop_x <= 1.0:
        raise IngestError(f"{path.name}: crop_x must be between 0 and 1")
    return ClipSpec(path=path, zone=zone, crop_x=crop_x)


def _energy(name: str, value) -> str | None:
    if value is None:
        return None
    if value not in ENERGIES:
        raise IngestError(f"{name}: energy must be one of {', '.join(ENERGIES)}")
    return value


def load_moments(clips_dir: Path, files: list[Path] | None = None, log=print) -> list[Moment]:
    """Group the clips into moments: moment_groups.json first, then shared prefixes (peak_a, peak_b)."""
    files = discover_clips(clips_dir) if files is None else files
    by_name = {p.name: p for p in files}
    manifest_path = clips_dir / "moment_groups.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    settings = {k: v for k, v in (manifest.get("clips") or {}).items() if not k.startswith("_")}
    moments: list[Moment] = []
    grouped: set[str] = set()
    for name, group in (manifest.get("groups") or {}).items():
        if name.startswith("_"):
            continue
        specs = []
        for entry in group.get("clips") or []:
            entry = {"file": entry} if isinstance(entry, str) else dict(entry)
            path = by_name.get(entry.get("file", ""))
            if path is None:
                log(f"  note: moment_groups.json lists {entry.get('file')!r}, which is not in {clips_dir}")
                continue
            if path.name in grouped:
                raise IngestError(f"{path.name} is in more than one group")
            grouped.add(path.name)
            specs.append(_spec(path, {**settings.get(path.name, {}), **entry}))
        if specs:
            moments.append(Moment(key=f"group:{name}", clips=specs, energy=_energy(name, group.get("energy"))))
    prefixes: dict[str, list[Path]] = {}
    for path in files:
        if path.name in grouped:
            continue
        m = re.fullmatch(r"(.+)_([a-z])", path.stem)
        if m:
            prefixes.setdefault(m.group(1), []).append(path)
    for prefix, paths in sorted(prefixes.items()):
        if len(paths) < 2:
            continue
        for p in paths:
            grouped.add(p.name)
        moments.append(Moment(key=f"group:{prefix}", clips=[_spec(p, settings.get(p.name, {})) for p in paths]))
    for path in files:
        if path.name not in grouped:
            s = settings.get(path.name, {})
            moments.append(Moment(key=f"clip:{path.name}", clips=[_spec(path, s)],
                                  energy=_energy(path.name, s.get("energy"))))
    return sorted(moments, key=lambda m: m.key)


def _song_for(stem: str, mapping: dict[str, str], taken: set[str]) -> str | None:
    titles = [s["title"] for s in config.SETLIST]
    if stem in mapping:
        return mapping[stem]
    exact = next((t for t in titles if t.casefold() == stem.casefold()), None)
    if exact and exact not in taken:
        return exact
    first = stem.split()[0].casefold() if stem.split() else ""
    return next((t for t in titles if t.split()[0].casefold() == first and t not in taken), None)


def track_loudness(path: Path) -> np.ndarray:
    samples = media._decode_audio(path)
    seconds = len(samples) // media.AUDIO_RATE
    if seconds < 5:
        raise IngestError(f"{path.name}: the track is shorter than 5 seconds")
    loud, _ = media.audio_per_second(samples, seconds)
    return loud


def discover_tracks(music_dir: Path, log=print) -> list[Track]:
    paths = sorted(p for p in music_dir.iterdir() if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS)
    mapping_path = music_dir / "tracks.json"
    raw = json.loads(mapping_path.read_text(encoding="utf-8")) if mapping_path.is_file() else {}
    titles = [s["title"] for s in config.SETLIST]
    mapping = {}
    for file, song in raw.items():
        if file.startswith("_"):
            continue
        if song not in titles:
            raise IngestError(f"tracks.json: {song!r} is not a setlist song")
        mapping[Path(file).stem] = song
    taken: set[str] = set()
    assigned: dict[Path, str] = {}
    for p in paths:
        song = _song_for(p.stem, mapping, taken)
        if song:
            assigned[p] = song
            taken.add(song)
    for p in paths:                    # tracks without a match take the next free song
        if p not in assigned:
            free = next((t for t in titles if t not in taken), None)
            if free is None:
                log(f"  note: {p.name} is not used (every song already has a track)")
                continue
            assigned[p] = free
            taken.add(free)
    return [Track(path=p, song=assigned[p], loudness_db=track_loudness(p)) for p in paths if p in assigned]


# ---------------------------------------------------------------------------
# Clip facts
# ---------------------------------------------------------------------------
def probe(path: Path) -> dict:
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration:stream=codec_type,width,height,avg_frame_rate", "-of", "json", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise IngestError(f"{path.name}: ffprobe failed: {proc.stderr.strip()[-200:]}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    fps = 0.0
    if video:
        num, _, den = (video[0].get("avg_frame_rate") or "0/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    return {"duration_s": float((data.get("format") or {}).get("duration") or 0), "video_streams": len(video),
            "audio_streams": len(audio), "width": video[0].get("width") if video else None,
            "height": video[0].get("height") if video else None, "fps": fps}


def sound_level_db(path: Path) -> float:
    """Overall RMS level of the clip's own sound (dBFS); -100 without sound."""
    if probe(path)["audio_streams"] == 0:
        return media.SILENCE_DB
    samples = media._decode_audio(path)
    if samples.size == 0:
        return media.SILENCE_DB
    rms = float(np.sqrt(np.mean(samples * samples)))
    return max(media.SILENCE_DB, 20 * math.log10(rms)) if rms > 0 else media.SILENCE_DB


def motion_level(path: Path) -> float:
    """Mean normalized motion (0-1) of a clip, measured like Moment Scan does."""
    info = media.probe(path)
    seconds = max(1, math.ceil(info["duration_s"] - 1e-6))
    motion = media._analyze_video(path, info, seconds)["motion"]
    return float(np.clip(motion / media.MOTION_REF, 0, 1).mean())


def resolve_energies(moments: list[Moment], log=print) -> None:
    """Fill in the energy of moments that have none, from the clips' motion (thirds by rank)."""
    unknown = [m for m in moments if m.energy is None]
    if not unknown:
        return
    levels = {m.key: float(np.mean([motion_level(c.path) for c in m.clips])) for m in unknown}
    ranked = sorted(unknown, key=lambda m: levels[m.key])
    for i, m in enumerate(ranked):
        if len(ranked) >= 3:
            m.energy = ENERGIES[min(2, i * 3 // len(ranked))]
        else:
            v = levels[m.key]
            m.energy = "high" if v > 0.5 else "calm" if v < 0.2 else "medium"
        log(f"  {m.key}: energy {m.energy} (motion {levels[m.key]:.2f})")


# ---------------------------------------------------------------------------
# The plan: track and offset per moment
# ---------------------------------------------------------------------------
def _clip_seconds(moment: Moment) -> float:
    return min(MAX_SECONDS, max(probe(c.path)["duration_s"] for c in moment.clips))


def plan_moments(moments: list[Moment], tracks: list[Track], existing: dict | None = None,
                 durations: dict[str, float] | None = None) -> dict:
    """{moment key: {"track", "song", "offset_s", "duration_s", "energy"}}. Existing entries are kept."""
    if not tracks:
        raise IngestError("no music tracks found")
    by_name = {t.path.name: t for t in tracks}
    plan = {k: v for k, v in (existing or {}).items() if v.get("track") in by_name}
    used: dict[str, list[tuple[float, float]]] = {t.path.name: [] for t in tracks}
    for entry in plan.values():
        used[entry["track"]].append((entry["offset_s"], entry["offset_s"] + entry["duration_s"]))
    durations = durations or {}
    todo = [m for m in moments if m.key not in plan]
    order = {"high": 0, "calm": 1, "medium": 2}
    todo.sort(key=lambda m: (order.get(m.energy or "medium", 2), m.key))
    if not todo:
        return plan

    def windows(track: Track, dur: int):
        """(offset, mean dBFS) of every section without near-silence (no intro silence, no fade-out tail)."""
        loud = track.loudness_db
        csum = np.concatenate([[0.0], np.cumsum(loud)])
        for o in range(TRACK_EDGE_S, track.seconds - dur - TRACK_EDGE_S):
            if loud[o:o + dur].min() > SECTION_MIN_DBFS:
                yield o, (csum[o + dur] - csum[o]) / dur

    for m in todo:
        dur = durations.get(m.key) or _clip_seconds(m)
        whole = max(1, math.ceil(dur))
        all_means = [v for t in tracks for _, v in windows(t, whole)]
        if not all_means:
            raise IngestError(f"{m.key}: every track is shorter than the clip")
        target = {"calm": np.percentile(all_means, 10), "high": np.percentile(all_means, 90)}.get(
            m.energy or "medium", float(np.median(all_means)))
        best = None
        for t in tracks:
            busy = used[t.path.name]
            for o, mean in windows(t, whole):
                if any(o < b + WINDOW_MARGIN_S and o + dur > a - WINDOW_MARGIN_S for a, b in busy):
                    continue
                cost = abs(mean - target) + TRACK_SPREAD_DB * len(busy)
                if best is None or cost < best[0]:
                    best = (cost, t, o, mean)
        if best is None:
            raise IngestError(f"{m.key}: no free section left in the music tracks")
        _, t, o, mean = best
        plan[m.key] = {"track": t.path.name, "song": t.song, "offset_s": float(o), "duration_s": round(dur, 3),
                       "energy": m.energy, "section_dbfs": round(float(mean), 1)}
        used[t.path.name].append((o, o + dur))
    return plan


def filmed_at(song: str, offset_s: float) -> datetime:
    entry = next(s for s in config.SETLIST if s["title"] == song)
    return config.show_start() + timedelta(seconds=entry["start_s"] + offset_s)


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def normalize(src: Path, dst: Path, *, track: Path, offset_s: float, crop_x: float, moment_at: datetime,
              track_song: str) -> dict:
    """Vertical 720x1280, <= 15 s, the music section as audio (+ the clip's own sound at -18 dB)."""
    facts = probe(src)
    if facts["video_streams"] < 1:
        raise IngestError(f"{src.name}: no video stream")
    dur = round(min(MAX_SECONDS, facts["duration_s"]), 3)
    crowd_db = sound_level_db(src)
    crowd = crowd_db > CROWD_MIN_DBFS
    font = media.find_font()
    fps = f",fps={MAX_FPS:g}" if facts["fps"] > MAX_FPS + 0.01 else ""
    label = media.drawtext(config.AI_LABEL, size=int(HEIGHT * 0.022), x=str(int(WIDTH * 0.04)),
                           y=str(int(HEIGHT * 0.03)), font=font)
    video = (f"[0:v]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
             f"crop={WIDTH}:{HEIGHT}:x='max(0,min(iw-{WIDTH},iw*{crop_x:.3f}-{WIDTH // 2}))':y='(ih-{HEIGHT})/2'"
             f"{fps},setsar=1")
    audio_fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    music = f"[1:a]{audio_fmt},apad,atrim=0:{dur},asetpts=PTS-STARTPTS"
    if crowd:
        graph_audio = (f"{music}[m];[0:a]{audio_fmt},volume={CROWD_GAIN_DB}dB,apad,atrim=0:{dur},"
                       f"asetpts=PTS-STARTPTS[c];[m][c]amix=inputs=2:duration=first:normalize=0[a]")
    else:
        graph_audio = f"{music}[a]"
    comment = (f"{CLIP_LABEL} - Afterglow. {config.AI_LABEL}. Video made with an AI video generator; "
               f"audio: AI-generated track '{track.stem}' ({track_song}) from {offset_s:g} s"
               + (f", the clip's own generated sound {CROWD_GAIN_DB:g} dB under it" if crowd else "")
               + ". Fictional show; no real people, music or brands.")
    created = moment_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")

    def run(with_label: bool) -> subprocess.CompletedProcess:
        graph = f"{video}{',' + label if with_label else ''},format=yuv420p[v];{graph_audio}"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
               "-ss", f"{offset_s:.3f}", "-t", f"{dur:.3f}", "-i", str(track),
               "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-t", f"{dur:.3f}",
               *media.video_encoder(), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
               "-ac", "2", "-map_metadata", "-1", "-metadata", f"title=Afterglow demo clip ({CLIP_LABEL})",
               "-metadata", f"comment={comment}", "-metadata", f"creation_time={created}",
               "-movflags", "+faststart", str(dst)]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)

    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = run(with_label=True)
    labeled = proc.returncode == 0
    if not labeled:               # most likely no usable font for drawtext
        proc = run(with_label=False)
        if proc.returncode != 0:
            raise IngestError(f"{src.name}: ffmpeg failed: {proc.stderr.strip()[-300:]}")
        print(f"  warning: {src.name} rendered WITHOUT the visible label (no font; set AFTERGLOW_FONT)",
              file=sys.stderr)
    return {"duration_s": dur, "crowd_layer": crowd, "crowd_dbfs": round(crowd_db, 1), "visible_label": labeled}


def verify_output(path: Path) -> dict:
    """The ffprobe check every ingested clip must pass."""
    facts = probe(path)
    problems = []
    if facts["audio_streams"] != 1:
        problems.append(f"{facts['audio_streams']} audio streams (expected exactly 1)")
    if facts["video_streams"] != 1:
        problems.append(f"{facts['video_streams']} video streams (expected 1)")
    if (facts["width"], facts["height"]) != (WIDTH, HEIGHT):
        problems.append(f"{facts['width']}x{facts['height']} (expected {WIDTH}x{HEIGHT})")
    if facts["duration_s"] > MAX_SECONDS + 0.1:
        problems.append(f"{facts['duration_s']:.2f} s (expected at most {MAX_SECONDS:g} s)")
    if problems:
        raise IngestError(f"{path.name}: " + "; ".join(problems))
    return facts


# ---------------------------------------------------------------------------
# Zones and fans
# ---------------------------------------------------------------------------
def assign_zones(moments: list[Moment], existing: dict[str, str] | None = None) -> dict[str, str]:
    """Zone per clip file: from the manifest, else round-robin, different zones within a group."""
    zones = dict(existing or {})
    turn = 0
    for m in moments:
        taken = {zones[c.path.name] for c in m.clips if c.path.name in zones}
        for c in m.clips:
            if c.path.name in zones:
                continue
            if c.zone:
                zones[c.path.name] = c.zone
            else:
                free = [z for z in config.ZONES if z not in taken] or list(config.ZONES)
                zones[c.path.name] = free[turn % len(free)]
                turn += 1
            taken.add(zones[c.path.name])
    return zones


def pick_fan(profiles: list[dict], zone: str, exclude: set[str]) -> dict:
    """The simulated fan in `zone` with the fewest AI-generated clips, artist-usable first."""
    counts = {r["ticket_code"]: r["n"] for r in db.query_all(
        "SELECT f.ticket_code, COUNT(*) AS n FROM clips c JOIN fans f ON f.id = c.fan_id "
        "WHERE c.source = ? GROUP BY f.ticket_code", (SOURCE,))}
    fans = [p for p in seed.fans_in_zone(profiles, zone, artist_use=True) if p["ticket_code"] not in exclude]
    if not fans:
        fans = [p for p in seed.fans_in_zone(profiles, zone) if p["ticket_code"] not in exclude] or \
            seed.fans_in_zone(profiles, zone)
    return min(fans, key=lambda p: (counts.get(p["ticket_code"], 0), p["ticket_code"]))


# ---------------------------------------------------------------------------
def run(clips_dir: Path = config.CLIP_ASSETS_DIR, music_dir: Path = config.MUSIC_ASSETS_DIR, *,
        dry_run: bool = False, client=None, log=print) -> list[dict]:
    config.ensure_dirs()
    db.init_db()
    if not media.ffmpeg_available():
        raise IngestError("ffmpeg/ffprobe not found")
    files = discover_clips(clips_dir)
    if not files:
        log(f"No clips in {clips_dir}.")
        return []
    moments = load_moments(clips_dir, files, log)
    tracks = discover_tracks(music_dir, log)
    log(f"Clips: {len(files)} in {len(moments)} moments. Tracks: "
        + ", ".join(f"{t.path.name} -> {t.song} ({t.seconds} s)" for t in tracks))
    stored = db.loads((db.get("meta", "key", PLAN_KEY) or {}).get("value"), {}) or {}
    plan = stored.get("moments", {})
    resolve_energies([m for m in moments if m.key not in plan], log)
    plan = plan_moments(moments, tracks, plan)
    zones = assign_zones(moments, stored.get("zones"))
    if not dry_run:
        db.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (PLAN_KEY, db.dumps({"moments": plan, "zones": zones})))

    profiles = seed.ensure_simulated_fans() if not dry_run else seed.fan_profiles()
    out_dir = config.settings.data_dir / "ingest"
    results: list[dict] = []
    jobs = []
    for m in moments:
        p = plan[m.key]
        moment_at = filmed_at(p["song"], p["offset_s"])
        used_fans: set[str] = set()
        for c in m.clips:
            row = {"file": c.path.name, "moment": m.key, "angles": len(m.clips), "energy": p["energy"],
                   "track": p["track"], "offset_s": p["offset_s"], "song": p["song"], "zone": zones[c.path.name],
                   "filmed_at": moment_at.isoformat(), "show_offset_s": (moment_at - config.show_start()).total_seconds()}
            existing = seed.uploaded_clip(c.path.name, SOURCE)
            if existing:
                fan = db.get("fans", "id", existing["fan_id"])
                used_fans.add(fan["ticket_code"] if fan else "")
                results.append({**row, "status": "skipped (already ingested)", "clip_id": existing["id"],
                                "clip_status": existing["status"]})
                continue
            fan = pick_fan(profiles, zones[c.path.name], used_fans)
            used_fans.add(fan["ticket_code"])
            row["ticket_code"] = fan["ticket_code"]
            if dry_run:
                results.append({**row, "status": "planned"})
                continue
            dst = out_dir / f"{c.path.stem}.mp4"
            info = normalize(c.path, dst, track=next(t.path for t in tracks if t.path.name == p["track"]),
                             offset_s=p["offset_s"], crop_x=c.crop_x, moment_at=moment_at, track_song=p["song"])
            facts = verify_output(dst)
            jobs.append((c, row, dst, {**info, "checked": facts}))
    if jobs:
        with (seed.api_client() if client is None else nullcontext(client)) as api:
            waits = []
            for c, row, dst, info in jobs:
                headers = seed.api_login(api, row["ticket_code"])
                clip = seed.api_upload(api, headers, dst, filename=c.path.name, filmed_at=row["filmed_at"],
                                       zone=row["zone"], source=SOURCE)
                waits.append((headers, clip["id"]))
                results.append({**row, **info, "status": "uploaded", "clip_id": clip["id"]})
                log(f"  uploaded {c.path.name} as {row['ticket_code']} ({row['zone']}, {row['song']} "
                    f"+{row['offset_s']:g} s from {row['track']})")
            done = seed.api_wait(api, waits)
        for r in results:
            if r["status"] == "uploaded":
                clip = done.get(r["clip_id"]) or {}
                r["clip_status"] = clip.get("status", "timeout")
                r["sponsors"] = [s["sponsor"] for s in ((clip.get("scan") or {}).get("sponsors") or [])]
                r["points"] = (clip.get("points") or {}).get("amount")
                r["source_label"] = clip.get("source_label")
        manifest = out_dir / "manifest.json"
        manifest.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    return results


def print_report(results: list[dict], log=print) -> None:
    for r in sorted(results, key=lambda x: (x["show_offset_s"], x["file"])):
        t = int(r["show_offset_s"])
        extra = ""
        if r.get("clip_status"):
            extra = f" -> {r['clip_status']}"
            if r.get("sponsors") is not None:
                extra += f", sponsors: {', '.join(r['sponsors']) or 'none'}, points: {r.get('points')}"
        log(f"{r['status']:<26} {r['file']:<46} {r['moment']:<28} {r['energy']:<6} {r['song']:<15} "
            f"{t // 60}:{t % 60:02d}  {r['zone']:<11} {r['track']} @ {r['offset_s']:g} s{extra}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest assets/clips through the fan upload API (idempotent).")
    parser.add_argument("--clips", type=Path, default=config.CLIP_ASSETS_DIR)
    parser.add_argument("--music", type=Path, default=config.MUSIC_ASSETS_DIR)
    parser.add_argument("--dry-run", action="store_true", help="print the plan; normalize and upload nothing")
    args = parser.parse_args(argv)
    try:
        results = run(args.clips, args.music, dry_run=args.dry_run)
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print_report(results)
    bad = [r for r in results if r.get("clip_status") not in (None, "available")]
    new = sum(1 for r in results if r["status"] == "uploaded")
    print(f"Ingested {new} new clip(s), {len(results) - new} already there or planned"
          + (f"; {len(bad)} not available" if bad else "") + ".")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
