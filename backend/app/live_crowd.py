"""Live Crowd: people in the venue as moving dots, and how many are in each location right now.

Everything here is SIMULATED. PEOPLE invented people walk around Riverside Arena (venue_layout.json) while the show
replays; no ticket, fan, clip or phone is read, and no dot stands for a real person. It shows what the organizer's live
view would look like. It only counts: no density level, no threshold, no safety alert (future work, see CLAUDE.md).

With a real crowd the source would be counts per zone (gates, Wi-Fi), never one person's position: the dots would then
be drawn from the counts.

How the simulated people move:
- Each has a spot in a zone. On the floor they shift a step or two every DRIFT_S; in the stands they keep their seat.
- Now and then (CHANGE_S on average) they choose a zone again, from shares that follow the song: PULL draws people to the
  front, strongest in the encore.
- They walk there at WALK_MPS. Between the floor and the stands they go along the cross aisle and around the side, because
  the front of the stands is a wall. Whoever is outside every zone counts under "Walkways".
- The show clock starts with the server and runs in real time, over and over. Nothing runs in the background: a request
  moves everyone up to now, at most CATCH_UP_S, so every screen that is open shows the same crowd.

- GET /api/crowd/plan   the outline, the stage and the zones
- GET /api/crowd/live   one dot per person, and the people per location with the change over the last minute
"""

from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np
from fastapi import APIRouter
from pydantic import BaseModel, Field

from . import config, venue_plan

PEOPLE = 600
SEED = 20261210
WALKWAYS = "Walkways"
STANDS = "Stands"
LOCATIONS = [*config.ZONES, WALKWAYS]

STEP_S = 0.5                 # longest simulation step
CATCH_UP_S = 90.0            # after a pause in the requests, simulate only this much (the last minute, and a bit)
TREND_S = 60                 # "more than a minute ago"
WALK_MPS = (0.9, 1.5)        # walking speed, one per person
DRIFT_MPS = 0.45             # shifting on the spot
DRIFT_S = 12.0               # on the floor: a small step this often, on average
CHANGE_S = 130.0             # a new zone this often, on average
STANDS_CHECK_S = 50.0        # in the stands nobody drifts; they only decide whether to leave
# How strongly each song draws people to the front (0 = not at all).
PULL = {"Neon Ferry": 0.5, "Glass Tide": 0.4, "Paper Comets": 0.15, "Low Orbit Love": 0.5, "Afterglow": 0.9}

ROW_M, SEAT_M = 0.9, 0.6     # the stands: rows and seats
EDGE_M = 0.35                # nobody stands closer than this to the edge of a floor zone
SPACING_M = 0.9              # people prefer a spot this far from the next person
AISLE_Y = (22.2, 22.8)       # the cross aisle between the floor and the front of the stands
SIDE_M = (1.0, 2.2)          # the way around the side of the stands, from the side wall


def zone_shares(show_second: float) -> np.ndarray:
    """The share of people who want to be in each zone (config.ZONES order) at this moment of the show."""
    song = config.song_at(show_second)
    pull = PULL.get(song["title"], 0.4) if song else 0.4
    weight = {"Front-Left": 78 * (1 + 1.2 * pull), "Front-Right": 78 * (1 + 1.2 * pull),     # floor area x how popular
              "Back-Left": 104, "Back-Right": 104, STANDS: 187 * (1 - 0.5 * pull)}
    w = np.array([weight[z] for z in config.ZONES], dtype=float)
    return w / w.sum()


class Crowd:
    """PEOPLE simulated people. at(now) moves them up to `now` (seconds on any steady clock)."""

    def __init__(self, now: float, people: int = PEOPLE, seed: int = SEED, show_second: float = 0.0):
        self.rng = np.random.default_rng(seed)
        self.venue = venue_plan.layout()
        self.polygons = [np.asarray(self.venue.zones[z], float) for z in config.ZONES]
        self.n = people
        self.started = now - show_second                       # when the show clock was at 0
        self.now = now - CATCH_UP_S                            # at() then has a full minute behind it
        self.speed = self.rng.uniform(*WALK_MPS, people)
        self.zone = self.rng.choice(len(config.ZONES), people, p=zone_shares(show_second))
        self.pos = np.full((people, 2), -99.0)
        self.target = self.pos.copy()
        for i in range(people):
            self.target[i] = self.pos[i] = self._spot(i, int(self.zone[i]))
        self.pace = self.speed.copy()
        self.route: list[list[tuple[float, float]]] = [[] for _ in range(people)]
        self.moving = np.zeros(people, dtype=bool)
        seated = self.zone == config.ZONES.index(STANDS)
        self.next_at = self.now + self.rng.exponential(np.where(seated, STANDS_CHECK_S, DRIFT_S))
        self.history: deque[tuple[int, list[int]]] = deque(maxlen=TREND_S + 1)

    # -- time -------------------------------------------------------------------------------------
    def show_second(self, now: float) -> float:
        return float((now - self.started) % config.SHOW["duration_s"])

    def at(self, now: float) -> "Crowd":
        if now - self.now > CATCH_UP_S:
            self.next_at += now - CATCH_UP_S - self.now        # nobody watched: skip the time in between
            self.now = now - CATCH_UP_S
            self.history.clear()
        while now - self.now > 1e-6:
            self._step(min(STEP_S, now - self.now))
            second = int(self.now)
            if not self.history or self.history[-1][0] != second:
                self.history.append((second, self.counts()))
        return self

    def _step(self, dt: float) -> None:
        self.now += dt
        away = self.target - self.pos
        left = np.hypot(away[:, 0], away[:, 1])
        reach = self.pace * dt
        there = self.moving & (left <= reach)
        walk = self.moving & ~there
        self.pos[walk] += away[walk] / left[walk, None] * reach[walk, None]
        for i in np.flatnonzero(there):
            self.pos[i] = self.target[i]
            if self.route[i]:
                self.target[i] = self.route[i].pop(0)
            else:
                self.moving[i] = False
                stands = config.ZONES[self.zone[i]] == STANDS
                self.next_at[i] = self.now + self.rng.exponential(STANDS_CHECK_S if stands else DRIFT_S)
        for i in np.flatnonzero(~self.moving & (self.next_at <= self.now)):
            self._decide(int(i))

    # -- decisions --------------------------------------------------------------------------------
    def _decide(self, i: int) -> None:
        here = int(self.zone[i])
        stands = config.ZONES[here] == STANDS
        check = STANDS_CHECK_S if stands else DRIFT_S
        if self.rng.random() < check / CHANGE_S:
            zone = int(self.rng.choice(len(config.ZONES), p=zone_shares(self.show_second(self.now))))
            if zone != here:
                self._walk(i, zone)
                return
        if stands:
            self.next_at[i] = self.now + self.rng.exponential(check)
            return
        steps = self.pos[i] + self.rng.normal(0, 0.9, (6, 2))
        steps = steps[self._on_floor(here, steps)]
        if len(steps):
            self.target[i] = self._roomiest(i, steps)
            self.pace[i] = DRIFT_MPS
            self.moving[i] = True
        else:
            self.next_at[i] = self.now + self.rng.exponential(check)

    def _walk(self, i: int, zone: int) -> None:
        spot = self._spot(i, zone)
        from_stands, to_stands = (config.ZONES[z] == STANDS for z in (int(self.zone[i]), zone))
        route = [spot]
        if from_stands != to_stands:                           # around the front wall of the stands
            width = self.venue.width_m
            x, _ = self.pos[i]
            floor_x, row_y = (spot[0], self.pos[i][1]) if from_stands else (x, spot[1])
            side = self.rng.uniform(*SIDE_M)
            side = side if (x + spot[0]) / 2 < width / 2 else width - side
            aisle = self.rng.uniform(*AISLE_Y)
            turn = (float(np.clip(floor_x + np.sign(side - floor_x) * 2, 3.5, width - 3.5)), aisle)
            route = [(side, row_y), (side, aisle), turn, spot] if from_stands else [turn, (side, aisle), (side, row_y), spot]
        self.zone[i] = zone
        self.target[i], self.route[i] = route[0], [tuple(p) for p in route[1:]]
        self.pace[i] = self.speed[i]
        self.moving[i] = True

    # -- spots ------------------------------------------------------------------------------------
    def _on_floor(self, zone: int, p: np.ndarray) -> np.ndarray:
        """Inside the zone, and not right at its edge."""
        ok = np.ones(len(p), dtype=bool)
        for dx, dy in ((-EDGE_M, 0), (EDGE_M, 0), (0, -EDGE_M), (0, EDGE_M)):
            ok &= venue_plan.inside(self.polygons[zone], p[:, 0] + dx, p[:, 1] + dy)
        return ok

    def _spot(self, i: int, zone: int) -> tuple[float, float]:
        """A place to stand (on the floor, rather near the stage) or a seat (in the stands), away from the others."""
        poly = self.polygons[zone]
        (x0, y0), (x1, y1) = poly.min(axis=0), poly.max(axis=0)
        if config.ZONES[zone] == STANDS:
            rows, seats = int((y1 - y0 - 0.6) // ROW_M) + 1, int((x1 - x0 - 1.0) // SEAT_M) + 1
            free = np.column_stack([x0 + 0.5 + self.rng.integers(0, seats, 12) * SEAT_M,
                                    y0 + 0.5 + self.rng.integers(0, rows, 12) * ROW_M])
        else:
            free = np.empty((0, 2))
            while not len(free):
                p = np.column_stack([self.rng.uniform(x0, x1, 12), self.rng.uniform(y0, y1, 12)])
                free = p[self._on_floor(zone, p)]
        x, y = self._roomiest(i, free)
        return float(x), float(y)

    def _roomiest(self, i: int, spots: np.ndarray) -> np.ndarray:
        """The spot with the most room around it; with enough room everywhere, the one nearest the stage."""
        d = np.hypot(spots[:, 0, None] - self.target[None, :, 0], spots[:, 1, None] - self.target[None, :, 1])
        d[:, i] = np.inf
        room = np.minimum(d.min(axis=1), SPACING_M)
        return spots[int(np.argmax(room - 0.02 * (spots[:, 1] - spots[:, 1].min())))]

    # -- what the organizer sees ------------------------------------------------------------------
    def locations(self) -> np.ndarray:
        """Where each person is: an index into LOCATIONS, from the position (someone walking through a zone is in it)."""
        where = np.full(self.n, len(LOCATIONS) - 1)
        for k, poly in enumerate(self.polygons):
            where[venue_plan.inside(poly, self.pos[:, 0], self.pos[:, 1])] = k
        return where

    def counts(self) -> list[int]:
        return np.bincount(self.locations(), minlength=len(LOCATIONS)).tolist()

    def changes(self) -> list[int] | None:
        """People per location against a minute ago; None until there is a minute to compare with."""
        if not self.history or int(self.now) - self.history[0][0] < TREND_S:
            return None
        return [a - b for a, b in zip(self.counts(), self.history[0][1])]


_lock = threading.Lock()
_crowd: Crowd | None = None


def live(now: float | None = None) -> dict:
    """The crowd now. One crowd per server process, shared by every screen."""
    global _crowd
    now = time.monotonic() if now is None else now
    with _lock:
        if _crowd is None:
            _crowd = Crowd(now)
        crowd = _crowd.at(now)
        where, counts, changes = crowd.locations(), crowd.counts(), crowd.changes()
        second = crowd.show_second(crowd.now)
        song = config.song_at(second)
        return {
            "simulated": True, "show_second": round(second, 1), "song": song["title"] if song else None,
            "people": crowd.n,
            "locations": [{"name": name, "people": counts[k], "change_1m": changes[k] if changes else None}
                          for k, name in enumerate(LOCATIONS)],
            "dots": [[x, y, k] for (x, y), k in zip(np.round(crowd.pos, 2).tolist(), where.tolist())],
        }


def plan() -> dict:
    venue = venue_plan.layout()
    zones = [{"name": z, "polygon": venue.zones[z], "cx": round(venue.center(z)[0], 2), "cy": round(venue.center(z)[1], 2)}
             for z in config.ZONES]
    return {"name": venue.name, "outline": venue.outline, "stage": venue.stage["polygon"], "zones": zones,
            "walkways": WALKWAYS}


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
router = APIRouter(tags=["live crowd (simulated)"])


class CrowdZone(BaseModel):
    name: str
    polygon: list[list[float]]
    cx: float
    cy: float


class CrowdPlan(BaseModel):
    name: str
    outline: list[list[float]] = Field(description="Meters, the stage at the top.")
    stage: list[list[float]]
    zones: list[CrowdZone]
    walkways: str = Field(description="The name of everything inside the venue that is not a zone.")


class CrowdLocation(BaseModel):
    name: str
    people: int
    change_1m: int | None = Field(description="Against a minute ago.")


class LiveCrowd(BaseModel):
    simulated: bool = Field(description="Always true: the people are invented.")
    show_second: float = Field(description="The replayed show clock, in real time.")
    song: str | None
    people: int
    locations: list[CrowdLocation]
    dots: list[tuple[float, float, int]] = Field(description="One per person, always in the same order: x, y in meters, "
                                                             "and the index of the location they are in.")


@router.get("/api/crowd/plan", response_model=CrowdPlan, summary="The venue's outline, stage and zones")
def get_plan() -> dict:
    return plan()


@router.get("/api/crowd/live", response_model=LiveCrowd, summary="Simulated people in the venue, now")
def get_live() -> dict:
    return live()
