"""Venue Plan: the venue from above, where each clip was filmed from, and what the cameras pointed at.

A simplified 2D model (venue_layout.json, meters). It is honest about what it knows: clip counts, Moment
Scan's banner sightings and Brand View's exposure are measured; every position, every modelled hit and every
number for a banner that was moved is an estimate.

1. Viewpoint of a clip (locate)
   - The zone is known. The spot and the heading are estimated.
   - triangulated: every sponsor banner Moment Scan saw gives a bearing, because
     banner bearing = heading + (x in the frame - 0.5) x field of view. A grid of points in the zone
     (GRID_M) and headings (1 degree) is searched for the smallest bearing error. One or two banners leave
     many equally good answers; among those within TIE_DEG of the best, the one that looks closest to the
     stage and lies nearest the clip's own point wins.
   - zone_estimate: no sighting; a point in the zone drawn from the clip id (the same on every run),
     looking at the stage.
   - Moment Scan records a 3x3 grid cell, so a banner's place in the frame is known to a third of the
     frame. error_deg combines the fit's own error with that reading error (CELL_READING_DEG).
2. Hits on the walls (clip_hits)
   - RAYS rays across the field of view; the first wall facing the camera stops each one.
   - weight of a ray = seconds x cos(angle from the heading) x 1 / (1 + (distance / 15)^2) x mean energy.
   - "detected" when Moment Scan saw a banner that hangs on that segment, else "modelled".
   - wall_exposure adds them up. adjusted_hits divides by the clips filmed in the same zone and moment,
     the same divisor as Brand View. So a new clip changes the raw columns only where it points, and also
     lowers the adjusted hits of the clips it shares a zone and moment with.
3. Banners (Model)
   - The estimate for a position = the sum over the clips that have it in view (inside the field of view,
     no wall in between) of the same ray weight x facing (cos, 0 from behind), coverage-adjusted,
     converted to Brand View's adjusted points, times one scale per sponsor (0.5-2.0) that makes the model
     agree with what Brand View measured for the banner's actual position.
4. Suggestions: the free mount point that gains the most, if it gains at least MIN_GAIN. When two sponsors want
   the same one, the combination with the most points in total wins.

Privacy: no table or answer here links a position to a fan. A zone with fewer than k fans is shown as
"fewer than 5 fans", its clips are not returned one by one, and neither are clips whose fan chose "Private"
in the Clip Passport (those count in show totals only). Thumbnails need "Artist may use".

- GET    /api/venue                       outline, stage, zones, walls with their exposure, mounts, banners
- GET    /api/venue/viewpoints            one row per clip
- GET    /api/venue/clips/{id}/hits       a clip's rays and the segments they hit
- GET    /api/venue/clips/{id}/thumb      a frame of the clip
- POST   /api/venue/estimate              a banner at a hypothetical position (writes nothing)
- GET    /api/venue/suggestions           where to move each banner
- PUT    /api/venue/planned/{sponsor_id}  save a planned position ('actual' rows never change)
- DELETE /api/venue/planned               back to the actual layout
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import math
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import brand_view, config, db, show_pulse

log = logging.getLogger("afterglow.venue")

LAYOUT_FILE = config.APP_DIR / "venue_layout.json"
MODEL_VERSION = 1            # change it when the geometry or the weights change: everything is recomputed
FOV_DEG = 66.0               # a phone's horizontal field of view
RAYS = 9
SIZE_DISTANCE_M = 15.0       # at this distance a banner counts half
GRID_M = 0.5                 # triangulation: grid of candidate points
TIE_DEG = 0.25               # candidates this close to the best bearing error are equally good
HEADING_SPREAD_DEG = 10.0    # tie-break: how far fans usually look from the stage center ...
POINT_SPREAD_M = 6.0         # ... against how far a candidate is from the clip's own point
CELL_READING_DEG = FOV_DEG / 3 / math.sqrt(12)    # a third of the frame, as a standard error: 6.4 degrees
MIN_GAIN = 0.15              # a move must raise the estimate by at least this much to be suggested
SCALE_RANGE = (0.5, 2.0)     # one calibration factor per sponsor, clamped
ON_WALL_M = 0.3              # a planned banner must hang on a wall: at most this far from one
COLUMN_X = {"left": 1 / 6, "center": 1 / 2, "right": 5 / 6}
SHOW_ID = config.SHOW["id"]

_lock = threading.Lock()
_model_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Geometry (degrees clockwise from "up", toward the stage; y grows downward)
# ---------------------------------------------------------------------------
def wrap(deg):
    """An angle in [-180, 180)."""
    return (np.asarray(deg, dtype=float) + 180.0) % 360.0 - 180.0


def bearing(x0, y0, x1, y1):
    """The direction from (x0, y0) to (x1, y1)."""
    return np.degrees(np.arctan2(np.asarray(x1, float) - x0, -(np.asarray(y1, float) - y0)))


def inside(polygon, x, y) -> np.ndarray:
    """Which points lie in the polygon (even-odd rule)."""
    poly = np.asarray(polygon, float)
    x, y = np.asarray(x, float), np.asarray(y, float)
    result = np.zeros(np.broadcast(x, y).shape, dtype=bool)
    for (x1, y1), (x2, y2) in zip(poly, np.roll(poly, -1, axis=0)):
        if y1 == y2:
            continue
        crosses = (y1 > y) != (y2 > y)
        result ^= crosses & (x < (x2 - x1) * (y - y1) / (y2 - y1) + x1)
    return result


def ray_distances(x, y, angle_deg, walls: np.ndarray) -> np.ndarray:
    """Distance along each ray to each wall (inf = miss). x, y, angle_deg: shape (R,). walls: (S, 4) x1 y1 x2 y2.

    Walls are one-sided: the room is on the right-hand side of x1,y1 -> x2,y2, and a ray that comes from
    behind passes (people in the stands look over the front of the stands).
    """
    a = np.radians(np.atleast_1d(np.asarray(angle_deg, float)))
    ox, oy = np.broadcast_to(np.asarray(x, float), a.shape), np.broadcast_to(np.asarray(y, float), a.shape)
    dx, dy = np.sin(a)[:, None], -np.cos(a)[:, None]
    x1, y1, x2, y2 = (walls[:, i][None, :] for i in range(4))
    ex, ey = x2 - x1, y2 - y1
    cross = dx * ey - dy * ex                       # > 0 when the ray meets the side facing the room
    wx, wy = x1 - ox[:, None], y1 - oy[:, None]
    with np.errstate(divide="ignore", invalid="ignore"):
        t = (wx * ey - wy * ex) / cross             # along the ray
        u = (wx * dy - wy * dx) / cross             # along the wall, 0-1
    hit = (cross > 1e-9) & (t > 1e-6) & (u >= -1e-9) & (u <= 1 + 1e-9)
    return np.where(hit, t, np.inf)


def first_hit(x, y, angle_deg, walls: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """For each ray: the index of the first wall it hits (-1 = none) and the distance."""
    d = ray_distances(x, y, angle_deg, walls)
    idx = d.argmin(axis=1)
    dist = d[np.arange(len(idx)), idx]
    return np.where(np.isfinite(dist), idx, -1), dist


def ray_weight(seconds, offset_deg, distance_m, energy):
    """seconds x centrality x size x energy (the weight of one ray)."""
    centrality = np.maximum(0.0, np.cos(np.radians(offset_deg)))
    size = 1.0 / (1.0 + (np.asarray(distance_m, float) / SIZE_DISTANCE_M) ** 2)
    return seconds * centrality * size * energy


# ---------------------------------------------------------------------------
# The venue
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Segment:
    id: str
    label: str
    kind: str
    x1: float
    y1: float
    x2: float
    y2: float
    mount_point: str | None = None

    @property
    def facing_deg(self) -> float:
        return float((bearing(self.x1, self.y1, self.x2, self.y2) + 90.0) % 360.0)


@dataclass(frozen=True)
class Mount:
    id: str
    label: str
    x: float
    y: float
    facing_deg: float
    segment_id: str


@dataclass(frozen=True)
class Banner:
    sponsor_id: str
    x: float
    y: float
    facing_deg: float
    segment_id: str
    mount_point: str | None
    width_m: float


@dataclass(frozen=True)
class Layout:
    name: str
    width_m: float
    depth_m: float
    outline: list
    stage: dict
    zones: dict
    segments: tuple[Segment, ...]
    mounts: tuple[Mount, ...]
    banners: tuple[Banner, ...]
    digest: str
    walls: np.ndarray = field(repr=False, compare=False, default=None)

    @property
    def stage_center(self) -> tuple[float, float]:
        front = np.asarray(self.stage["front"], float)
        return float(front[:, 0].mean()), float(front[:, 1].mean())

    def segment(self, segment_id: str) -> Segment:
        return next(s for s in self.segments if s.id == segment_id)

    def mount(self, mount_id: str | None) -> Mount | None:
        return next((m for m in self.mounts if m.id == mount_id), None)

    def center(self, zone: str) -> tuple[float, float]:
        """The polygon's centroid."""
        p = np.asarray(self.zones[zone], float)
        q = np.roll(p, -1, axis=0)
        c = p[:, 0] * q[:, 1] - q[:, 0] * p[:, 1]
        area = c.sum() / 2
        return (float(((p[:, 0] + q[:, 0]) * c).sum() / (6 * area)), float(((p[:, 1] + q[:, 1]) * c).sum() / (6 * area)))


def nearest_on_walls(segments, x: float, y: float) -> tuple[int, float, float, float]:
    """(segment index, x, y, distance) of the point on a wall nearest to (x, y)."""
    best = (0, 0.0, 0.0, math.inf)
    for i, s in enumerate(segments):
        ex, ey = s.x2 - s.x1, s.y2 - s.y1
        u = min(1.0, max(0.0, ((x - s.x1) * ex + (y - s.y1) * ey) / (ex * ex + ey * ey)))
        px, py = s.x1 + u * ex, s.y1 + u * ey
        d = math.hypot(x - px, y - py)
        if d < best[3] - 1e-9:
            best = (i, px, py, d)
    return best


def build_layout(raw: dict) -> Layout:
    """Split the wall runs into segments (numbered from the stage, or from the left) and place the mounts."""
    segments: list[Segment] = []
    for run in raw["walls"]:
        (xa, ya), (xb, yb) = run["from"], run["to"]
        n = max(1, round(math.hypot(xb - xa, yb - ya) / raw["segment_m"]))
        parts = [(xa + (xb - xa) * i / n, ya + (yb - ya) * i / n, xa + (xb - xa) * (i + 1) / n, ya + (yb - ya) * (i + 1) / n)
                 for i in range(n)]
        order = sorted(parts, key=lambda p: (p[1] + p[3], p[0] + p[2]))
        slug = run["label"].lower().replace(" ", "-")
        segments += [Segment(f"{slug}-{i}", f"{run['label']} {i}", run["kind"], *(round(v, 3) for v in p))
                     for i, p in enumerate(order, 1)]
    mounts = []
    for m in raw["mount_points"]:
        i, _, _, d = nearest_on_walls(segments, m["x"], m["y"])
        if d > 0.05:
            raise ValueError(f"mount point {m['id']} is {d:.2f} m from the nearest wall")
        segments[i] = Segment(**{**segments[i].__dict__, "mount_point": m["id"]})
        mounts.append(Mount(m["id"], m["label"], m["x"], m["y"], m["facing_deg"], segments[i].id))
    by_id = {m.id: m for m in mounts}
    banners = tuple(Banner(b["sponsor_id"], m.x, m.y, m.facing_deg, m.segment_id, m.id, b["width_m"])
                    for b in raw["banners"] for m in [by_id[b["mount_point"]]])
    digest = hashlib.sha256(json.dumps([MODEL_VERSION, raw], sort_keys=True).encode()).hexdigest()[:16]
    return Layout(raw["name"], raw["width_m"], raw["depth_m"], raw["outline"], raw["stage"], raw["zones"],
                  tuple(segments), tuple(mounts), banners, digest,
                  np.array([[s.x1, s.y1, s.x2, s.y2] for s in segments]))


@lru_cache(maxsize=1)
def layout() -> Layout:
    return build_layout(json.loads(LAYOUT_FILE.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# 1. Where a clip was filmed from
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Viewpoint:
    x: float
    y: float
    heading_deg: float
    method: str                          # triangulated | zone_estimate
    error_deg: float | None = None
    fov_deg: float = FOV_DEG


@lru_cache(maxsize=64)
def _zone_grid(polygon: tuple) -> np.ndarray:
    poly = np.asarray(polygon, float)
    xs = np.arange(poly[:, 0].min() + GRID_M / 2, poly[:, 0].max(), GRID_M)
    ys = np.arange(poly[:, 1].min() + GRID_M / 2, poly[:, 1].max(), GRID_M)
    gx, gy = np.meshgrid(xs, ys)
    keep = inside(poly, gx, gy)
    return np.column_stack([gx[keep], gy[keep]])


def zone_grid(venue: Layout, zone: str) -> np.ndarray:
    """Candidate points in a zone, GRID_M apart."""
    return _zone_grid(tuple(map(tuple, venue.zones[zone])))


def own_point(venue: Layout, zone: str, clip_id: str) -> tuple[float, float]:
    """A point in the zone that depends only on the clip id, so it does not move between reloads."""
    grid = zone_grid(venue, zone)
    n = int.from_bytes(hashlib.sha256(f"viewpoint:{clip_id}".encode()).digest()[:8], "big")
    x, y = grid[n % len(grid)]
    return float(x), float(y)


def x_in_frame(position: str | None) -> float:
    """The middle of the 3x3 grid column Moment Scan put the logo in (0 = left edge, 1 = right edge)."""
    return COLUMN_X.get((position or "center").split("-")[-1], 0.5)


@lru_cache(maxsize=512)
def _bearing_fit(polygon: tuple, sightings: tuple) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Grid points, headings and RMS bearing errors of every candidate within TIE_DEG of the best."""
    grid = _zone_grid(polygon)
    headings = np.arange(0.0, 360.0, 1.0)
    # What each sighting says the heading is, if the camera stood at each grid point.
    implied = np.stack([bearing(grid[:, 0], grid[:, 1], bx, by) - (x - 0.5) * FOV_DEG for bx, by, x in sightings], axis=1)
    error = np.sqrt((wrap(headings[None, :, None] - implied[:, None, :]) ** 2).mean(axis=2))
    p, h = np.nonzero(error <= error.min() + TIE_DEG)
    return grid[p], headings[h], error[p, h]


def triangulate(venue: Layout, zone: str, sightings: list[tuple[float, float, float]], clip_id: str,
                reading_error_deg: float = 0.0) -> Viewpoint:
    """Point and heading that best explain the sightings [(banner x, banner y, x in the frame 0-1), ...]."""
    points, headings, errors = _bearing_fit(tuple(map(tuple, venue.zones[zone])), tuple(sorted(sightings)))
    sx, sy = venue.stage_center
    ox, oy = own_point(venue, zone, clip_id)
    off_stage = wrap(headings - bearing(points[:, 0], points[:, 1], sx, sy)) / HEADING_SPREAD_DEG
    away = np.hypot(points[:, 0] - ox, points[:, 1] - oy) / POINT_SPREAD_M
    k = int(np.argmin(off_stage ** 2 + away ** 2))
    return Viewpoint(float(points[k, 0]), float(points[k, 1]), float(headings[k]), "triangulated",
                     round(math.hypot(float(errors[k]), reading_error_deg), 1))


def seen_banners(clip: show_pulse.PulseClip, banners: dict[str, Banner]) -> list[tuple[Banner, float]]:
    """The actual banners Moment Scan saw in the clip, each with its x in the frame."""
    ids = {s["name"]: s["id"] for s in config.SPONSORS}
    out: dict[str, tuple[Banner, float]] = {}
    for s in clip.sponsors:
        b = banners.get(ids.get(s.get("sponsor"), ""))
        if b is not None and s.get("time_ranges"):
            out.setdefault(b.sponsor_id, (b, x_in_frame(s.get("position"))))
    return list(out.values())


def locate(clip: show_pulse.PulseClip, venue: Layout, banners: dict[str, Banner]) -> Viewpoint | None:
    """The clip's estimated viewpoint (None when its zone is not on the plan)."""
    if clip.zone not in venue.zones:
        return None
    seen = seen_banners(clip, banners)
    if seen:
        return triangulate(venue, clip.zone, [(b.x, b.y, x) for b, x in seen], clip.id, CELL_READING_DEG)
    x, y = own_point(venue, clip.zone, clip.id)
    return Viewpoint(x, y, round(float(bearing(x, y, *venue.stage_center)) % 360.0, 1), "zone_estimate")


# ---------------------------------------------------------------------------
# 2. Hit points on the walls
# ---------------------------------------------------------------------------
@dataclass
class Hit:
    segment_id: str
    seconds: float
    weight: float
    source: str = "modelled"
    sponsor_id: str | None = None


def clip_numbers(clip: show_pulse.PulseClip) -> tuple[float, float]:
    """(seconds inside the show, mean energy of those seconds)."""
    secs = clip.show_seconds()
    if not secs:
        return 0.0, 0.0
    return float(len(secs)), float(np.mean([clip.energy[k] for k, _ in secs]))


def cast_rays(vp: Viewpoint, venue: Layout) -> list[dict]:
    """The clip's rays: angle from the heading, end point, distance and the segment each one hits."""
    offsets = np.linspace(-vp.fov_deg / 2, vp.fov_deg / 2, RAYS)
    angles = vp.heading_deg + offsets
    idx, dist = first_hit(np.full(RAYS, vp.x), np.full(RAYS, vp.y), angles, venue.walls)
    return [{"offset_deg": float(o), "segment_id": venue.segments[i].id, "distance_m": float(d),
             "x": vp.x + float(d) * math.sin(math.radians(a)), "y": vp.y - float(d) * math.cos(math.radians(a))}
            for o, a, i, d in zip(offsets, angles, idx, dist) if i >= 0]


def clip_hits(clip: show_pulse.PulseClip, vp: Viewpoint, venue: Layout, banners: dict[str, Banner]) -> list[Hit]:
    """One row per wall segment the clip points at (the weights of its rays on that segment added up)."""
    seconds, energy = clip_numbers(clip)
    hits: dict[str, Hit] = {}
    for ray in cast_rays(vp, venue):
        h = hits.setdefault(ray["segment_id"], Hit(ray["segment_id"], seconds, 0.0))
        h.weight += float(ray_weight(seconds, ray["offset_deg"], ray["distance_m"], energy))
    for b, _ in seen_banners(clip, banners):
        h = hits.get(b.segment_id)
        if h is None:                    # seen, but it hangs between two rays: one more ray, at the banner
            half = vp.fov_deg / 2
            offset = float(np.clip(wrap(bearing(vp.x, vp.y, b.x, b.y) - vp.heading_deg), -half, half))
            distance = math.hypot(b.x - vp.x, b.y - vp.y)
            h = hits[b.segment_id] = Hit(b.segment_id, seconds, float(ray_weight(seconds, offset, distance, energy)))
        h.source, h.sponsor_id = "detected", b.sponsor_id
    return list(hits.values())


def coverage_factor(clip: show_pulse.PulseClip, clips_there: dict[tuple, int], sections: list[int]) -> float:
    """1 / clips filmed in the same zone and moment, averaged over the clip's seconds (Brand View's divisor)."""
    secs = clip.show_seconds()
    if not secs:
        return 0.0
    return sum(1.0 / max(1, clips_there.get((clip.zone, sections[t]), 0)) for _, t in secs) / len(secs)


def aggregate(clips: list[show_pulse.PulseClip], rows: list[dict]) -> dict[str, dict]:
    """wall_exposure per segment from clip_hits rows (clip_id, segment_id, weight, source)."""
    sections = brand_view.section_index()
    there = brand_view.clips_per_moment(clips, sections)
    factor = {c.id: coverage_factor(c, there, sections) for c in clips}
    out: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: (r["segment_id"], r["clip_id"])):
        if r["clip_id"] not in factor:
            continue
        a = out.setdefault(r["segment_id"], {"clips": 0, "weighted_hits": 0.0, "adjusted_hits": 0.0, "detected_hits": 0.0})
        a["clips"] += 1                                      # one row per clip and segment
        a["weighted_hits"] += r["weight"]
        a["adjusted_hits"] += r["weight"] * factor[r["clip_id"]]
        if r["source"] == "detected":
            a["detected_hits"] += r["weight"]
    return {k: {"clips": v["clips"], **{f: round(v[f], 4) for f in ("weighted_hits", "adjusted_hits", "detected_hits")}}
            for k, v in out.items()}


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def _banners(kind: str = "actual", conn=None) -> dict[str, Banner]:
    rows = db.query_all("SELECT * FROM banner_placements WHERE show_id = ? AND kind = ?", (SHOW_ID, kind), conn=conn)
    return {r["sponsor_id"]: Banner(r["sponsor_id"], r["x"], r["y"], r["facing_deg"], r["segment_id"], r["mount_point"],
                                    r["width_m"]) for r in rows}


def load_layout() -> bool:
    """Write venue_layout.json to the database. Returns False when this version is already there."""
    venue = layout()
    known = db.query_one("SELECT value FROM meta WHERE key = 'venue_layout'")
    if known and known["value"] == venue.digest:
        return False
    now = db.now_iso()
    with db.transaction() as conn:
        conn.execute("DELETE FROM clip_viewpoints")          # computed with another layout
        conn.execute("DELETE FROM venues WHERE show_id = ?", (SHOW_ID,))      # cascades to zones, walls, banners, hits
        db.insert("venues", {"show_id": SHOW_ID, "name": venue.name, "width_m": venue.width_m, "depth_m": venue.depth_m,
                             "outline_json": db.dumps(venue.outline), "stage_json": db.dumps(venue.stage)}, conn=conn)
        for zone, polygon in venue.zones.items():
            cx, cy = venue.center(zone)
            db.insert("venue_zones", {"id": zone.lower(), "show_id": SHOW_ID, "zone": zone, "polygon_json": db.dumps(polygon),
                                      "cx": round(cx, 2), "cy": round(cy, 2)}, conn=conn)
        for s in venue.segments:
            db.insert("wall_segments", {"show_id": SHOW_ID, **s.__dict__}, conn=conn)
        for b in venue.banners:
            db.insert("banner_placements", {"show_id": SHOW_ID, "kind": "actual", "updated_at": now, **b.__dict__}, conn=conn)
        conn.execute("INSERT INTO meta(key, value) VALUES ('venue_layout', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (venue.digest,))
    return True


def _store_clips(clips: list[show_pulse.PulseClip]) -> int:
    """Compute and store the viewpoint and hits of these clips."""
    venue, banners, now = layout(), _banners(), db.now_iso()
    done = []
    for c in clips:
        vp = locate(c, venue, banners)
        if vp is not None:
            done.append((c.id, vp, clip_hits(c, vp, venue, banners)))
    with db.transaction() as conn:
        for cid, vp, hits in done:
            conn.execute("DELETE FROM clip_hits WHERE clip_id = ?", (cid,))
            conn.execute("INSERT INTO clip_viewpoints (clip_id, x, y, heading_deg, fov_deg, method, error_deg, computed_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(clip_id) DO UPDATE SET x = excluded.x, y = excluded.y, "
                         "heading_deg = excluded.heading_deg, fov_deg = excluded.fov_deg, method = excluded.method, "
                         "error_deg = excluded.error_deg, computed_at = excluded.computed_at",
                         (cid, vp.x, vp.y, vp.heading_deg, vp.fov_deg, vp.method, vp.error_deg, now))
            conn.executemany("INSERT INTO clip_hits (clip_id, segment_id, seconds, weight, source, sponsor_id) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             [(cid, h.segment_id, h.seconds, round(h.weight, 6), h.source, h.sponsor_id) for h in hits])
    return len(done)


def update_aggregate(clips: list[show_pulse.PulseClip]) -> list[str]:
    """Bring wall_exposure in line with clip_hits, writing only the rows that changed. Returns their segment ids."""
    now = db.now_iso()
    columns = ("clips", "weighted_hits", "adjusted_hits", "detected_hits")
    with db.transaction() as conn:
        rows = db.query_all("SELECT clip_id, segment_id, weight, source FROM clip_hits", conn=conn)
        new = aggregate(clips, rows)
        old = {r["segment_id"]: r for r in db.query_all("SELECT * FROM wall_exposure WHERE show_id = ?", (SHOW_ID,), conn=conn)}
        changed = [k for k, v in new.items() if k not in old or any(old[k][c] != v[c] for c in columns)]
        for k in changed:
            conn.execute("INSERT OR REPLACE INTO wall_exposure (show_id, segment_id, clips, weighted_hits, adjusted_hits, "
                         "detected_hits, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (SHOW_ID, k, *(new[k][c] for c in columns), now))
        gone = [k for k in old if k not in new]
        conn.executemany("DELETE FROM wall_exposure WHERE show_id = ? AND segment_id = ?", [(SHOW_ID, k) for k in gone])
    return changed + gone


_COUNTS = "c.status = 'available' AND p.consent_sponsor_reporting = 1 AND c.show_offset_s IS NOT NULL"


def ensure() -> int:
    """Load the layout and compute every counting clip that has no viewpoint yet (seed and server start).

    Cheap when there is nothing to do. Returns how many clips were computed.
    """
    with _lock:
        fresh = load_layout()
        missing = {r["id"] for r in db.query_all(
            "SELECT c.id FROM clips c JOIN passports p ON p.clip_id = c.id LEFT JOIN clip_viewpoints v ON v.clip_id = c.id "
            f"WHERE {_COUNTS} AND v.clip_id IS NULL")}
        stale = db.execute("DELETE FROM clip_viewpoints WHERE clip_id NOT IN "
                           f"(SELECT c.id FROM clips c JOIN passports p ON p.clip_id = c.id WHERE {_COUNTS})")
        if not (fresh or missing or stale):
            return 0
        db.execute("DELETE FROM clip_hits WHERE clip_id NOT IN (SELECT clip_id FROM clip_viewpoints)")
        clips = show_pulse.load_clips()
        n = _store_clips([c for c in clips if c.id in missing])
        update_aggregate(clips)
        return n


def on_clip_available(clip_id: str) -> list[str]:
    """After a clip's Moment Scan: its viewpoint, its hits and the aggregate. Returns the changed segments."""
    with _lock:
        load_layout()
        clips = show_pulse.load_clips()
        mine = [c for c in clips if c.id == clip_id]
        if not mine or not _store_clips(mine):
            return []                                        # held by the Clip Passport, or not on the plan
        return update_aggregate(clips)


# ---------------------------------------------------------------------------
# 3. Banner exposure
# ---------------------------------------------------------------------------
@dataclass
class Model:
    """Everything an estimate needs, as arrays over the clips. Built once per data version (model())."""

    venue: Layout
    ids: list[str]
    zones: np.ndarray                 # zone name per clip
    xy: np.ndarray
    heading: np.ndarray
    seconds: np.ndarray
    energy: np.ndarray
    factor: np.ndarray                # coverage divisor per clip, as a factor
    seen: dict[str, np.ndarray]       # sponsor id -> which clips showed its banner (Moment Scan)
    observed: dict[str, float]        # sponsor id -> Brand View's adjusted points
    actual: dict[str, Banner]
    groups: list[dict]                # show_pulse.zone_groups: zones under k fans are merged
    gaps: list[dict]
    simulated: int
    few_fans: set[str] = field(default_factory=set)      # zones where 1 to k-1 fans filmed
    unit: float = 1.0                 # model weight -> adjusted points, the same for every sponsor
    scale: dict[str, float] = field(default_factory=dict)

    def weights(self, x: float, y: float, facing_deg: float) -> np.ndarray:
        """Each clip's weight for a banner at (x, y): 0 outside its field of view, behind a wall or from behind."""
        if not len(self.ids):
            return np.zeros(0)
        px, py = self.xy[:, 0], self.xy[:, 1]
        to_banner = bearing(px, py, x, y)
        offset = wrap(to_banner - self.heading)
        distance = np.hypot(px - x, py - y)
        facing = np.maximum(0.0, np.cos(np.radians(bearing(x, y, px, py) - facing_deg)))
        facing[facing < 1e-9] = 0.0
        blocked = ray_distances(px, py, to_banner, self.venue.walls).min(axis=1) < distance - 0.05
        w = ray_weight(self.seconds, offset, distance, self.energy) * facing
        w[(np.abs(offset) > FOV_DEG / 2 + 1e-9) | blocked] = 0.0
        return w

    def points(self, sponsor_id: str, x: float, y: float, facing_deg: float) -> np.ndarray:
        """Estimated adjusted points per clip."""
        return self.weights(x, y, facing_deg) * self.factor * self.unit * self.scale.get(sponsor_id, 1.0)

    def calibrate(self) -> None:
        """One unit for every sponsor (model weight -> points), then one clamped scale per sponsor."""
        raw = {sid: float((self.weights(b.x, b.y, b.facing_deg) * self.factor).sum()) for sid, b in self.actual.items()}
        total = sum(raw.values())
        seen = sum(self.observed.get(sid, 0.0) for sid in raw)
        self.unit = seen / total if total > 0 and seen > 0 else 1.0
        for sid, value in raw.items():
            observed = self.observed.get(sid, 0.0)
            ratio = observed / (value * self.unit) if value > 0 and observed > 0 else 1.0
            self.scale[sid] = min(SCALE_RANGE[1], max(SCALE_RANGE[0], ratio))

    def fit(self, sponsor_id: str) -> dict:
        """Share of clips with the banner in view: the model before calibration against Moment Scan."""
        b, n = self.actual[sponsor_id], len(self.ids)
        in_view = int((self.weights(b.x, b.y, b.facing_deg) > 0).sum())
        seen = int(self.seen[sponsor_id].sum())
        return {"model_share": round(in_view / n, 3) if n else 0.0, "observed_share": round(seen / n, 3) if n else 0.0,
                "scale": round(self.scale.get(sponsor_id, 1.0), 2), "observed_points": self.observed.get(sponsor_id, 0.0),
                "calibrated": self.observed.get(sponsor_id, 0.0) > 0}


def build_model(clips: list[show_pulse.PulseClip], viewpoints: dict[str, dict], actual: dict[str, Banner],
                venue: Layout) -> Model:
    sections = brand_view.section_index()
    there = brand_view.clips_per_moment(clips, sections)
    pulse = show_pulse.compute(clips)
    brand = brand_view.compute(clips, pulse)
    used = [c for c in clips if c.id in viewpoints]
    numbers = [clip_numbers(c) for c in used]
    names = {s["id"]: s["name"] for s in config.SPONSORS}
    m = Model(
        venue=venue, ids=[c.id for c in used], zones=np.array([c.zone for c in used], dtype=object),
        xy=np.array([[viewpoints[c.id]["x"], viewpoints[c.id]["y"]] for c in used], float).reshape(-1, 2),
        heading=np.array([viewpoints[c.id]["heading_deg"] for c in used], float),
        seconds=np.array([s for s, _ in numbers], float), energy=np.array([e for _, e in numbers], float),
        factor=np.array([coverage_factor(c, there, sections) for c in used], float),
        seen={sid: np.array([any(s.get("sponsor") == names[sid] for s in c.sponsors) for c in used], bool) for sid in actual},
        observed={s["id"]: float(s["adjusted"]) for s in brand["sponsors"]}, actual=actual,
        groups=pulse["zone_groups"], gaps=pulse["gaps"],
        simulated=sum(1 for c in used if c.source in show_pulse.SIMULATED_SOURCES),
        few_fans={z for z in venue.zones
                  if 0 < len({c.fan_id for c in clips if c.zone == z and c.fan_id is not None}) < config.K_ANONYMITY})
    m.calibrate()
    return m


_cached: tuple[tuple, Model] | None = None


def _version() -> tuple:
    row = db.query_one("SELECT (SELECT COUNT(*) FROM clip_viewpoints) AS n, (SELECT MAX(computed_at) FROM clip_viewpoints) AS t, "
                       "(SELECT COALESCE(SUM(rowid), 0) FROM clip_viewpoints) AS r")
    return (str(config.settings.db_path), layout().digest, row["n"], row["t"], row["r"])


def model() -> Model:
    """The model for the current data, kept in memory until a viewpoint changes."""
    global _cached
    version = _version()
    with _model_lock:
        if _cached is None or _cached[0] != version:
            rows = {r["clip_id"]: r for r in db.query_all("SELECT clip_id, x, y, heading_deg FROM clip_viewpoints")}
            _cached = (version, build_model(show_pulse.load_clips(), rows, _banners(), layout()))
        return _cached[1]


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------
NEAR_TIE = 0.02              # mounts this close to the best gain are equally good: the shortest move wins


def _sponsor(sponsor_id: str) -> dict:
    s = next((s for s in config.SPONSORS if s["id"] == sponsor_id), None)
    if s is None:
        raise HTTPException(404, f"No sponsor {sponsor_id!r}. Use one of: {', '.join(x['id'] for x in config.SPONSORS)}.")
    return s


def _short(sponsor_id: str) -> str:
    return brand_view.short_name(_sponsor(sponsor_id)["name"])


def zone_words(zone: str) -> str:
    return "the Stands" if zone == "Stands" else zone


def _and(items: list[str]) -> str:
    return brand_view._and(items)


def _signed(points: float) -> str:
    return f"{'+' if round(points) >= 0 else '-'}{abs(round(points)):,}"


def model_note(m: Model) -> str:
    """The label next to every predicted number."""
    n = len(m.ids)
    return (f"Simulated estimate - 2D model of the venue, calibrated on {n} {'clip' if n == 1 else 'clips'} "
            f"({m.simulated} simulated)")


# ---------------------------------------------------------------------------
# 4. Estimates and suggestions
# ---------------------------------------------------------------------------
def private_zones(m: Model) -> set[str]:
    """Zones under k fans and their partner zones: no exact number of theirs is shown."""
    return {z for g in m.groups if g["merged"] or g["suppressed"] for z in g["zones"]}


def _by_zone(m: Model, points: np.ndarray) -> list[dict]:
    """Points per zone; zones under k fans are merged with their partner (show_pulse.zone_groups)."""
    return [{"zone": _and(g["zones"]) if g["merged"] else g["label"], "zones": g["zones"],
             "points": round(float(points[np.isin(m.zones, g["zones"])].sum()), 1)} for g in m.groups]


def estimate(m: Model, sponsor_id: str, x: float, y: float, facing_deg: float) -> dict:
    """The expected adjusted points of a sponsor's banner at a position, against its actual one."""
    actual = m.actual[sponsor_id]
    here = m.points(sponsor_id, x, y, facing_deg)
    now = float(m.points(sponsor_id, actual.x, actual.y, actual.facing_deg).sum())
    points = float(here.sum())
    by_zone = _by_zone(m, here)
    best = max(by_zone, key=lambda z: z["points"]) if by_zone else None
    i, _, _, distance = nearest_on_walls(m.venue.segments, x, y)
    return {
        "sponsor_id": sponsor_id, "points": round(points, 1), "actual_points": round(now, 1),
        "delta": round(points - now, 1), "delta_share": round(points / now - 1.0, 3) if now > 0 else None,
        "by_zone": by_zone, "main_zone": best["zone"] if best and best["points"] > 0 else None,
        "clips_in_view": int((here > 0).sum()),
        "segment_id": m.venue.segments[i].id if distance <= ON_WALL_M else None,
        "segment": m.venue.segments[i].label if distance <= ON_WALL_M else None,
    }


def taken_by(x: float, y: float, width_m: float, sponsor_id: str, others: list[Banner]) -> str | None:
    """The sponsor whose banner (actual or planned) a banner of this width would overlap."""
    for b in others:
        if b.sponsor_id != sponsor_id and math.hypot(b.x - x, b.y - y) < (b.width_m + width_m) / 2 - 1e-6:
            return b.sponsor_id
    return None


def segment_zones(segment_id: str) -> dict[str, dict]:
    """Clips and weighted hits on a wall segment, per zone."""
    rows = db.query_all("SELECT c.zone, COUNT(*) AS clips, SUM(h.weight) AS weight FROM clip_hits h JOIN clips c "
                        "ON c.id = h.clip_id WHERE h.segment_id = ? GROUP BY c.zone", (segment_id,))
    return {r["zone"]: r for r in rows}


def _move_sentence(m: Model, sponsor_id: str, mount: Mount, delta: float, gain_by_clip: np.ndarray) -> str:
    private = private_zones(m)
    open_zones = [z for z in m.venue.zones if z not in private and (m.zones == z).any()]
    name = _short(sponsor_id)
    first = f"{name} has a better spot free."
    if open_zones:
        weak = max(open_zones, key=lambda z: float(gain_by_clip[m.zones == z].sum()))
        share = float(m.seen[sponsor_id][m.zones == weak].mean())
        first = f"The {name} banner is in {share:.0%} of the clips from {zone_words(weak)}."
    segment = m.venue.segment(mount.segment_id)
    hits = segment_zones(segment.id)
    if not hits:
        return f"{first} Moved to {mount.label} it would gain about {_signed(delta)} adjusted points (simulated estimate)."
    top = max(hits, key=lambda z: hits[z]["clips"])
    clips = sum(h["clips"] for h in hits.values())
    where = f"the most from {zone_words(top)}"
    if top not in private:
        where += f", where {int((m.zones == top).sum())} clips were filmed"
    return (f"{first} Moved to {mount.label} it would hang on {segment.label}, which {clips} clips point at, {where}: "
            f"about {_signed(delta)} adjusted points (simulated estimate).")


def _best_moves(m: Model, planned: dict[str, Banner]) -> dict[str, dict]:
    """For each sponsor the free mount to move to, or (when none gains MIN_GAIN) the best one left, for its sentence.

    Two sponsors can want the same spot, so every combination of moves is compared and the one with the most points
    in total wins; totals within NEAR_TIE of it are equally good, and then the shortest moves win.
    """
    blocked = list(m.actual.values()) + list(planned.values())
    sponsors = sorted(m.actual)
    options: dict[str, list[dict]] = {}
    for sid in sponsors:
        actual = m.actual[sid]
        now = float(m.points(sid, actual.x, actual.y, actual.facing_deg).sum())
        options[sid] = [{"mount": k, "points": (p := float(m.points(sid, k.x, k.y, k.facing_deg).sum())), "now": now,
                         "gain": p / now - 1.0 if now > 0 else 0.0, "move_m": math.hypot(k.x - actual.x, k.y - actual.y),
                         "moves": False, "lost_to": None}
                        for k in m.venue.mounts
                        if k.id != actual.mount_point and taken_by(k.x, k.y, actual.width_m, sid, blocked) is None]

    def clash(sid: str, o: dict, other: str, q: dict) -> bool:
        room = (m.actual[sid].width_m + m.actual[other].width_m) / 2
        return math.hypot(o["mount"].x - q["mount"].x, o["mount"].y - q["mount"].y) < room - 1e-6

    plans = []
    for choice in itertools.product(*([None] + [o for o in options[sid] if o["gain"] >= MIN_GAIN] for sid in sponsors)):
        picked = [(sid, o) for sid, o in zip(sponsors, choice) if o]
        if not any(clash(*x, *y) for x, y in itertools.combinations(picked, 2)):
            plans.append((sum(o["points"] - o["now"] for _, o in picked), sum(o["move_m"] for _, o in picked), dict(picked)))
    top = max((plan[0] for plan in plans), default=0.0)
    close = top - NEAR_TIE * sum(o[0]["now"] for o in options.values() if o)
    chosen = min((plan for plan in plans if plan[0] >= close), key=lambda plan: (-len(plan[2]), plan[1]), default=(0, 0, {}))[2]

    best: dict[str, dict] = {}
    for sid in sponsors:
        if sid in chosen:
            best[sid] = {**chosen[sid], "moves": True}
            continue
        free = [o for o in options[sid] if not any(clash(sid, o, other, q) for other, q in chosen.items())]
        wanted = max(options[sid], key=lambda o: o["gain"], default=None)
        rival = next((other for other, q in chosen.items() if wanted and clash(sid, wanted, other, q)), None)
        if free:
            best[sid] = {**max(free, key=lambda o: o["gain"]),
                         "lost_to": rival if wanted["gain"] >= MIN_GAIN else None}
    return best


def _challenge_flag(m: Model, moves: dict[str, dict]) -> dict | None:
    """Once: a banner whose wall is filmed most from a zone with Show Pulse gaps, where a challenge would help.

    Gain of filling the zone's gaps = for each gap, one average clip from that zone (nobody else films that
    moment there, so it is not divided), scaled by the moment's energy.
    """
    best = None
    for sid, b in m.actual.items():
        hits = segment_zones(b.segment_id)
        if not hits:
            continue
        zone = max(hits, key=lambda z: hits[z]["weight"] or 0.0)
        gaps = [g for g in m.gaps if g["zone"] == zone]
        mine = m.zones == zone
        if not gaps or not mine.any():
            continue
        per_energy = m.weights(b.x, b.y, b.facing_deg)[mine] / np.maximum(m.energy[mine], 1e-6)
        one_clip = float(per_energy.mean()) * m.unit * m.scale[sid]
        gain = sum(one_clip * (g["energy"] or 0.0) for g in gaps)
        if gain >= 1 and (best is None or gain > best["gain"]):
            best = {"sponsor_id": sid, "zone": zone, "gaps": gaps, "gain": gain, "segment_id": b.segment_id}
    if best is None:
        return None
    sid, zone, gaps, gain = best["sponsor_id"], best["zone"], best["gaps"], best["gain"]
    move = moves.get(sid)
    move_gain = max(0.0, move["points"] - move["now"]) if move else 0.0
    compare = (f", more than the best move of the banner ({_signed(move_gain)})" if gain > move_gain and move_gain >= 1
               else ", more than moving the banner" if gain > move_gain else "")
    ch = db.query_one("SELECT id, title FROM challenges WHERE status = 'active' AND gap_key = ?", (gaps[0]["key"],))
    n = len(gaps)
    return {
        "sponsor_id": sid, "zone": zone, "gaps": n, "gain": round(gain, 1), "segment_id": best["segment_id"],
        "challenge_id": ch["id"] if ch else None, "challenge": ch["title"] if ch else None,
        "sentence": f"{zone_words(zone)[0].upper()}{zone_words(zone)[1:]} {'point' if zone == 'Stands' else 'points'} at the "
                    f"{_short(sid)} banner more than any other zone, and {n} intense {'moment is' if n == 1 else 'moments are'} "
                    f"still {'a gap' if n == 1 else 'gaps'} there. One clip for {'it' if n == 1 else 'each'} would add about "
                    f"{_signed(gain)} adjusted points for {_short(sid)}{compare} (simulated estimate).",
    }


def suggestions(m: Model, planned: dict[str, Banner]) -> dict:
    moves = _best_moves(m, planned)
    out = []
    for s in config.SPONSORS:
        sid = s["id"]
        if sid not in m.actual:
            continue
        actual, move = m.actual[sid], moves.get(sid)
        now = float(m.points(sid, actual.x, actual.y, actual.facing_deg).sum())
        row = {"sponsor_id": sid, "sponsor": s["name"], "move": False, "mount_point": None, "mount_label": None,
               "x": None, "y": None, "facing_deg": None, "segment_id": None, "points": round(now, 1),
               "actual_points": round(now, 1), "delta": 0.0, "delta_share": 0.0}
        if now <= 0:
            row["sentence"] = f"No clip points at the {_short(sid)} banner yet, so there is nothing to compare."
        elif move and move["moves"]:
            k = move["mount"]
            delta = move["points"] - now
            gain = m.points(sid, k.x, k.y, k.facing_deg) - m.points(sid, actual.x, actual.y, actual.facing_deg)
            row.update(move=True, mount_point=k.id, mount_label=k.label, x=k.x, y=k.y, facing_deg=k.facing_deg,
                       segment_id=k.segment_id, points=round(move["points"], 1), delta=round(delta, 1),
                       delta_share=round(move["gain"], 3), sentence=_move_sentence(m, sid, k, delta, gain))
        elif move and move["lost_to"]:
            other = _short(move["lost_to"])
            row["sentence"] = f"The spot that would help {_short(sid)} most goes to {other}, which gains more there." + (
                f" The next one, {move['mount'].label}, would add about {move['gain']:.0%} (simulated estimate)."
                if move["gain"] > 0.005 else "")
        elif move and move["gain"] > 0.005:
            row["sentence"] = (f"No free spot would raise {_short(sid)} by {MIN_GAIN:.0%} or more; the best one, "
                               f"{move['mount'].label}, would add about {move['gain']:.0%} (simulated estimate).")
        else:
            row["sentence"] = f"{_short(sid)} is already on the most-filmed segment it can use."
        out.append(row)
    out.sort(key=lambda r: -r["delta"])
    return {"suggestions": out, "challenge": _challenge_flag(m, moves), "min_gain": MIN_GAIN, "note": model_note(m)}


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------
class ZoneOut(BaseModel):
    zone: str
    polygon: list[list[float]]
    cx: float
    cy: float
    clips: int | None = Field(description="Null when fewer than k fans filmed there, or for its partner zone.")
    count_text: str = Field(description="'42 clips', 'fewer than 5 fans', or the count shared with a partner zone.")
    shade: float = Field(description="0-1: clips against the busiest zone (the group's average for merged zones).")
    gaps: int = Field(description="Open Show Pulse gaps in the zone.")


class WallOut(BaseModel):
    id: str
    label: str
    kind: str
    x1: float
    y1: float
    x2: float
    y2: float
    facing_deg: float
    mount_point: str | None
    clips: int
    weighted_hits: float
    adjusted_hits: float
    detected_hits: float = Field(description="The part of weighted_hits from clips where Moment Scan saw the banner.")


class MountOut(BaseModel):
    id: str
    label: str
    x: float
    y: float
    facing_deg: float
    segment_id: str


class FitOut(BaseModel):
    model_share: float = Field(description="Clips that have the banner in view according to the 2D model.")
    observed_share: float = Field(description="Clips where Moment Scan saw it.")
    scale: float
    observed_points: float
    calibrated: bool
    sentence: str


class BannerOut(BaseModel):
    sponsor_id: str
    sponsor: str
    short: str
    color: str
    kind: str
    x: float
    y: float
    facing_deg: float
    width_m: float
    segment_id: str
    segment: str
    mount_point: str | None
    place: str = Field(description="Where it hangs, in words.")
    points: float = Field(description="Estimated adjusted points at this position.")
    delta: float = Field(description="Against the actual position.")
    main_zone: str | None = Field(description="Where most of the points come from.")
    fit: FitOut


class VenueOut(BaseModel):
    name: str
    width_m: float
    depth_m: float
    outline: list[list[float]]
    stage: list[list[float]]
    stage_front: list[list[float]]
    zones: list[ZoneOut]
    walls: list[WallOut]
    mounts: list[MountOut]
    banners: list[BannerOut]
    clips: int
    note: str
    k_anonymity: int


class ViewpointOut(BaseModel):
    clip_id: str
    zone: str
    x: float
    y: float
    heading_deg: float
    fov_deg: float
    method: str
    song: str | None
    time_s: float


class ViewpointsOut(BaseModel):
    viewpoints: list[ViewpointOut]
    hidden: int = Field(description="Clips left out for privacy: zones with fewer than k fans, and private clips.")


class RayOut(BaseModel):
    offset_deg: float
    segment_id: str
    distance_m: float
    x: float
    y: float


class HitOut(BaseModel):
    segment_id: str
    segment: str
    seconds: float
    weight: float
    source: str
    sponsor_id: str | None


class ClipHitsOut(BaseModel):
    clip_id: str
    zone: str
    x: float
    y: float
    heading_deg: float
    method: str
    error_deg: float | None
    banners_seen: int
    rays: list[RayOut]
    hits: list[HitOut]
    saw: str
    position: str
    source: str
    thumb_url: str | None


class PlaceIn(BaseModel):
    x: float = Field(ge=0, le=200)
    y: float = Field(ge=0, le=200)
    facing_deg: float = Field(ge=-360, le=360)


class EstimateIn(PlaceIn):
    sponsor_id: str


class PlannedIn(PlaceIn):
    mount_point: str | None = None


class ZonePoints(BaseModel):
    zone: str
    zones: list[str]
    points: float


class EstimateOut(BaseModel):
    sponsor_id: str
    points: float
    actual_points: float
    delta: float
    delta_share: float | None
    by_zone: list[ZonePoints]
    main_zone: str | None
    clips_in_view: int
    segment_id: str | None
    segment: str | None
    taken_by: str | None = Field(description="Another sponsor whose banner it would overlap there.")


class SuggestionOut(BaseModel):
    sponsor_id: str
    sponsor: str
    move: bool = Field(description=f"True when a free mount point gains at least {MIN_GAIN:.0%}.")
    sentence: str
    mount_point: str | None
    mount_label: str | None
    x: float | None
    y: float | None
    facing_deg: float | None
    segment_id: str | None
    points: float
    actual_points: float
    delta: float
    delta_share: float


class ChallengeFlag(BaseModel):
    sponsor_id: str
    zone: str
    gaps: int
    gain: float
    segment_id: str
    challenge_id: int | None
    challenge: str | None
    sentence: str


class SuggestionsOut(BaseModel):
    suggestions: list[SuggestionOut]
    challenge: ChallengeFlag | None
    min_gain: float
    note: str


# ---------------------------------------------------------------------------
# API. No dashboard has a role login yet (see PROGRESS.md): when one exists, add its check to this router.
# ---------------------------------------------------------------------------
router = APIRouter(tags=["venue plan"])


def _zone_rows(m: Model) -> list[dict]:
    counts = {z: int((m.zones == z).sum()) for z in m.venue.zones}
    shade, text, shown = {}, {}, {}
    for g in m.groups:
        total = sum(counts[z] for z in g["zones"])
        for z in g["zones"]:
            shade[z] = total / len(g["zones"])
            if not (g["merged"] or g["suppressed"]):
                shown[z], text[z] = counts[z], f"{counts[z]} {'clip' if counts[z] == 1 else 'clips'}"
            elif z in m.few_fans or g["suppressed"]:
                shown[z], text[z] = None, f"fewer than {config.K_ANONYMITY} fans"
            else:
                partners = [p for p in g["zones"] if p != z]
                shown[z], text[z] = None, f"{total} clips with {_and(partners)}"
    top = max(shade.values(), default=0) or 1
    gaps = {z: sum(1 for g in m.gaps if g["zone"] == z) for z in m.venue.zones}
    return [{"zone": z, "polygon": p, "cx": m.venue.center(z)[0], "cy": m.venue.center(z)[1], "clips": shown[z],
             "count_text": text[z], "shade": round(shade[z] / top, 3), "gaps": gaps[z]} for z, p in m.venue.zones.items()]


def _banner_row(m: Model, b: Banner, kind: str) -> dict:
    s, e, fit = _sponsor(b.sponsor_id), estimate(m, b.sponsor_id, b.x, b.y, b.facing_deg), m.fit(b.sponsor_id)
    mount, segment = m.venue.mount(b.mount_point), m.venue.segment(b.segment_id)
    short = brand_view.short_name(s["name"])
    fit["sentence"] = (f"Model vs observed for {short}: {fit['model_share']:.0%} vs {fit['observed_share']:.0%} of clips."
                       if fit["calibrated"] else f"No clip shows {short} yet, so the model is not calibrated for it.")
    return {"sponsor_id": b.sponsor_id, "sponsor": s["name"], "short": short, "color": s["color"], "kind": kind,
            "x": b.x, "y": b.y, "facing_deg": b.facing_deg, "width_m": b.width_m, "segment_id": b.segment_id,
            "segment": segment.label, "mount_point": b.mount_point, "place": mount.label if mount else segment.label,
            "points": e["points"], "delta": e["delta"], "main_zone": e["main_zone"], "fit": fit}


@router.get("/api/venue", response_model=VenueOut)
def get_venue() -> dict:
    """The plan: outline, stage, zones (k-anonymity applied), walls with their exposure, mounts and banners."""
    m = model()
    exposure = {r["segment_id"]: r for r in db.query_all("SELECT * FROM wall_exposure WHERE show_id = ?", (SHOW_ID,))}
    empty = {"clips": 0, "weighted_hits": 0.0, "adjusted_hits": 0.0, "detected_hits": 0.0}
    walls = [{**s.__dict__, "facing_deg": s.facing_deg, **{k: exposure.get(s.id, empty)[k] for k in empty}}
             for s in m.venue.segments]
    planned = _banners("planned")
    return {
        "name": m.venue.name, "width_m": m.venue.width_m, "depth_m": m.venue.depth_m, "outline": m.venue.outline,
        "stage": m.venue.stage["polygon"], "stage_front": m.venue.stage["front"], "zones": _zone_rows(m), "walls": walls,
        "mounts": [k.__dict__ for k in m.venue.mounts],
        "banners": [_banner_row(m, b, "actual") for b in m.actual.values()]
                   + [_banner_row(m, b, "planned") for b in planned.values()],
        "clips": len(m.ids), "note": model_note(m), "k_anonymity": config.K_ANONYMITY,
    }


def _shown_clips(m: Model, clip_id: str | None = None) -> list[dict]:
    """Clips that may appear one by one: not from a zone under k fans, and not "Private" in the Clip Passport."""
    sql = ("SELECT v.*, c.zone, c.song, c.show_offset_s, c.duration_s, c.source, c.file_path, c.scan_json FROM clip_viewpoints v "
           "JOIN clips c ON c.id = v.clip_id JOIN passports p ON p.clip_id = c.id WHERE p.consent_artist_use = 1")
    params: tuple = ()
    if clip_id is not None:
        sql, params = sql + " AND v.clip_id = ?", (clip_id,)
    return [r for r in db.query_all(sql + " ORDER BY c.show_offset_s, v.clip_id", params) if r["zone"] not in m.few_fans]


@router.get("/api/venue/viewpoints", response_model=ViewpointsOut)
def get_viewpoints() -> dict:
    """Where each clip was filmed from (estimated). Nothing here says who filmed it."""
    m = model()
    rows = [{"clip_id": r["clip_id"], "zone": r["zone"], "x": r["x"], "y": r["y"], "heading_deg": r["heading_deg"],
             "fov_deg": r["fov_deg"], "method": r["method"], "song": r["song"], "time_s": round(r["show_offset_s"], 1)}
            for r in _shown_clips(m)]
    return {"viewpoints": rows, "hidden": len(m.ids) - len(rows)}


def _one_clip(clip_id: str) -> dict:
    rows = _shown_clips(model(), clip_id)
    if not rows:
        raise HTTPException(404, "No clip with that id on the plan (it may be hidden for privacy).")
    row = rows[0]
    row["scan"] = db.loads(row.pop("scan_json"), {}) or {}
    return row


def _frame(row: dict) -> Path | None:
    """The frame nearest the clip's middle. None without a video, or with a face in the foreground (Privacy Guard)."""
    if row["source"] == "simulated" or not row["file_path"] or (row["scan"].get("faces") or {}).get("foreground_faces"):
        return None
    middle = (row["duration_s"] or 0) / 2
    for f in sorted(row["scan"].get("frames") or (), key=lambda f: abs(f["t_s"] - middle)):
        path = config.settings.frames_dir / row["clip_id"] / f"frame_{int(f['index']):02d}.jpg"
        if path.is_file():
            return path
    return None


def _saw(row: dict, hits: list[dict], segments: dict[str, Segment]) -> str:
    sec = config.section_at(row["show_offset_s"] + (row["duration_s"] or 0) / 2)
    during = f" during the {sec['song']} {sec['section']}" if sec else ""
    kinds = {"stage_back": "the stage", "screen": "the screen", "back_wall": "the back wall", "stands_front": "the front of the stands"}
    names: list[str] = []
    for h in sorted(hits, key=lambda h: -h["weight"]):
        s = segments[h["segment_id"]]
        name = kinds.get(s.kind) or f"the {s.label.rsplit(' ', 1)[0].lower()}"
        if name not in names:
            names.append(name)
    seen = [f"the {_short(h['sponsor_id'])} banner (detected)" for h in hits if h["source"] == "detected"]
    return (f"Filmed from {zone_words(row['zone'])}{during}, {round(row['duration_s'] or 0)} s. "
            + (f"Saw {_and(names + seen)}." if names or seen else "Pointed at no wall."))


def _position(method: str, error: float | None, banners: int) -> str:
    if method != "triangulated":
        return "Position: estimated from the zone."
    if banners == 1:
        return "Position: the direction comes from one banner, the spot in the zone is estimated."
    return f"Position: triangulated from {banners} banners, error about {round(error or 0)} degrees."


@router.get("/api/venue/clips/{clip_id}/hits", response_model=ClipHitsOut)
def get_clip_hits(clip_id: str) -> dict:
    """One clip's rays and the wall segments they hit."""
    row = _one_clip(clip_id)
    venue = layout()
    segments = {s.id: s for s in venue.segments}
    hits = db.query_all("SELECT segment_id, seconds, weight, source, sponsor_id FROM clip_hits WHERE clip_id = ? "
                        "ORDER BY weight DESC, segment_id", (clip_id,))
    vp = Viewpoint(row["x"], row["y"], row["heading_deg"], row["method"], row["error_deg"], row["fov_deg"])
    ids = {s["name"] for s in config.SPONSORS}
    banners = len({s.get("sponsor") for s in row["scan"].get("sponsors") or () if s.get("sponsor") in ids})
    return {
        "clip_id": clip_id, "zone": row["zone"], "x": vp.x, "y": vp.y, "heading_deg": vp.heading_deg, "method": vp.method,
        "error_deg": vp.error_deg, "banners_seen": banners, "rays": cast_rays(vp, venue),
        "hits": [{**h, "segment": segments[h["segment_id"]].label} for h in hits], "saw": _saw(row, hits, segments),
        "position": _position(vp.method, vp.error_deg, banners), "source": row["source"],
        "thumb_url": f"/api/venue/clips/{clip_id}/thumb" if _frame(row) else None,
    }


@router.get("/api/venue/clips/{clip_id}/thumb", response_class=FileResponse)
def get_clip_thumb(clip_id: str) -> FileResponse:
    """A frame of a clip whose fan chose at least "Artist may use"."""
    path = _frame(_one_clip(clip_id))
    if path is None:
        raise HTTPException(404, "No picture for that clip.")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})


@router.post("/api/venue/estimate", response_model=EstimateOut)
def post_estimate(body: EstimateIn) -> dict:
    """What a sponsor's banner would get at a hypothetical position. Writes nothing."""
    _sponsor(body.sponsor_id)
    m = model()
    others = list(m.actual.values()) + list(_banners("planned").values())
    return {**estimate(m, body.sponsor_id, body.x, body.y, body.facing_deg),
            "taken_by": taken_by(body.x, body.y, m.actual[body.sponsor_id].width_m, body.sponsor_id, others)}


@router.get("/api/venue/suggestions", response_model=SuggestionsOut)
def get_suggestions() -> dict:
    """The best free mount point per sponsor, and once a challenge that would help more than a move."""
    return suggestions(model(), _banners("planned"))


@router.put("/api/venue/planned/{sponsor_id}", response_model=BannerOut)
def put_planned(sponsor_id: str, body: PlannedIn) -> dict:
    """Save a planned position. The actual one never changes."""
    _sponsor(sponsor_id)
    m = model()
    if body.mount_point is not None:
        mount = m.venue.mount(body.mount_point)
        if mount is None:
            raise HTTPException(422, f"No mount point {body.mount_point!r}.")
        x, y, facing, segment = mount.x, mount.y, mount.facing_deg, m.venue.segment(mount.segment_id)
    else:
        i, x, y, distance = nearest_on_walls(m.venue.segments, body.x, body.y)
        segment, facing = m.venue.segments[i], body.facing_deg % 360.0
        if distance > ON_WALL_M:
            raise HTTPException(422, f"A banner hangs on a wall: the nearest one is {distance:.1f} m away.")
        if abs(float(wrap(facing - segment.facing_deg))) >= 90:
            raise HTTPException(422, "The banner must face into the room.")
    width = m.actual[sponsor_id].width_m
    others = list(m.actual.values()) + list(_banners("planned").values())
    other = taken_by(x, y, width, sponsor_id, others)
    if other:
        raise HTTPException(409, f"The {_short(other)} banner hangs there. Pick another spot.")
    b = Banner(sponsor_id, round(x, 2), round(y, 2), facing, segment.id, body.mount_point, width)
    with db.transaction() as conn:
        conn.execute("DELETE FROM banner_placements WHERE show_id = ? AND sponsor_id = ? AND kind = 'planned'", (SHOW_ID, sponsor_id))
        db.insert("banner_placements", {"show_id": SHOW_ID, "kind": "planned", "updated_at": db.now_iso(), **b.__dict__}, conn=conn)
    return _banner_row(m, b, "planned")


@router.delete("/api/venue/planned")
def delete_planned() -> dict:
    """Back to the actual layout."""
    n = db.execute("DELETE FROM banner_placements WHERE show_id = ? AND kind = 'planned'", (SHOW_ID,))
    return {"deleted": n}
