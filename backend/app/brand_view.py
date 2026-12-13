"""Brand View: what each sponsor got from the fans' clips, raw and coverage-adjusted.

For every second a sponsor is visible in a clip (from its Moment Scan record):

    raw exposure = seconds x size weight x position weight x peak factor

- size: small 0.5, medium 1.0, large 1.5 (from the share of the frame the logo covers);
- position on the 3x3 grid: center 1.0, the middle of an edge 0.8, a corner 0.6;
- peak factor: 1 + the show's energy at that second (Show Pulse, 0-1), so a logo seen
  during a peak counts up to twice as much.

    adjusted exposure = raw exposure of each zone and moment / clips filmed there

A moment is a song section (config.song_sections). The divisor counts every clip filmed from that
zone during that moment, with or without the logo. So the adjusted number is what an average clip
gave the sponsor there, added up over the show: a spot filmed by 50 fans does not look 25 times more
valuable than one filmed by 2. Adjusted exposure is shown as "adjusted points".

Placement suggestions: intense moments a zone filmed well where the sponsor was never in view, with
the adjusted points it would have gained if it had been in view the way it usually is.

Who may see what
- Only clips whose Clip Passport allows anonymous show totals count.
- k-anonymity (k = config.K_ANONYMITY): per-zone numbers are hidden and merged for zones where fewer
  than k fans filmed (with a partner zone, show_pulse.zone_groups, so subtracting the other rows does
  not give them away) and where a sponsor has fewer than k clips.
- Thumbnails come only from licensable clips: "Artist may license" is the one Passport choice that
  mentions sponsors. Clips with a face in the foreground stay out.

- GET /api/brand                          every sponsor's exposure, timeline, top clips, suggestions
- GET /api/brand/clips/{clip_id}/thumb    a frame of a licensable clip with the sponsor's logo in view
"""

from __future__ import annotations

import math

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db, show_pulse

SIZE_WEIGHTS = {"small": 0.5, "medium": 1.0, "large": 1.5}
POSITION_WEIGHTS = {
    "center": 1.0,
    "top-center": 0.8, "middle-left": 0.8, "middle-right": 0.8, "bottom-center": 0.8,
    "top-left": 0.6, "top-right": 0.6, "bottom-left": 0.6, "bottom-right": 0.6,
}
TIMELINE_BIN_S = 20          # the timeline chart adds up exposure over this many seconds
TOP_CLIPS = 3
MAX_SUGGESTIONS = 3
GOOD_COVERAGE_CLIPS = 3      # a suggestion needs at least this many clips that missed the logo
TYPICAL_MIN_CLIPS = 3        # the sponsor's usual look from a zone needs this many clips, else the whole show's
NOTE = ("Raw exposure adds up every clip. Adjusted exposure divides each zone and moment by the number of clips "
        "filmed there, so a crowded spot does not count more than a quiet one.")


# ---------------------------------------------------------------------------
# The formulas
# ---------------------------------------------------------------------------
def size_of(sighting: dict) -> str:
    size = sighting.get("size")
    if size in SIZE_WEIGHTS:
        return size
    area = float(sighting.get("area_pct") or 0.0)
    return "small" if area < 2 else "medium" if area < 8 else "large"


def raw_exposure(seconds: float, size: str, position: str, energy: float) -> float:
    """seconds x size x position x (1 + energy)."""
    return seconds * SIZE_WEIGHTS[size] * POSITION_WEIGHTS.get(position, 0.6) * (1.0 + energy)


def adjusted_exposure(raw: float, clips_there: int) -> float:
    """Raw exposure of one zone and moment, divided by the clips filmed there (0 where nobody filmed)."""
    return raw / clips_there if clips_there > 0 else 0.0


def section_index() -> list[int]:
    """For every show second, the index of its song section in config.song_sections()."""
    index = [-1] * config.SHOW["duration_s"]
    for i, sec in enumerate(config.song_sections()):
        for t in range(sec["start_s"], min(sec["end_s"], len(index))):
            index[t] = i
    return index


def clips_per_moment(clips: list[show_pulse.PulseClip], sections: list[int] | None = None) -> dict[tuple, int]:
    """The coverage divisor: (zone, section index) -> how many clips were filmed there."""
    sections = section_index() if sections is None else sections
    counts: dict[tuple, int] = {}
    for c in clips:
        for i in {sections[t] for _, t in c.show_seconds()}:
            counts[(c.zone, i)] = counts.get((c.zone, i), 0) + 1
    return counts


def short_name(sponsor: str) -> str:
    """'Zentrix Energy' -> 'Zentrix', for sentences."""
    return sponsor.split(" ")[0]


# ---------------------------------------------------------------------------
# Brand View
# ---------------------------------------------------------------------------
def _bucket() -> dict:
    return {"seconds": 0.0, "look": 0.0, "exposure": 0.0, "adjusted": 0.0, "clips": set()}


def _add(bucket: dict, seen: float, look: float, raw: float, adjusted: float, clip_id: str) -> None:
    """look = seconds x size x position, before the peak factor (what placement suggestions build on)."""
    bucket["seconds"] += seen
    bucket["look"] += look
    bucket["exposure"] += raw
    bucket["adjusted"] += adjusted
    bucket["clips"].add(clip_id)


def _out(name: str, key: str, b: dict) -> dict:
    return {key: name, "seconds": round(b["seconds"], 1), "exposure": round(b["exposure"], 1),
            "adjusted": round(b["adjusted"], 1), "clips": len(b["clips"])}


def compute(clips: list[show_pulse.PulseClip] | None = None, pulse: dict | None = None) -> dict:
    clips = show_pulse.load_clips() if clips is None else clips
    pulse = show_pulse.compute(clips) if pulse is None else pulse
    smooth = pulse["seconds"]["smooth"]
    fallback_energy = pulse["totals"]["mean_energy"] or 0.5
    duration = config.SHOW["duration_s"]
    k = config.K_ANONYMITY
    sections = section_index()
    clips_there = clips_per_moment(clips, sections)
    bins = math.ceil(duration / TIMELINE_BIN_S)

    stats = {s["name"]: {"total": _bucket(), "song": {}, "zone": {}, "position": {}, "size": {}, "cell": {},
                         "clip": {}, "timeline": [0.0] * bins}
             for s in config.SPONSORS}
    for c in clips:
        for sighting in c.sponsors:
            name = sighting.get("sponsor")
            if name not in stats:
                continue
            st = stats[name]
            size = size_of(sighting)
            position = sighting.get("position") or "center"
            for r in sighting.get("time_ranges") or ():
                a, b = float(r["start_s"]), float(r["end_s"])
                for kk in range(max(0, math.floor(a)), math.ceil(b)):
                    seen = min(b, kk + 1) - max(a, kk)       # share of clip second kk with the logo in view
                    t = math.floor(c.start_s + kk + 0.5)
                    if seen <= 0 or not 0 <= t < duration:
                        continue
                    e = smooth[t] if smooth[t] is not None else fallback_energy
                    raw = raw_exposure(seen, size, position, e)
                    look = raw_exposure(seen, size, position, 0.0)
                    cell = (c.zone, sections[t])
                    adjusted = adjusted_exposure(raw, max(1, clips_there.get(cell, 0)))
                    song = (config.song_at(t) or {}).get("title") or "Outside the setlist"
                    for group, key in (("song", song), ("zone", c.zone or "Unknown"), ("position", position),
                                       ("size", size), ("cell", cell), ("clip", c.id)):
                        _add(st[group].setdefault(key, _bucket()), seen, look, raw, adjusted, c.id)
                    st["timeline"][t // TIMELINE_BIN_S] += adjusted
                    _add(st["total"], seen, look, raw, adjusted, c.id)

    private_zones = {z for g in pulse["zone_groups"] if g["merged"] or g["suppressed"] for z in g["zones"]}
    raw_total = sum(st["total"]["exposure"] for st in stats.values()) or 1.0
    adjusted_total = sum(st["total"]["adjusted"] for st in stats.values()) or 1.0
    song_order = [s["title"] for s in config.SETLIST]
    sponsors = []
    for s in config.SPONSORS:
        st = stats[s["name"]]
        by_song = [_out(song, "song", st["song"].get(song, _bucket())) for song in song_order]
        by_zone, hidden = [], _bucket()
        for zone in config.ZONES:
            b = st["zone"].get(zone, _bucket())
            if b["clips"] and (zone in private_zones or len(b["clips"]) < k):   # too few fans or clips for one row
                for field in ("seconds", "exposure", "adjusted"):
                    hidden[field] += b[field]
                hidden["clips"] |= b["clips"]
                by_zone.append({"zone": zone, "seconds": None, "exposure": None, "adjusted": None, "clips": None,
                                "hidden": True})
            else:
                by_zone.append({**_out(zone, "zone", b), "hidden": False})
        best = max(by_song, key=lambda x: x["adjusted"]) if by_song else None
        sponsors.append({
            "id": s["id"], "sponsor": s["name"], "short": short_name(s["name"]), "color": s["color"],
            "seconds": round(st["total"]["seconds"], 1), "exposure": round(st["total"]["exposure"], 1),
            "adjusted": round(st["total"]["adjusted"], 1),
            "clips": len(st["total"]["clips"]), "share": round(st["total"]["exposure"] / raw_total, 3),
            "adjusted_share": round(st["total"]["adjusted"] / adjusted_total, 3),
            "best_song": best["song"] if best and best["adjusted"] > 0 else None,
            "by_song": by_song, "by_zone": by_zone,
            "hidden_zones": _out("hidden", "zone", hidden) if hidden["clips"] else None,
            "by_position": {p: round(b["seconds"], 1) for p, b in st["position"].items()},
            "by_size": {z: round(b["seconds"], 1) for z, b in st["size"].items()},
            "timeline": [round(v, 2) for v in st["timeline"]],
            "suggestions": placement_suggestions(s["name"], st["clip"], set(st["cell"]), clips, pulse, sections, private_zones),
            "top_clips": [],
        })
    return {
        "adjusted_for_coverage": True,
        "note": NOTE,
        "k_anonymity": k,
        "weights": {"size": SIZE_WEIGHTS, "position": POSITION_WEIGHTS,
                    "peak": "1 + show energy at that second (0-1)",
                    "coverage": "divided by the clips filmed from that zone during that song section"},
        "clips_counted": len(clips),
        "simulated_clips": sum(1 for c in clips if c.source in show_pulse.SIMULATED_SOURCES),
        "timeline_bin_s": TIMELINE_BIN_S,
        "sponsors": sponsors,
    }


# ---------------------------------------------------------------------------
# Placement suggestions
# ---------------------------------------------------------------------------
def _usual_look(seen: dict[str, dict], clips: list[show_pulse.PulseClip], zone: str | None) -> float | None:
    """Size x position x share of the clip in view, averaged over the clips from `zone` that show the sponsor.

    With fewer than TYPICAL_MIN_CLIPS of them, the average over every clip that shows it. None if none does.
    """
    looks = [(c.zone, seen[c.id]["look"] / len(c.show_seconds())) for c in clips if c.id in seen and c.show_seconds()]
    here = [v for z, v in looks if z == zone]
    values = here if len(here) >= TYPICAL_MIN_CLIPS else [v for _, v in looks]
    return sum(values) / len(values) if values else None


def placement_suggestions(name: str, seen: dict[str, dict], seen_cells: set[tuple], clips: list[show_pulse.PulseClip],
                          pulse: dict, sections: list[int], private_zones: set[str]) -> list[dict]:
    """Where the banner should have been in view: intense moments a zone filmed well without showing it.

    seen: clip id -> the sponsor's bucket. seen_cells: the (zone, section index) cells where it was in view.
    A moment counts when it is one of the show's high-energy sections and the zone's useful clips cover it
    (it is not a Show Pulse gap). Gained points per moment = the average clip's seconds there x the sponsor's
    usual look from that zone x (1 + the moment's energy): already per clip, so already coverage-adjusted.
    It is the most the sponsor could have gained there: it assumes every one of those clips shows the banner.
    Moments of one song from one zone make one suggestion. A zone under k fans is named without a clip count.
    """
    filmed: dict[tuple, dict[str, int]] = {}          # (zone, section) -> clip id -> seconds filmed there
    for c in clips:
        for _, t in c.show_seconds():
            cell = filmed.setdefault((c.zone, sections[t]), {})
            cell[c.id] = cell.get(c.id, 0) + 1
    index = {(s["song"], s["section"]): i for i, s in enumerate(config.song_sections())}
    gaps = {(g["zone"], g["song"], g["section"]) for g in pulse["gaps"]}
    groups: dict[tuple, dict] = {}
    for m in pulse["moments"]:
        i = index[(m["song"], m["section"])]
        for zone in config.ZONES:
            cell = filmed.get((zone, i))
            if not m["high"] or not cell or (zone, i) in seen_cells or (zone, m["song"], m["section"]) in gaps:
                continue
            look = _usual_look(seen, clips, zone)
            if look is None:                          # never in view anywhere: nothing to estimate from
                return []
            gain = sum(cell.values()) / len(cell) * look * (1.0 + (m["energy"] or 0.0))
            g = groups.setdefault((zone, m["song"]), {"gain": 0.0, "clips": set(), "sections": []})
            g["gain"] += gain
            g["clips"] |= set(cell)
            g["sections"].append(m["section"])
    out = []
    for (zone, song), g in sorted(groups.items(), key=lambda kv: -kv[1]["gain"]):
        if len(g["clips"]) < GOOD_COVERAGE_CLIPS or round(g["gain"]) < 1:
            continue
        private = zone in private_zones
        n = len(g["clips"])
        named = g["sections"][:3]
        more = len(g["sections"]) - len(named)
        moments = _and(named + [f"{more} more"] if more else named)
        who = f"Clips from {zone}" if private else f"{n} clips from {zone}"
        out.append({
            "zone": zone, "song": song, "sections": g["sections"], "clips": None if private else n,
            "gain": round(g["gain"], 1),
            "sentence": f"{who} filmed the intense parts of {song} ({moments}) and none shows {short_name(name)}: "
                        f"a banner in their view would have added up to about {g['gain']:.0f} adjusted points.",
        })
        if len(out) >= MAX_SUGGESTIONS:
            break
    return out


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


# ---------------------------------------------------------------------------
# Top clips (real video frames, licensable clips only)
# ---------------------------------------------------------------------------
def _licensable_rows(clip_ids: list[str]) -> dict[str, dict]:
    """Clips with a video that a sponsor may be shown: the Clip Passport allows licensing, no foreground face."""
    if not clip_ids:
        return {}
    marks = ", ".join("?" for _ in clip_ids)
    rows = db.query_all(
        "SELECT c.id, c.source, c.zone, c.song, c.show_offset_s, c.duration_s, c.scan_json FROM clips c "
        "JOIN passports p ON p.clip_id = c.id WHERE c.status = 'available' AND p.licensable = 1 "
        f"AND p.consent_sponsor_reporting = 1 AND c.source != 'simulated' AND c.file_path != '' AND c.id IN ({marks})"
        + db.no_test_clip("c"),
        clip_ids)
    out = {}
    for r in rows:
        r["scan"] = db.loads(r.pop("scan_json"), {}) or {}
        if not (r["scan"].get("faces") or {}).get("foreground_faces"):
            out[r["id"]] = r
    return out


def _sighting_frame(row: dict, sponsor: str):
    """The stored frame nearest the middle of the sponsor's longest time in view (None if there is none)."""
    ranges = [r for s in row["scan"].get("sponsors") or () if s.get("sponsor") == sponsor for r in s["time_ranges"]]
    if not ranges:
        return None
    best = max(ranges, key=lambda r: r["end_s"] - r["start_s"])
    middle = (best["start_s"] + best["end_s"]) / 2
    for f in sorted(row["scan"].get("frames") or (), key=lambda f: abs(f["t_s"] - middle)):
        path = config.settings.frames_dir / row["id"] / f"frame_{int(f['index']):02d}.jpg"
        if path.is_file():
            return path
    return None


def top_clips(sponsor_id: str, name: str, clips: list[show_pulse.PulseClip], pulse: dict) -> list[dict]:
    """The sponsor's best clips by raw exposure, among those a sponsor may be shown."""
    smooth = pulse["seconds"]["smooth"]
    fallback = pulse["totals"]["mean_energy"] or 0.5
    scored = []
    for c in clips:
        total = seconds = 0.0
        for s in c.sponsors:
            if s.get("sponsor") != name:
                continue
            for r in s.get("time_ranges") or ():
                for kk in range(max(0, math.floor(r["start_s"])), math.ceil(r["end_s"])):
                    seen = min(r["end_s"], kk + 1) - max(r["start_s"], kk)
                    t = math.floor(c.start_s + kk + 0.5)
                    if seen > 0 and 0 <= t < len(smooth):
                        e = smooth[t] if smooth[t] is not None else fallback
                        total += raw_exposure(seen, size_of(s), s.get("position") or "center", e)
                        seconds += seen
        if total > 0:
            scored.append((total, seconds, c))
    rows = _licensable_rows([c.id for _, _, c in scored])
    out = []
    for total, seconds, c in sorted(scored, key=lambda x: (-x[0], x[2].id)):
        row = rows.get(c.id)
        if row is None or _sighting_frame(row, name) is None:
            continue
        sec = config.section_at(c.start_s + c.duration_s / 2)
        out.append({"clip_id": c.id, "song": c.song, "section": sec["section"] if sec else None,
                    "start_s": round(c.start_s, 1), "source": c.source, "seconds": round(seconds, 1),
                    "exposure": round(total, 1),
                    "thumb_url": f"/api/brand/clips/{c.id}/thumb?sponsor={sponsor_id}"})
        if len(out) >= TOP_CLIPS:
            break
    return out


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class ExposureRow(BaseModel):
    seconds: float | None
    exposure: float | None = Field(description="Raw exposure.")
    adjusted: float | None = Field(description="Coverage-adjusted points.")
    clips: int | None


class SongExposure(ExposureRow):
    song: str


class ZoneExposure(ExposureRow):
    zone: str
    hidden: bool = Field(description=f"True under k-anonymity (fewer than {config.K_ANONYMITY} fans there, its partner "
                                     f"zone, or fewer than {config.K_ANONYMITY} clips): the values are left out.")


class HiddenZones(ExposureRow):
    zone: str


class TopClip(BaseModel):
    clip_id: str
    song: str | None
    section: str | None
    start_s: float
    source: str
    seconds: float
    exposure: float
    thumb_url: str


class PlacementSuggestion(BaseModel):
    zone: str
    song: str
    sections: list[str]
    clips: int | None = Field(description="Null when fewer than k fans filmed from the zone.")
    gain: float = Field(description="Estimated adjusted points.")
    sentence: str


class SponsorExposure(BaseModel):
    id: str
    sponsor: str
    short: str
    color: str
    seconds: float = Field(description="Seconds the logo is in view, summed over clips.")
    exposure: float = Field(description="Raw: seconds x size x position x peak, summed.")
    adjusted: float = Field(description="Adjusted points: raw exposure of each zone and moment / clips filmed there.")
    clips: int
    share: float = Field(description="Share of all sponsors' raw exposure.")
    adjusted_share: float = Field(description="Share of all sponsors' adjusted points.")
    best_song: str | None = Field(description="The song with the most adjusted points.")
    by_song: list[SongExposure]
    by_zone: list[ZoneExposure]
    hidden_zones: HiddenZones | None = Field(description="The hidden zones, merged.")
    by_position: dict[str, float]
    by_size: dict[str, float]
    timeline: list[float] = Field(description=f"Adjusted points per {TIMELINE_BIN_S} s of the show.")
    suggestions: list[PlacementSuggestion]
    top_clips: list[TopClip] = Field(description="Licensable clips only (Clip Passport).")


class BrandOut(BaseModel):
    adjusted_for_coverage: bool
    note: str
    k_anonymity: int
    weights: dict
    clips_counted: int
    simulated_clips: int
    timeline_bin_s: int
    sponsors: list[SponsorExposure]


router = APIRouter(tags=["brand view"])


@router.get("/api/brand", response_model=BrandOut)
def get_brand() -> dict:
    """Raw and coverage-adjusted exposure per sponsor, by song, zone and time (sponsor dashboard and report)."""
    clips = show_pulse.load_clips()
    pulse = show_pulse.compute(clips)
    out = compute(clips, pulse)
    for s in out["sponsors"]:
        s["top_clips"] = top_clips(s["id"], s["sponsor"], clips, pulse)
    return out


@router.get("/api/brand/clips/{clip_id}/thumb", response_class=FileResponse)
def clip_thumb(clip_id: str, sponsor: str = Query(description="Sponsor id, e.g. zentrix")) -> FileResponse:
    """A frame with the sponsor's logo in view, from a clip whose Clip Passport allows licensing."""
    name = next((s["name"] for s in config.SPONSORS if s["id"] == sponsor), None)
    row = _licensable_rows([clip_id]).get(clip_id)
    path = _sighting_frame(row, name) if row and name else None
    if path is None:
        raise HTTPException(404, "No frame a sponsor may be shown for that clip.")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})
