"""Edit planner: turns a song and a point in the Style DNA space into a vertical edit (used by style_dna.py).

A style is 8 numbers from 0 to 1 (DIMS). plan() picks shots from Passport-approved clips only and
measures what it made: `realized` is computed from the planned cuts, not copied from the request,
because short clips cannot give every style. Style DNA learns from `realized`.

1. Sound bed: the song's AI-generated track (assets/music, the loudest stretch of the right length) when
   there is one, so the music never breaks at a cut; otherwise the chosen clips' own sound, piece by piece.
2. Cuts: shot length follows the bed's loudness (cut_rate in the loud half, shot_length in the quiet half);
   `sync` is the share of cuts moved onto the nearest onset (a sudden rise in level).
3. Clips: ranked by Clip Review score first (the artist's own likes and skips count most); only the best
   ones that give enough footage are used. Among them, each shot takes the clip and the second that bring
   the edit closest to the wanted crowd share and energy, without showing the same footage twice if it can.
4. render(): 720x1280, 30 fps, color and zoom by style, "AI-generated - Afterglow" on screen and in the
   file's metadata. No fan names or credits, by design. It runs inside studio.produce(), which adds the
   safety steps (faces, subtitles, provenance).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import clip_review, config, db, media, studio, subtitles

# (key, plain name, what 0 means, what 1 means)
DIMS: list[tuple[str, str, str, str]] = [
    ("cut_rate", "Cut speed, loud parts", "slow", "fast"),
    ("shot_length", "Shot length, quiet parts", "short", "long"),
    ("crowd", "Crowd vs stage", "stage", "crowd"),
    ("sync", "Cuts on the beat", "free", "on it"),
    ("color", "Color and contrast", "natural", "punchy"),
    ("motion", "Zoom and motion", "still", "moving"),
    ("peaks", "Peak moments", "calmer", "peaks"),
    ("length", "Length", "short", "long"),
]
KEYS = [d[0] for d in DIMS]

LOUD_SHOT_S = (2.4, 0.5)          # cut_rate 0 -> 1 (geometric)
QUIET_SHOT_S = (1.1, 3.6)         # shot_length 0 -> 1 (geometric)
LENGTH_S = (8.0, 22.0)
ENV_HZ = 20                       # loudness envelope samples per second
ON_BEAT_S = 0.08                  # a cut this close to an onset is "on the beat"
FOOTAGE_FACTOR = 3.0              # keep the best-ranked clips until they give this much of the edit's length
MIN_CLIPS = 8
FPS = studio.FPS


@dataclass
class Footage:
    clip: studio.StudioClip
    crowd: float                  # 0 = all stage, 1 = all crowd (an estimate, see clip_review.ZONE_STAGE)
    rank: float                   # Clip Review score, moved by the artist's own like or skip
    used: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class Shot:
    clip: studio.StudioClip
    start: float                  # in the clip
    frames: int
    t: float                      # in the edit
    crowd: float
    energy: float                 # 0-1 within the song's footage

    @property
    def dur(self) -> float:
        return self.frames / FPS


@dataclass
class Plan:
    song: str
    target: dict[str, float]
    shots: list[Shot]
    bed: list[tuple[str, float, float]]      # (file, start, seconds)
    bed_kind: str                            # "track" or "clips"
    realized: dict[str, float]
    bed_clips: list[studio.StudioClip] = field(default_factory=list)    # whose sound it is, when bed_kind is "clips"

    @property
    def length(self) -> float:
        return sum(s.frames for s in self.shots) / FPS

    @property
    def clip_ids(self) -> list[str]:
        """Every clip that is seen or heard."""
        return sorted({s.clip.id for s in self.shots} | {c.id for c in self.bed_clips})

    def heard(self) -> list[subtitles.Stretch]:
        """Which part of the song is heard when. A track plays from its song's start (scripts/ingest_assets.py)."""
        starts = [0.0] if self.bed_kind == "track" else [c.start_s - studio.song_start(self.song) for c in self.bed_clips]
        out, t = [], 0.0
        for begins, (_, start, seconds) in zip(starts, self.bed):
            out.append(subtitles.Stretch(t, begins + start, seconds))
            t += seconds
        return out


def _geo(lo_hi: tuple[float, float], x: float) -> float:
    return lo_hi[0] * (lo_hi[1] / lo_hi[0]) ** x


def _ungeo(lo_hi: tuple[float, float], v: float) -> float:
    return min(1.0, max(0.0, math.log(v / lo_hi[0]) / math.log(lo_hi[1] / lo_hi[0])))


# ---------------------------------------------------------------------------
# The sound bed
# ---------------------------------------------------------------------------
def track_for(song: str) -> Path | None:
    """The song's track in assets/music, matched like scripts/ingest_assets.py (tracks.json, title, first word)."""
    folder = config.MUSIC_ASSETS_DIR
    if not folder.is_dir():
        return None
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"))
    mapping = folder / "tracks.json"
    if mapping.is_file():
        named = json.loads(mapping.read_text(encoding="utf-8"))
        hit = next((p for p in files if named.get(p.name) == song), None)
        if hit:
            return hit
    low = song.casefold()
    return (next((p for p in files if p.stem.casefold() == low), None)
            or next((p for p in files if p.stem.split()[0].casefold() == low.split()[0]), None))


@lru_cache(maxsize=64)
def envelope(path: str) -> np.ndarray:
    """RMS level at ENV_HZ, 0-1 relative to the file's loudest moments."""
    try:
        x = media._decode_audio(Path(path))
    except media.MediaError:
        return np.zeros(ENV_HZ)
    hop = media.AUDIO_RATE // ENV_HZ
    n = len(x) // hop
    if n < 2:
        return np.zeros(ENV_HZ)
    rms = np.sqrt(np.mean(x[:n * hop].reshape(n, hop) ** 2, axis=1))
    return np.clip(rms / max(1e-6, float(np.percentile(rms, 98))), 0, 1)


def onsets(env: np.ndarray) -> np.ndarray:
    """Times (s) where the level rises suddenly, at least 0.25 s apart."""
    rise = np.maximum(0, np.diff(env, prepend=env[:1]))
    if not rise.any():
        return np.array([])
    limit = rise.mean() + 0.75 * rise.std()
    picked: list[int] = []
    for i in np.argsort(-rise):
        if rise[i] < limit:
            break
        if all(abs(i - j) >= ENV_HZ * 0.25 for j in picked):
            picked.append(int(i))
    return np.array(sorted(picked)) / ENV_HZ


def make_bed(song: str, footage: list[Footage], length: float) -> tuple[list[tuple[str, float, float]], str, np.ndarray]:
    """(pieces, kind, loudness envelope) for an edit of about `length` seconds."""
    track = track_for(song)
    if track:
        env = envelope(str(track))
        length = min(length, len(env) / ENV_HZ)
        win = max(1, int(length * ENV_HZ))
        sums = np.convolve(env, np.ones(win), mode="valid")[::ENV_HZ]       # whole-second starts
        start = int(np.argmax(sums))
        return [(str(track), float(start), length)], "track", env[start * ENV_HZ:start * ENV_HZ + win]
    pieces, envs, total = [], [], 0.0
    for f in sorted((f for f in footage if f.clip.has_audio), key=lambda f: -f.rank):
        take = min(f.clip.duration_s, length - total)
        if take < 1.0:
            break
        pieces.append((f.clip, take))
        total += take
    pieces.sort(key=lambda p: p[0].start_s)
    for clip, take in pieces:
        env = envelope(clip.path)[:int(take * ENV_HZ)]
        envs.append(np.pad(env, (0, max(0, int(take * ENV_HZ) - len(env)))))
    if not pieces:
        return [], "clips", np.full(int(length * ENV_HZ), 0.5)
    return [(c.path, 0.0, take) for c, take in pieces], "clips", np.concatenate(envs)


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------
def gather(song: str, blur_crowd: bool = True) -> list[Footage]:
    """Usable clips (Clip Passport and Privacy Guard allow them) with their Clip Review rank."""
    clips, _ = studio.usable_clips(song, blur_crowd)
    if not clips:
        return []
    scores = clip_review.scores([c.id for c in clips])
    said = {r["clip_id"]: r["decision"] for r in clip_review.decisions()}
    out = []
    for c in clips:
        row = db.get("clips", "id", c.id)
        raw = clip_review.raw_features(json.loads(row["scan_json"] or "{}"), c.zone, song, c.duration_s)
        score = scores.get(c.id, 0.5)
        rank = 0.5 + score / 2 if said.get(c.id) == "like" else score / 4 if said.get(c.id) == "nope" else score
        out.append(Footage(clip=c, crowd=1.0 - raw["stage"], rank=rank))
    return out


def shortlist(footage: list[Footage], length: float) -> list[Footage]:
    """The best-ranked clips that together give enough footage for the edit."""
    kept, seconds = [], 0.0
    for f in sorted(footage, key=lambda f: (-f.rank, f.clip.id)):
        if len(kept) >= MIN_CLIPS and seconds >= FOOTAGE_FACTOR * length:
            break
        kept.append(f)
        seconds += f.clip.duration_s
    return kept


def _cut_times(env: np.ndarray, length: float, target: dict[str, float]) -> tuple[list[float], np.ndarray, float]:
    """Cut times, the smoothed loudness, and the loudness that separates loud from quiet."""
    smooth = np.convolve(env, np.ones(ENV_HZ) / ENV_HZ, mode="same")
    lo, hi = np.percentile(smooth, 10), np.percentile(smooth, 90)
    level = np.clip((smooth - lo) / max(1e-6, hi - lo), 0, 1)
    middle = float(np.median(level))
    beats = onsets(env)
    loud, quiet = _geo(LOUD_SHOT_S, target["cut_rate"]), _geo(QUIET_SHOT_S, target["shot_length"])
    cuts, t, debt = [0.0], 0.0, 0.0
    while True:
        here = float(level[min(len(level) - 1, int(t * ENV_HZ))])
        step = loud if here >= middle else quiet
        nxt = t + step
        if nxt > length - 0.35:
            break
        debt += target["sync"]
        if debt >= 1.0:                                   # this cut goes on the beat
            near = beats[(beats > t + 0.5 * step) & (beats < t + 1.6 * step)]
            if len(near):
                nxt = float(near[np.argmin(np.abs(near - nxt))])
                debt -= 1.0
        cuts.append(nxt)
        t = nxt
    return cuts, level, middle


def _window(f: Footage, dur: float, want: float, norm) -> tuple[float, float, float]:
    """(cost, start, energy) of the best stretch of a clip for a shot of `dur` seconds."""
    best = (9.0, 0.0, 0.5)
    last = max(0.0, f.clip.duration_s - dur - 0.05)
    for start in np.arange(0.0, last + 0.01, 0.25):
        energy = norm(f.clip.mean_energy(start, start + dur))
        seen = sum(max(0.0, min(b, start + dur) - max(a, start)) for a, b in f.used) / dur
        cost = 0.7 * abs(energy - want) + 1.5 * min(1.0, seen)
        if cost < best[0]:
            best = (cost, float(start), energy)
    return best


def plan(song: str, target: dict[str, float], footage: list[Footage] | None = None) -> Plan:
    """Shots for one edit of `song` in the style `target`. Raises studio.RenderError without usable clips."""
    target = {k: min(1.0, max(0.0, float(target.get(k, 0.5)))) for k in KEYS}
    footage = gather(song) if footage is None else [Footage(f.clip, f.crowd, f.rank) for f in footage]
    if not footage:
        raise studio.RenderError(f"No clips the artist may use for {song} yet.")
    wanted = LENGTH_S[0] + (LENGTH_S[1] - LENGTH_S[0]) * target["length"]
    length = min(wanted, sum(f.clip.duration_s for f in footage))
    chosen = shortlist(footage, length)
    bed, kind, env = make_bed(song, chosen, length)
    length = min(length, len(env) / ENV_HZ)
    cuts, level, middle = _cut_times(env, length, target)

    energies = [e for f in chosen for e in (f.clip.energy or [0.5])]
    lo, hi = float(np.percentile(energies, 10)), float(np.percentile(energies, 90))
    norm = (lambda e: min(1.0, max(0.0, (e - lo) / (hi - lo)))) if hi - lo > 0.02 else (lambda e: 0.5)
    crowds = [f.crowd for f in chosen]
    spread = max(crowds) - min(crowds)
    want_crowd = min(crowds) + spread * target["crowd"]

    edges = [round(c * FPS) for c in cuts] + [round(length * FPS)]
    shots: list[Shot] = []
    crowd_time, total = 0.0, 0.0
    longest = max(f.clip.duration_s for f in chosen)
    for a, b in zip(edges, edges[1:]):
        frames = max(1, b - a)
        dur = frames / FPS
        options = []
        for f in chosen:
            if f.clip.duration_s + 0.01 < min(dur, longest):
                continue
            cost, start, energy = _window(f, dur, target["peaks"], norm)
            if spread > 0.05:                 # how far this clip is from the wanted mix, in shares of what is possible
                mix = (crowd_time + f.crowd * dur) / (total + dur)
                cost += (1.2 * abs(mix - want_crowd) + 1.2 * abs(f.crowd - want_crowd)) / spread
            cost -= 1.2 * f.rank
            if shots and shots[-1].clip is f.clip and len(chosen) > 1:
                cost += 1.5
            options.append((cost, f.clip.id, f, start, energy))
        _, _, f, start, energy = min(options, key=lambda o: (o[0], o[1]))
        f.used.append((start, start + dur))
        shots.append(Shot(f.clip, start, frames, a / FPS, f.crowd, energy))
        crowd_time += f.crowd * dur
        total += dur
    owner = {f.clip.path: f.clip for f in chosen}
    result = Plan(song, target, shots, bed, kind, {}, [owner[path] for path, _, _ in bed] if kind == "clips" else [])
    result.realized = measure(result, level, middle, onsets(env))
    return result


def measure(p: Plan, level: np.ndarray, middle: float, beats: np.ndarray) -> dict[str, float]:
    """The style the planned edit really has, on the same 0-1 scales (color and zoom are applied exactly)."""
    def loud(s: Shot) -> bool:
        return float(level[min(len(level) - 1, int(s.t * ENV_HZ))]) >= middle
    loud_d, quiet_d = [s.dur for s in p.shots if loud(s)], [s.dur for s in p.shots if not loud(s)]
    every = [s.dur for s in p.shots]
    total = sum(every)
    inner = [s.t for s in p.shots[1:]]
    on = sum(1 for t in inner if len(beats) and np.min(np.abs(beats - t)) <= ON_BEAT_S)
    crowd = sum(s.crowd * s.dur for s in p.shots) / total
    out = {
        "cut_rate": _ungeo(LOUD_SHOT_S, float(np.mean(loud_d or every))),
        "shot_length": _ungeo(QUIET_SHOT_S, float(np.mean(quiet_d or every))),
        "crowd": min(1.0, max(0.0, (crowd - 0.15) / 0.5)),                # 0.15 = front zones, 0.65 = stands
        "sync": on / len(inner) if inner else 0.0,
        "color": p.target["color"], "motion": p.target["motion"],
        "peaks": sum(s.energy * s.dur for s in p.shots) / total,
        "length": min(1.0, max(0.0, (total - LENGTH_S[0]) / (LENGTH_S[1] - LENGTH_S[0]))),
    }
    return {k: round(float(v), 4) for k, v in out.items()}


def facts(p: Plan) -> dict:
    """The plan in numbers: for the page, the provenance and the written edit plan. No fan details."""
    clips = {s.clip.id: s.clip for s in p.shots}
    return {"song": p.song, "length_s": round(p.length, 1), "shots": len(p.shots),
            "average_shot_s": round(p.length / len(p.shots), 2), "shortest_shot_s": round(min(s.dur for s in p.shots), 2),
            "longest_shot_s": round(max(s.dur for s in p.shots), 2), "clips": len(clips),
            "zones": sorted({c.zone for c in clips.values() if c.zone}), "sound": p.bed_kind}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def render(p: Plan, out_path: Path, files: dict[str, str] | None = None, srt: Path | None = None) -> float:
    """`files`: the video to show per clip id (Privacy Guard's copies); the sound comes from the bed."""
    if not media.ffmpeg_available():
        raise studio.RenderError("ffmpeg is not installed on the server.")
    files = files or {}
    w, h = studio.WIDTH, studio.HEIGHT
    color, motion = p.target["color"], p.target["motion"]
    eq = f"eq=contrast={1 + 0.22 * color:.3f}:saturation={0.92 + 0.5 * color:.3f}"
    inputs: list[str] = []
    filters: list[str] = []
    for i, s in enumerate(p.shots):
        inputs += ["-ss", f"{s.start:.3f}", "-t", f"{s.dur + 0.2:.3f}", "-i", files.get(s.clip.id, s.clip.path)]
        zoom = 0.16 * motion
        if zoom > 0.01:
            path = f"1+{zoom:.3f}*on/{s.frames}" if i % 2 == 0 else f"1+{zoom:.3f}*(1-on/{s.frames})"
            size = (f"scale={w * 3 // 2}:{h * 3 // 2}:force_original_aspect_ratio=increase,crop={w * 3 // 2}:{h * 3 // 2},"
                    f"fps={FPS},zoompan=z='{path}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={FPS}")
        else:
            size = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={FPS}"
        # Exactly s.frames frames (the last one is held if the clip runs out), so cuts stay on the music.
        filters.append(f"[{i}:v]{studio.picture(s.clip)}{size},setsar=1,{eq},format=yuv420p,tpad=stop_mode=clone:stop_duration=1,"
                       f"trim=end_frame={s.frames},setpts=PTS-STARTPTS[v{i}]")
    n = len(p.shots)
    for j, (path, start, seconds) in enumerate(p.bed):
        inputs += ["-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", path]
        filters.append(f"[{n + j}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,"
                       f"atrim=duration={seconds:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.03,"
                       f"afade=t=out:st={max(0.0, seconds - 0.05):.3f}:d=0.05[a{j}]")
    pieces = len(p.bed)
    if not pieces:
        inputs += ["-f", "lavfi", "-t", f"{p.length:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
        filters.append(f"[{n}:a]anull[a0]")
        pieces = 1
    filters.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vc]")
    filters.append(f"[vc]{studio.overlays(p.song, srt)}[vout]")
    fade = max(0.0, p.length - 0.6)
    filters.append("".join(f"[a{j}]" for j in range(pieces)) + f"concat=n={pieces}:v=0:a=1,"
                   f"afade=t=out:st={fade:.3f}:d=0.6[aout]")
    studio.encode(inputs, filters, p.length, p.song, out_path)
    return round(p.length, 3)


def provenance(p: Plan, edit_id: str) -> dict:
    clips = {c.id: c for c in [s.clip for s in p.shots] + p.bed_clips}
    track = p.bed_kind == "track"
    return {
        "label": studio.EDIT_LABEL, "ai_generated": True, "generator": "Afterglow Artist Studio, Style DNA (ffmpeg)",
        "edit_id": edit_id, "artist": config.SHOW["artist"], "song": p.song, "created_at": db.now_iso(),
        "segments": [{"kind": "shot", "show_start_s": round(s.clip.start_s + s.start, 2),
                      "show_end_s": round(s.clip.start_s + s.start + s.dur, 2), "angles": 1,
                      "shots": [{"clip_id": s.clip.id, "in_s": round(s.start, 3), "out_s": round(s.start + s.dur, 3)}]}
                     for s in p.shots],
        "sound": "the song's AI-generated track" if track else "the clips' own sound",
        "clips": [{"clip_id": c.id, "source": c.source, "zone": c.zone} for c in clips.values()],
        "fan_credits": "None, by design: fans get points and a personal highlight, not their name on posts.",
    }
