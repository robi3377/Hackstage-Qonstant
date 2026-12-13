"""Demo tools, all simulated: the live demo tick and the bandit-vs-random simulation.

- POST /api/demo/live-tick   A few simulated fans (the seed's AG-SIM tickets) look at their phones:
  1. fans who took a challenge in an earlier tick film it now (a virtual clip, "simulated (no video)",
     inside the challenge's window, through the same insert as the seed; then the real
     challenges.on_clip_available: the challenge completes, Show Pulse updates, the gap closes),
     or give up on it, or wait;
  2. then `fans` of them get offers from the real matcher (challenges.offers_for: TF-IDF, Thompson
     sampling, caps) and take or ignore each one, following the simulated behavior in matcher.py
     (favorite songs, eagerness, each challenge's hidden appeal and difficulty).
  So the organizer's charts move during a pitch. Every tick is numbered, and tick N always makes the
  same choices on the same data (its randomness is seeded by N). Real fans are never touched.
- GET /api/demo/bandit-simulation   The matcher vs random assignment on simulated shows (matcher.compare):
  the seeded fans with what the seed has them film, one gap challenge per zone and intense section.
  Computed once per server process.
"""

from __future__ import annotations

import random
import statistics
import threading
import uuid
from functools import lru_cache

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from . import challenges, config, db, fanlink, matcher, rewards, seed, venue_plan

SIM_ROUNDS = 10
SIM_RUNS = 40
LIVE_DROP_CHANCE = 0.35      # a fan who did not film a taken challenge this tick gives up on it this often
_NAMESPACE = uuid.UUID("6f1f0b8e-3c1a-4c55-9a77-a1f7e2c0d002")
_tick_lock = threading.Lock()


def _where(profile: dict) -> str:
    return f"Simulated fan in {profile['zone']}"


def sim_fan(profile: dict, tokens: tuple[str, ...] = ()) -> matcher.SimFan:
    return matcher.SimFan(profile["ticket_code"], profile["zone"], tuple(profile["favorites"]), profile["eagerness"],
                          profile["skill"], tokens)


def sim_challenge(row: dict) -> matcher.SimChallenge:
    """A challenge row with its hidden traits (only the simulated fans' behavior uses them)."""
    sponsor = row["sponsor"] if row["source"] == "sponsor" else None
    key = row["gap_key"] or row["title"]
    appeal, feasibility = matcher.hidden_traits(key, row["song"] or "", row["section"] or "", sponsor=sponsor)
    return matcher.SimChallenge(str(row["id"]), row["zone"], row["song"] or "", row["section"] or "", sponsor,
                                float(row["gap_score"] or 0.0), appeal, feasibility, is_gap=row["source"] == "show_pulse")


# ---------------------------------------------------------------------------
# Live tick
# ---------------------------------------------------------------------------
def _next_tick() -> int:
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'live_tick'").fetchone()
        n = int(row["value"]) + 1 if row else 1
        conn.execute("INSERT INTO meta(key, value) VALUES ('live_tick', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(n),))
    return n


def _open_gaps() -> int:
    return db.query_one("SELECT COUNT(*) AS n FROM challenges WHERE status = 'active' AND source = 'show_pulse'")["n"]


def _film(n: int, k: int, profile: dict, row: dict, rng: random.Random) -> str | None:
    """A virtual clip of the challenge's moment from the fan's zone. Returns its id (None without a window)."""
    if row["window_start_s"] is None or row["window_end_s"] is None:
        return None
    ws, we = float(row["window_start_s"]), float(row["window_end_s"])
    dur = round(rng.uniform(6.0, max(6.0, min(10.0, we - ws - 1))), 1)
    start = round(rng.uniform(ws, max(ws, we - dur)), 1)
    item = {"id": uuid.uuid5(_NAMESPACE, f"live/{n}/{k}/{profile['ticket_code']}/{row['id']}").hex,
            "index": 100_000 + n * 100 + k, "zone": profile["zone"], "start_s": start, "duration_s": dur}
    seed.insert_virtual_clip(item, profile)
    return item["id"]


def live_tick(fans: int = 4) -> dict:
    with _tick_lock:
        profiles = [p for p in seed.ensure_simulated_fans() if not seed.is_held(p)]
        n = _next_tick()
        rng = random.Random(f"afterglow-live:{n}")
        ts_rng = random.Random(f"afterglow-live-ts:{n}")
        before = _open_gaps()
        events: list[dict] = []
        k = 0

        def note(kind: str, profile: dict, row: dict, **extra) -> None:
            events.append({"kind": kind, "fan": _where(profile), "challenge_id": row["id"], "challenge": row["title"],
                           "sponsored": row["source"] == "sponsor", **extra})

        # 1. fans who took a challenge earlier film it now, give up, or wait
        for p in profiles:
            for cid, st in sorted(challenges.fan_states(p["fan_id"]).items()):
                if not st.open_taken:
                    continue
                row = db.get("challenges", "id", cid)
                if row is None:
                    continue
                ch = sim_challenge(row)
                if rng.random() < matcher.complete_probability(sim_fan(p), ch):
                    k += 1
                    clip_id = _film(n, k, p, row, rng)
                    if clip_id is None:
                        continue
                    challenges.on_clip_available(clip_id)
                    venue_plan.on_clip_available(clip_id)
                    after = db.get("challenges", "id", cid)
                    pts = rewards.challenge_points(p["fan_id"], cid)
                    note("completed", p, row, gap_closed=row["source"] == "show_pulse" and after["status"] == "closed",
                         points=pts.amount if pts else 0)
                elif rng.random() < LIVE_DROP_CHANCE:
                    challenges.dismiss(cid, fanlink._load_fan(p["fan_id"]))
                    note("dropped", p, row)

        # 2. some fans look at their offers
        ready = [p for p in profiles if rewards.cap_left(p["fan_id"]) > 0]
        chosen: list[dict] = []
        while ready and len(chosen) < fans:
            p = rng.choices(ready, weights=[q["eagerness"] for q in ready])[0]
            ready.remove(p)
            chosen.append(p)
        for p in chosen:
            fan = fanlink._load_fan(p["fan_id"])
            states = challenges.offers_for(fan, rng=ts_rng)
            for cid, st in sorted(states.items()):
                if not st.offer:
                    continue
                row = db.get("challenges", "id", cid)
                if row is None or row["status"] != "active":
                    continue
                if rng.random() < matcher.accept_probability(sim_fan(p), sim_challenge(row)):
                    try:
                        challenges.accept(cid, fan)
                        note("accepted", p, row)
                    except HTTPException as exc:          # a cap: the fan has enough open challenges
                        note("capped", p, row, reason=exc.detail)
                elif rng.random() < matcher.NOT_FOR_ME:
                    challenges.dismiss(cid, fan)
                    note("not_for_me", p, row)
                else:
                    db.insert("challenge_events", {"challenge_id": cid, "fan_id": p["fan_id"], "event": "expired",
                                                   "created_at": db.now_iso(), "detail": db.dumps({"simulated": "ignored"})})
                    note("ignored", p, row)
        challenges.sync()
        return {"tick": n, "fans": [_where(p) for p in chosen], "events": events,
                "open_gaps_before": before, "open_gaps_after": _open_gaps(), "simulated": True,
                "note": "Simulated fans following simulated behavior; the matcher, the clips' path through Show "
                        "Pulse and the challenge rules are the real ones."}


# ---------------------------------------------------------------------------
# Bandit vs random
# ---------------------------------------------------------------------------
def sim_fans() -> list[matcher.SimFan]:
    """The seeded fans (not the held one), each with a document of what the seed has them film."""
    filmed: dict[str, list[dict]] = {}
    for item in seed.virtual_plan():
        sec = config.section_at(item["start_s"] + item["duration_s"] / 2)
        if sec:
            filmed.setdefault(item["ticket_code"], []).append(
                {"song": sec["song"], "section": sec["section"], "encore": sec["encore"]})
    return [sim_fan(p, matcher.fan_tokens(p["zone"], filmed.get(p["ticket_code"], ())))
            for p in seed.fan_profiles() if not seed.is_held(p)]


def sim_challenges() -> list[matcher.SimChallenge]:
    """A gap challenge for every zone in every intense section (top half by the simulated show's energy)."""
    energy = {(s["song"], s["section"]): statistics.mean(seed.show_energy(t + 0.5) for t in range(s["start_s"], s["end_s"]))
              for s in config.song_sections()}
    cut = statistics.median(energy.values())
    out = []
    for (song, section), e in energy.items():
        if e < cut:
            continue
        for zone in config.ZONES:
            key = f"{zone}|{song}|{section}"
            appeal, feasibility = matcher.hidden_traits(key, song, section)
            out.append(matcher.SimChallenge(key, zone, song, section, None, round(e, 3), appeal, feasibility))
    return out


_sim_lock = threading.Lock()


def bandit_simulation(rounds: int = SIM_ROUNDS, runs: int = SIM_RUNS) -> dict:
    """The same result every time, so it is computed once per process; the lock keeps two page loads from
    computing it side by side (it is heavy on the CPU and would slow every other request down)."""
    with _sim_lock:
        return _bandit_simulation(rounds, runs)


def warm_up() -> None:
    """Compute the simulation in the background at server start (scripts/run.sh sets AFTERGLOW_WARMUP=1)."""
    threading.Thread(target=bandit_simulation, name="warm-up", daemon=True).start()


@lru_cache(maxsize=4)
def _bandit_simulation(rounds: int, runs: int) -> dict:
    fans, chs = sim_fans(), sim_challenges()
    result = matcher.compare(fans, chs, rounds=rounds, runs=runs, policies=("thompson", "relevance", "random"))
    return {
        **result,
        "fans": len(fans),
        "simulated": True,
        "assumptions": {
            "rounds": f"{rounds} rounds (waves of challenges during the show); {runs} simulated shows per policy",
            "attention": f"each round a fan looks at the app with chance {matcher.LOOK_CHANCE} and sees up to "
                         f"{matcher.MAX_OFFERS} offers; at most {matcher.MAX_OPEN} taken at a time",
            "taste": f"fans take challenges in their two favorite songs {matcher.FAVORITE_SONG / matcher.OTHER_SONG:.1f}x "
                     "as often; the seed has them film those songs more, which is what TF-IDF sees",
            "difficulty": "every challenge has a hidden appeal and difficulty, mostly shared by its song and "
                          "section kind; a few moments are close to impossible to film",
            "passing": f"{round(matcher.NOT_FOR_ME * 100)}% of passed-on offers are 'Not for me' (never shown "
                       "again); the rest can come back later",
        },
        "note": "Simulated: fans and their behavior are invented. It shows what the matching method does under "
                "these assumptions; it is not a measured result.",
    }


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class TickEvent(BaseModel):
    kind: str = Field(description="accepted, ignored, not_for_me, capped, completed or dropped.")
    fan: str = Field(description="Which simulated fan, by zone only.")
    challenge_id: int
    challenge: str
    sponsored: bool
    gap_closed: bool | None = None
    points: int | None = None
    reason: str | None = None


class TickOut(BaseModel):
    tick: int
    fans: list[str]
    events: list[TickEvent]
    open_gaps_before: int
    open_gaps_after: int
    simulated: bool
    note: str


class SimPolicy(BaseModel):
    label: str
    mean: list[float] = Field(description="Gaps closed so far, after each round (mean over the runs).")
    p10: list[float]
    p90: list[float]
    final_share: float
    shown: float
    accepted: float
    completed: float


class SimOut(BaseModel):
    gaps: int
    fans: int
    rounds: int
    runs: int
    policies: dict[str, SimPolicy]
    assumptions: dict[str, str]
    simulated: bool
    note: str


router = APIRouter(tags=["demo (simulated)"])


@router.post("/api/demo/live-tick", response_model=TickOut)
def post_live_tick(fans: int = Query(4, ge=1, le=12, description="How many simulated fans look at their offers.")):
    """Simulated fans take, ignore and film challenges through the real matcher, so the charts move."""
    return live_tick(fans)


@router.get("/api/demo/bandit-simulation", response_model=SimOut)
def get_bandit_simulation() -> dict:
    """Matcher (TF-IDF + Thompson sampling) vs random assignment on simulated shows. Simulated."""
    return bandit_simulation()
