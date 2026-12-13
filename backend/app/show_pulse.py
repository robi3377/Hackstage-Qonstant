"""Show Pulse: what the clips say about the show, second by second.

- energy: for every second of the show, the mean energy of the clips filming it. A clip's
  energy per second blends what was measured locally (its Moment Scan signals: sound level 60%,
  motion 40%) with Moment Scan's own key-moment energies (Claude, or the simulated analysis),
  SIGNAL_WEIGHT / SCAN_WEIGHT. The sound level of the clips ("audio") is also kept on its own.
  Both come as a 9 s average (blank where nobody filmed), plus the clip count per second.
- peaks: the highest points of the smoothed energy, at least PEAK_SEPARATION_S apart, named by
  song section ("Afterglow final chorus").
- moments: every song section (config.song_sections) with its energy. The top half of the
  show's sections (HIGH_ENERGY_SHARE) are "high energy". Where nobody filmed a section, its
  energy is estimated from its song.
- coverage: zone x song, the number of useful clips (Moment Scan quality >= USEFUL_QUALITY)
  and the share of the song they film. k-anonymity (k = config.K_ANONYMITY): a zone where fewer
  than k fans contributed clips is never shown on its own; it is merged with the next smallest
  zone(s) until the merged row holds at least k fans (zone_groups). A cell's energy is hidden
  when fewer than k fans filmed it.
- gaps: a high-energy section that a zone's useful clips film for less than MIN_COVER_S
  seconds. Ranked by importance = section energy x how uncovered it is (1 = nothing filmed).
  Each gap has a focus window: the section's FOCUS_S most intense seconds, which is what its
  challenge asks fans to film (challenges.py).

Only clips that are available and whose Clip Passport allows anonymous show totals count (a
clip held for a missing parent's confirmation does not). Gaps name a zone, because a challenge
has to tell fans where to film from; they say only that a moment is missing there.

- GET /api/pulse           everything above, for the organizer dashboard
- GET /api/pulse/version   a short token that changes whenever clips or challenges change
                           (the dashboard polls it every few seconds and reloads on a change)
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field

import numpy as np
from fastapi import APIRouter
from pydantic import BaseModel, Field

from . import config, db

MIN_COVER_S = 4            # a zone "covers" a section with at least this many seconds of useful clips
USEFUL_QUALITY = 0.4       # Moment Scan quality (0-1) a clip needs to count as coverage
FOCUS_S = 20               # a gap's challenge asks for the section's most intense FOCUS_S seconds
HIGH_ENERGY_SHARE = 0.5    # this share of the show's sections (the most intense) can have gaps
SIGNAL_WEIGHT = 0.7        # a clip's energy: measured signals (sound + motion) ...
SCAN_WEIGHT = 0.3          # ... blended with Moment Scan's key-moment energies
SMOOTH_S = 9               # seconds in the smoothing window (centered)
PEAK_SEPARATION_S = 45     # two peaks are at least this far apart
MAX_PEAKS = 6
SIMULATED_SOURCES = ("simulated", "synthetic", "ai_generated", "synthetic_test")


@dataclass(frozen=True)
class PulseClip:
    """The part of a clip that Show Pulse, Brand View and the Challenge Matcher use."""

    id: str
    fan_id: int | None
    zone: str | None
    song: str | None
    start_s: float
    duration_s: float
    source: str
    energy: tuple[float, ...]
    sponsors: tuple[dict, ...] = field(default=())
    created_at: str = ""
    audio: tuple[float, ...] = field(default=())     # sound level per clip second, 0-1
    quality: float = 1.0                             # Moment Scan overall quality, 0-1

    @property
    def useful(self) -> bool:
        """Good enough to count as coverage (and to fill a gap)."""
        return self.quality >= USEFUL_QUALITY

    def show_seconds(self) -> list[tuple[int, int]]:
        """(clip second index, show second) for every clip second inside the show."""
        out = []
        for k in range(len(self.energy)):
            t = math.floor(self.start_s + k + 0.5)       # the middle of clip second k
            if 0 <= t < config.SHOW["duration_s"]:
                out.append((k, t))
        return out


def clip_energy(scan: dict) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """(energy, sound level) per clip second from a Moment Scan record.

    Energy = SIGNAL_WEIGHT x the measured energy signal + SCAN_WEIGHT x Moment Scan's key-moment
    energies, interpolated between the moments (the signal alone when there are no key moments).
    """
    signals = scan.get("signals") or {}
    base = np.array([float(e) for e in signals.get("energy") or ()], dtype=float)
    audio = tuple(float(x) for x in signals.get("loudness") or ())
    moments = sorted((float(m["t_s"]), float(m["energy"])) for m in scan.get("key_moments") or ()
                     if m.get("energy") is not None and m.get("t_s") is not None)
    if len(base) and moments:
        curve = np.interp(np.arange(len(base)) + 0.5, [t for t, _ in moments], [e for _, e in moments])
        base = np.clip(SIGNAL_WEIGHT * base + SCAN_WEIGHT * curve, 0.0, 1.0)
    return tuple(round(float(e), 4) for e in base), audio


def load_clips() -> list[PulseClip]:
    """Available clips whose Clip Passport allows anonymous show totals."""
    rows = db.query_all(
        "SELECT c.id, c.fan_id, c.zone, c.song, c.show_offset_s, c.duration_s, c.source, c.scan_json, "
        "c.quality_score, c.created_at FROM clips c JOIN passports p ON p.clip_id = c.id "
        "WHERE c.status = 'available' AND p.consent_sponsor_reporting = 1 "
        "AND c.show_offset_s IS NOT NULL AND c.scan_json IS NOT NULL ORDER BY c.show_offset_s, c.id")
    clips = []
    for r in rows:
        scan = json.loads(r["scan_json"])
        energy, audio = clip_energy(scan)
        if not energy:
            continue
        quality = r["quality_score"]
        if quality is None:
            quality = float((scan.get("quality") or {}).get("overall") or 0.0)
        clips.append(PulseClip(
            id=r["id"], fan_id=r["fan_id"], zone=r["zone"], song=r["song"], start_s=float(r["show_offset_s"]),
            duration_s=float(r["duration_s"] or len(energy)), source=r["source"], energy=energy,
            sponsors=tuple(scan.get("sponsors") or ()), created_at=r["created_at"], audio=audio,
            quality=float(quality)))
    return clips


def excluded_count() -> int:
    """Available clips left out because their Clip Passport does not allow anonymous totals."""
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM clips c LEFT JOIN passports p ON p.clip_id = c.id "
        "WHERE c.status = 'available' AND COALESCE(p.consent_sponsor_reporting, 0) = 0")
    return int(row["n"]) if row else 0


def gap_key(zone: str, song: str, section: str) -> str:
    return f"{zone}|{song}|{section}"


def moment_label(song: str, section: str) -> str:
    return f"{song} {section}"


# ---------------------------------------------------------------------------
# k-anonymity
# ---------------------------------------------------------------------------
def zone_groups(fans_by_zone: dict[str, int], k: int = config.K_ANONYMITY,
                zones: list[str] | None = None) -> list[dict]:
    """Rows for per-zone numbers: a zone with fewer than k fans is never shown on its own.

    Every zone with 1..k-1 contributing fans goes into one merged row. If that row has fewer
    than k fans, or only one zone (its numbers could be worked out by subtracting the other
    zones from the show totals), the next smallest zones join it until it has at least k fans
    and two zones. If even all zones together have fewer than k fans, everything is one row,
    marked suppressed. Zones nobody filmed from stay on their own (there is nothing to protect).
    Returns rows in zone order: {label, zones, fans, merged, suppressed}.
    """
    zones = list(config.ZONES if zones is None else zones)
    fans = {z: int(fans_by_zone.get(z, 0)) for z in zones}
    merged = [z for z in zones if 0 < fans[z] < k]
    if merged:
        rest = sorted((z for z in zones if z not in merged and fans[z] > 0), key=lambda z: (fans[z], zones.index(z)))
        while (sum(fans[z] for z in merged) < k or len(merged) < 2) and rest:
            merged.append(rest.pop(0))
        if sum(fans[z] for z in merged) < k:          # not enough fans anywhere: one row for the whole venue
            merged = list(zones)
    merged = sorted(merged, key=zones.index)
    suppressed = bool(merged) and sum(fans[z] for z in merged) < k
    rows: list[dict] = []
    for z in zones:
        if z not in merged:
            rows.append({"label": z, "zones": [z], "fans": fans[z], "merged": False, "suppressed": False})
        elif z == merged[0]:
            rows.append({"label": "All zones" if len(merged) == len(zones) else " + ".join(merged), "zones": merged,
                         "fans": None if suppressed else sum(fans[x] for x in merged),
                         "merged": len(merged) > 1, "suppressed": suppressed})
    return rows


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------
def _smooth(sums: np.ndarray, counts: np.ndarray, window: int = SMOOTH_S) -> np.ndarray:
    """Clip-weighted moving average; NaN at seconds nobody filmed (the line breaks at gaps)."""
    kernel = np.ones(window)
    s = np.convolve(sums, kernel, mode="same")
    c = np.convolve(counts, kernel, mode="same")
    out = np.full(len(sums), np.nan)
    ok = (c > 0) & (counts > 0)
    out[ok] = s[ok] / c[ok]
    return out


def _r(x: float | None, digits: int = 3) -> float | None:
    return None if x is None or not math.isfinite(x) else round(float(x), digits)


def _peaks(smooth: np.ndarray, counts: np.ndarray) -> list[int]:
    duration = len(smooth)
    candidates = []
    for t in range(duration):
        v = smooth[t]
        if not math.isfinite(v):
            continue
        lo, hi = max(0, t - 20), min(duration, t + 21)
        if v >= np.nanmax(smooth[lo:hi]) - 1e-9 and counts[t] > 0:
            candidates.append(t)
    chosen: list[int] = []
    for t in sorted(candidates, key=lambda x: -smooth[x]):
        if all(abs(t - o) >= PEAK_SEPARATION_S for o in chosen):
            chosen.append(t)
        if len(chosen) >= MAX_PEAKS:
            break
    return sorted(chosen)


def focus_window(smooth: np.ndarray, start: int, end: int, width: int = FOCUS_S) -> tuple[int, int]:
    """The `width` seconds of [start, end) with the highest smoothed energy (the middle when unknown)."""
    width = max(1, min(width, end - start))
    seg = smooth[start:end]
    if not np.isfinite(seg).any():
        a = start + (end - start - width) // 2
        return a, a + width
    best, best_a = -1.0, start
    for a in range(start, end - width + 1):
        w = smooth[a:a + width]
        if np.isfinite(w).any():
            m = float(np.nanmean(w)) * (np.isfinite(w).sum() / width) ** 0.25   # prefer windows we know more about
            if m > best:
                best, best_a = m, a
    return best_a, best_a + width


def _seconds_covered(per_second: np.ndarray, a: int, b: int) -> int:
    return int((per_second[a:b] > 0).sum())


# ---------------------------------------------------------------------------
# Show Pulse
# ---------------------------------------------------------------------------
def compute(clips: list[PulseClip] | None = None) -> dict:
    """Show Pulse from a list of clips (default: every clip that may count)."""
    clips = load_clips() if clips is None else clips
    duration = config.SHOW["duration_s"]
    zones = config.ZONES
    k = config.K_ANONYMITY
    sums, counts = np.zeros(duration), np.zeros(duration)
    audio_sums, audio_counts = np.zeros(duration), np.zeros(duration)
    zone_sums = {z: np.zeros(duration) for z in zones}
    zone_counts = {z: np.zeros(duration) for z in zones}
    zone_useful = {z: np.zeros(duration) for z in zones}          # useful clips filming each second, per zone
    clip_seconds: dict[str, list[int]] = {}
    for c in clips:
        secs = c.show_seconds()
        clip_seconds[c.id] = [t for _, t in secs]
        for kk, t in secs:
            sums[t] += c.energy[kk]
            counts[t] += 1
            if kk < len(c.audio):
                audio_sums[t] += c.audio[kk]
                audio_counts[t] += 1
            if c.zone in zone_counts:
                zone_counts[c.zone][t] += 1
                zone_sums[c.zone][t] += c.energy[kk]
                if c.useful:
                    zone_useful[c.zone][t] += 1
    in_show = [c for c in clips if clip_seconds.get(c.id)]

    energy = np.full(duration, np.nan)
    has = counts > 0
    energy[has] = sums[has] / counts[has]
    smooth = _smooth(sums, counts)
    audio = _smooth(audio_sums, audio_counts)
    overall_mean = float(np.nanmean(smooth)) if np.isfinite(smooth).any() else None

    def window_energy(a: int, b: int) -> float | None:
        seg = smooth[a:b]
        return float(np.nanmean(seg)) if np.isfinite(seg).any() else None

    def films(c: PulseClip, a: int, b: int) -> bool:
        return any(a <= t < b for t in clip_seconds.get(c.id, ()))

    # --- songs -------------------------------------------------------------------
    songs = []
    for s in config.SETLIST:
        a, b = s["start_s"], s["end_s"]
        in_song = [c for c in in_show if films(c, a, b)]
        seg = smooth[a:b]
        songs.append({
            "song": s["title"], "start_s": a, "end_s": b, "encore": s["encore"], "clips": len(in_song),
            "useful_clips": sum(1 for c in in_song if c.useful),
            "mean_energy": _r(window_energy(a, b)),
            "peak_energy": _r(float(np.nanmax(seg)) if np.isfinite(seg).any() else None),
            "covered_share": _r(float((counts[a:b] > 0).mean())),
        })
    song_energy = {s["song"]: s["mean_energy"] for s in songs}

    # --- moments: song sections, the top half by energy are "high energy" ---------
    moments = []
    for sec in config.song_sections():
        a, b = sec["start_s"], sec["end_s"]
        e = window_energy(a, b)
        estimated = e is None
        if estimated:
            e = song_energy.get(sec["song"]) or overall_mean
        fa, fb = focus_window(smooth, a, b)
        moments.append({
            "song": sec["song"], "section": sec["section"], "kind": sec["kind"], "index": sec["index"],
            "label": moment_label(sec["song"], sec["section"]), "start_s": a, "end_s": b, "encore": sec["encore"],
            "focus_start_s": fa, "focus_end_s": fb, "energy": _r(e), "energy_estimated": estimated,
            "clips": sum(1 for c in in_show if films(c, a, b)),
            "useful_clips": sum(1 for c in in_show if c.useful and films(c, a, b)),
            "high": False,
        })
    known = [m["energy"] for m in moments if m["energy"] is not None and not m["energy_estimated"]]
    threshold = float(np.quantile(known, 1.0 - HIGH_ENERGY_SHARE)) if known else None
    for m in moments:
        m["high"] = threshold is not None and m["energy"] is not None and m["energy"] >= threshold - 1e-9

    # --- coverage: zone x song, small zones merged (k-anonymity) -------------------
    fans_by_zone = {z: len({c.fan_id for c in in_show if c.zone == z and c.fan_id is not None}) for z in zones}
    groups = zone_groups(fans_by_zone, k)
    coverage = []
    for g in groups:
        members = set(g["zones"])
        for s in config.SETLIST:
            a, b = s["start_s"], s["end_s"]
            cell = [c for c in in_show if c.zone in members and films(c, a, b)]
            useful_any = sum((zone_useful[z][a:b] for z in members), np.zeros(b - a))
            n_sum = sum(zone_counts[z][a:b].sum() for z in members)
            e_sum = sum(zone_sums[z][a:b].sum() for z in members)
            cell_fans = len({c.fan_id for c in cell if c.fan_id is not None})
            hidden = cell_fans < k
            coverage.append({
                "zone": g["label"], "zones": g["zones"], "merged": g["merged"], "song": s["title"],
                "clips": len(cell), "useful_clips": sum(1 for c in cell if c.useful),
                "covered_s": int((useful_any > 0).sum()), "covered_share": _r(float((useful_any > 0).mean())),
                "mean_energy": None if hidden or n_sum == 0 else _r(float(e_sum / n_sum)), "energy_hidden": hidden,
            })

    # --- gaps: high-energy sections a zone barely filmed ---------------------------
    gaps = []
    for m in moments:
        if not m["high"]:
            continue
        a, b = m["start_s"], m["end_s"]
        for z in zones:
            covered = _seconds_covered(zone_useful[z], a, b)
            if covered >= MIN_COVER_S:
                continue
            deficit = 1.0 - covered / MIN_COVER_S
            gaps.append({
                "key": gap_key(z, m["song"], m["section"]), "zone": z, "song": m["song"], "section": m["section"],
                "kind": m["kind"], "section_index": m["index"], "start_s": a, "end_s": b,
                "focus_start_s": m["focus_start_s"], "focus_end_s": m["focus_end_s"], "covered_s": covered,
                "energy": m["energy"], "energy_estimated": m["energy_estimated"], "deficit": round(deficit, 3),
                "score": round(min(1.0, max(0.0, (m["energy"] or 0.0) * deficit)), 3), "label": m["label"],
            })
    gaps.sort(key=lambda g: (-g["score"], g["start_s"], zones.index(g["zone"])))
    for i, g in enumerate(gaps, 1):
        g["rank"] = i

    # --- peaks ------------------------------------------------------------------
    peaks = []
    for t in _peaks(smooth, counts):
        near = [c for c in clips if any(abs(t - x) <= 5 for x in clip_seconds.get(c.id, ()))]
        sec = config.section_at(t)
        song = config.song_at(t)
        peaks.append({
            "t_s": t, "song": song["title"] if song else None,
            "section": sec["section"] if sec else None,
            "label": moment_label(sec["song"], sec["section"]) if sec else "outside the setlist",
            "energy": _r(smooth[t]), "clips": len(near),
            "zones": sorted({c.zone for c in near if c.zone}, key=zones.index),
        })

    by_source: dict[str, int] = {}
    for c in clips:
        by_source[c.source] = by_source.get(c.source, 0) + 1
    return {
        "duration_s": duration,
        "k_anonymity": k,
        "min_cover_s": MIN_COVER_S,
        "useful_quality": USEFUL_QUALITY,
        "focus_s": FOCUS_S,
        "high_energy_threshold": _r(threshold),
        "seconds": {
            "energy": [_r(v) for v in energy],
            "smooth": [_r(v) for v in smooth],
            "audio": [_r(v) for v in audio],
            "clips": [int(v) for v in counts],
        },
        "peaks": peaks,
        "songs": songs,
        "moments": moments,
        "zone_groups": groups,
        "coverage": coverage,
        "gaps": gaps,
        "totals": {
            "clips": len(in_show),
            "useful_clips": sum(1 for c in in_show if c.useful),
            "outside_show": len(clips) - len(in_show),
            "by_source": by_source,
            "simulated_clips": sum(by_source.get(s, 0) for s in SIMULATED_SOURCES),
            "excluded_by_passport": excluded_count(),
            "covered_share": _r(float(has.mean())),
            "mean_energy": _r(overall_mean),
            "gaps": len(gaps),
            "high_moments": sum(1 for m in moments if m["high"]),
            "merged_zones": sum(len(g["zones"]) for g in groups if g["merged"] or g["suppressed"]),
        },
    }


def covered_seconds(clip: PulseClip, zone: str, start_s: float, end_s: float) -> int:
    """Seconds of [start_s, end_s) that `clip` films from `zone` (0 for another zone)."""
    if clip.zone != zone:
        return 0
    return sum(1 for _, t in clip.show_seconds() if start_s <= t < end_s)


def data_version() -> str:
    """Changes whenever a clip, a challenge or a challenge event changes (cheap: a few aggregates)."""
    row = db.query_one(
        "SELECT (SELECT COUNT(*) FROM clips WHERE status = 'available') AS a, "
        "(SELECT MAX(updated_at) FROM clips) AS b, (SELECT COALESCE(MAX(id), 0) FROM challenge_events) AS c, "
        "(SELECT COUNT(*) FROM challenges WHERE status = 'active') AS d, (SELECT MAX(updated_at) FROM challenges) AS e, "
        "(SELECT COALESCE(MAX(id), 0) FROM challenges) AS g, (SELECT COALESCE(MAX(id), 0) FROM points) AS f, "
        "(SELECT COUNT(*) FROM clip_viewpoints) AS h, (SELECT MAX(computed_at) FROM clip_viewpoints) AS i")
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class PulseSeconds(BaseModel):
    energy: list[float | None] = Field(description="Mean clip energy per show second (null: nobody filmed).")
    smooth: list[float | None] = Field(description=f"Energy averaged over {SMOOTH_S} s, weighted by clip count "
                                                   "(null where nobody filmed).")
    audio: list[float | None] = Field(description=f"Sound level of the clips (0-1), averaged over {SMOOTH_S} s.")
    clips: list[int] = Field(description="Clips covering each show second.")


class PulsePeak(BaseModel):
    t_s: int
    song: str | None
    section: str | None
    label: str
    energy: float | None
    clips: int
    zones: list[str]


class PulseSong(BaseModel):
    song: str
    start_s: int
    end_s: int
    encore: bool
    clips: int
    useful_clips: int
    mean_energy: float | None
    peak_energy: float | None
    covered_share: float | None


class PulseMoment(BaseModel):
    song: str
    section: str
    kind: str = Field(description="intro, verse, chorus, bridge or outro.")
    index: int
    label: str
    start_s: int
    end_s: int
    encore: bool
    focus_start_s: int = Field(description=f"The section's {FOCUS_S} most intense seconds start here.")
    focus_end_s: int
    energy: float | None
    energy_estimated: bool = Field(description="Nobody filmed this section: its energy is the song's.")
    clips: int
    useful_clips: int
    high: bool = Field(description="Among the top half of the show's sections by energy: can have gaps.")


class PulseZoneGroup(BaseModel):
    label: str
    zones: list[str]
    fans: int | None = Field(description="Fans who contributed clips (null when suppressed).")
    merged: bool = Field(description="Zones merged because one had fewer than k fans (k-anonymity).")
    suppressed: bool = Field(description="Fewer than k fans in all zones together.")


class PulseCoverage(BaseModel):
    zone: str = Field(description="The row: a zone, or merged zones such as 'Back-Left + Back-Right'.")
    zones: list[str]
    merged: bool
    song: str
    clips: int
    useful_clips: int = Field(description=f"Clips with Moment Scan quality >= {USEFUL_QUALITY}.")
    covered_s: int = Field(description="Seconds of the song filmed by useful clips from these zones.")
    covered_share: float | None
    mean_energy: float | None = Field(description="Hidden (null) when fewer than k fans filmed it: k-anonymity.")
    energy_hidden: bool


class PulseGap(BaseModel):
    key: str
    rank: int
    zone: str
    song: str
    section: str
    kind: str
    section_index: int
    start_s: int
    end_s: int
    focus_start_s: int
    focus_end_s: int
    covered_s: int = Field(description="Seconds of the section that useful clips from the zone film.")
    energy: float | None
    energy_estimated: bool
    deficit: float = Field(description="How uncovered: 1 = nothing filmed, 0.25 = 3 of the 4 seconds needed.")
    score: float = Field(description="Importance = section energy x deficit, 0-1.")
    label: str


class PulseTotals(BaseModel):
    clips: int
    useful_clips: int
    outside_show: int
    by_source: dict[str, int]
    simulated_clips: int
    excluded_by_passport: int
    covered_share: float | None
    mean_energy: float | None
    gaps: int
    high_moments: int
    merged_zones: int


class PulseOut(BaseModel):
    duration_s: int
    k_anonymity: int
    min_cover_s: int
    useful_quality: float
    focus_s: int
    high_energy_threshold: float | None
    seconds: PulseSeconds
    peaks: list[PulsePeak]
    songs: list[PulseSong]
    moments: list[PulseMoment]
    zone_groups: list[PulseZoneGroup]
    coverage: list[PulseCoverage]
    gaps: list[PulseGap]
    totals: PulseTotals


class VersionOut(BaseModel):
    version: str


router = APIRouter(tags=["show pulse"])


@router.get("/api/pulse", response_model=PulseOut)
def get_pulse() -> dict:
    """Per-second energy, peaks, moments, coverage per zone x song (k=5) and ranked gaps (organizer)."""
    return compute()


@router.get("/api/pulse/version", response_model=VersionOut)
def get_version() -> VersionOut:
    """A token that changes when clips or challenges change: poll it, reload /api/pulse when it does."""
    return VersionOut(version=data_version())
