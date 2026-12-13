"""Challenge Matcher: turns Show Pulse gaps into fan challenges and picks which ones each fan sees.

Challenges
- sync(): every Show Pulse gap without an active challenge gets one, e.g. "Glass Tide chorus 1,
  from Back-Left, 20 s" (the gap's focus window). An active gap challenge whose gap is gone is
  closed: "covered" (filmed), or "not_a_gap" (no longer among the show's intense moments). Runs
  whenever a clip becomes available (pipeline.py), after the seed, and before lists.
- Sponsored challenges (POST /api/challenges/sponsored): a sponsor's moment (a song section), any
  zone or one, a reward per clip and a points budget; labeled "Sponsored". Several fans can do one.
  It closes ("budget") when the budget cannot pay another reward. Fans' points still count toward
  their 500-point cap.

Matching (offers_for, algorithms in matcher.py)
- A signed-in fan is offered open challenges they can do (their zone, or any zone), ranked by TF-IDF
  relevance to what they filmed x a Thompson-sampled completion rate x the gap's importance.
- Caps: at most matcher.MAX_OFFERS offers at once, matcher.MAX_OPEN taken and not yet filmed, and
  no offers (and no taking) once the ticket has earned its 500 points.
- Each offer is a "shown" event (with why it was picked). Not taken within OFFER_TTL_S, it lapses
  ("expired") and may come back after OFFER_COOLDOWN_S. "Not for me" ("dismissed") removes it for
  good; dismissing a taken challenge drops it.
- Bandit update: these events are the arms' counts (shown, accepted, ignored = expired or dismissed
  before taking, completed, dropped = dismissed after taking).

Completing
- A clip completes a challenge when it is the fan's own, available, counts for anonymous show totals
  (Clip Passport), is useful (Moment Scan quality >= show_pulse.USEFUL_QUALITY), was uploaded after
  the challenge was posted, is filmed from the challenge's zone (any zone if it has none) and covers
  at least show_pulse.MIN_COVER_S seconds of its window. When such a clip becomes available, the
  challenges its fan took are completed automatically. A fan who took a challenge can still complete
  it after someone else covered the gap. Gap reward: 20 + 30 x gap importance points.

The demo show is over, so fans pick "When was it filmed?" on the fan page (simulated time) to place
a clip inside a challenge's window.

- GET  /api/challenges                   no token: every open challenge (organizer). With a fan's
                                         token: the fan's offers and the challenges they took.
- GET  /api/challenges/summary           funnel, caps, what the bandit learned, sponsor budgets
- POST /api/challenges/{id}/accept       take it
- POST /api/challenges/{id}/dismiss      "Not for me" (an offer) or drop it (a taken one)
- POST /api/challenges/{id}/complete     {"clip_id": ...}
- POST /api/challenges/sponsored         create a sponsored challenge
"""

from __future__ import annotations

import json
import logging
import random
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from . import config, db, fanlink, matcher, rewards, show_pulse

log = logging.getLogger("afterglow.challenges")

BASE_REWARD = 20
GAP_REWARD = 30
OFFER_TTL_S = 300            # an offer not taken within 5 minutes lapses ...
OFFER_COOLDOWN_S = 600       # ... and may be offered again 10 minutes later
SPONSOR_COLORS = {s["name"]: s["color"] for s in config.SPONSORS}
CLOSED_REASONS = {"covered": "Filmed: the gap is covered", "not_a_gap": "No longer a gap",
                  "budget": "Sponsor budget used up", "manual": "Closed"}

_sync_lock = threading.Lock()
_offer_lock = threading.Lock()
_complete_lock = threading.Lock()
_rng = random.Random()       # Thompson sampling draws (tests may replace it with a seeded one)


def _mmss(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _age_s(iso: str, now: datetime) -> float:
    return (now - datetime.fromisoformat(iso)).total_seconds()


def reward_for(score: float) -> int:
    return BASE_REWARD + round(GAP_REWARD * max(0.0, min(1.0, score)))


def _texts(gap: dict) -> tuple[str, str]:
    start, end = gap["focus_start_s"], gap["focus_end_s"]
    title = f"{gap['label']}, from {gap['zone']}, {end - start} s"
    description = (
        f"Nobody in {gap['zone']} has filmed {gap['label']} yet. Film at least {show_pulse.MIN_COVER_S} seconds "
        f"of it from {gap['zone']}, between {_mmss(start)} and {_mmss(end)} into the show.")
    return title, description


# ---------------------------------------------------------------------------
# Gaps -> challenges
# ---------------------------------------------------------------------------
def sync(pulse: dict | None = None) -> dict:
    """Open a challenge for every uncovered gap and close the ones whose gap is gone."""
    pulse = show_pulse.compute() if pulse is None else pulse
    gaps = {g["key"]: g for g in pulse["gaps"]}
    high = {(m["song"], m["section"]) for m in pulse.get("moments", ()) if m["high"]}
    created = closed = 0
    now = db.now_iso()
    with _sync_lock, db.transaction() as conn:
        active = db.query_all("SELECT id, gap_key FROM challenges WHERE status = 'active' AND source = 'show_pulse'",
                              conn=conn)
        open_keys = set()
        for ch in active:
            if ch["gap_key"] in gaps:
                open_keys.add(ch["gap_key"])
                continue
            parts = (ch["gap_key"] or "").split("|")
            reason = "covered" if len(parts) == 3 and (parts[1], parts[2]) in high else "not_a_gap"
            closed += conn.execute("UPDATE challenges SET status = 'closed', closed_reason = ?, updated_at = ? "
                                   "WHERE id = ?", (reason, now, ch["id"])).rowcount
        for key, g in gaps.items():
            if key in open_keys:
                continue
            title, description = _texts(g)
            # OR IGNORE: another process may have opened it a moment ago (unique index on active gap_key).
            created += conn.execute(
                "INSERT OR IGNORE INTO challenges (title, description, zone, song, section, window_start_s, "
                "window_end_s, gap_score, reward_points, status, source, gap_key, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 'show_pulse', ?, ?, ?)",
                (title, description, g["zone"], g["song"], g["section"], g["focus_start_s"], g["focus_end_s"],
                 g["score"], reward_for(g["score"]), key, now, now)).rowcount
    return {"created": created, "closed": closed, "active": len(gaps)}


def _window(challenge: dict) -> tuple[float, float]:
    """The challenge's show-time window; manual and sponsor challenges may have none (the whole show)."""
    start, end = challenge["window_start_s"], challenge["window_end_s"]
    return (0.0 if start is None else start, float(config.SHOW["duration_s"]) if end is None else end)


def _covered(clip: show_pulse.PulseClip, challenge: dict) -> int:
    start, end = _window(challenge)
    zone = challenge["zone"] or clip.zone            # no zone: any zone counts
    return show_pulse.covered_seconds(clip, zone, start, end)


def covers(clip: show_pulse.PulseClip, challenge: dict) -> bool:
    return clip.useful and _covered(clip, challenge) >= show_pulse.MIN_COVER_S


def _pulse_clip(clip_id: str) -> show_pulse.PulseClip | None:
    return next((c for c in show_pulse.load_clips() if c.id == clip_id), None)


# ---------------------------------------------------------------------------
# Events: the fan's state per challenge, and the bandit's counts
# ---------------------------------------------------------------------------
@dataclass
class FanState:
    """What one fan did with one challenge."""

    accepted: bool = False
    completed: bool = False
    dismissed: bool = False
    offer: dict | None = None            # the pending "shown" event, if the offer is still open
    last_shown: dict | None = None
    expired_at: str | None = None
    clip_id: str | None = None

    @property
    def done(self) -> bool:               # never offered again
        return self.accepted or self.completed or self.dismissed

    @property
    def open_taken(self) -> bool:
        return self.accepted and not self.completed and not self.dismissed

    @property
    def status(self) -> str:
        if self.completed:
            return "completed"
        if self.accepted:
            return "dropped" if self.dismissed else "accepted"
        return "dismissed" if self.dismissed else "new"


def _events(fan_id: int | None = None) -> list[dict]:
    if fan_id is None:
        return db.query_all("SELECT * FROM challenge_events ORDER BY id")
    return db.query_all("SELECT * FROM challenge_events WHERE fan_id = ? ORDER BY id", (fan_id,))


def fan_states(fan_id: int) -> dict[int, FanState]:
    states: dict[int, FanState] = {}
    for e in _events(fan_id):
        st = states.setdefault(e["challenge_id"], FanState())
        kind = e["event"]
        if kind == "shown":
            st.last_shown = e
            st.offer = None if st.done else e
        elif kind == "expired":
            st.offer, st.expired_at = None, e["created_at"]
        elif kind == "accepted":                 # taking it after a "Not for me" undoes the dismissal
            st.accepted, st.dismissed, st.offer = True, False, None
        elif kind == "completed":
            st.completed, st.clip_id, st.offer = True, e["clip_id"], None
        elif kind == "dismissed":
            st.dismissed, st.offer = True, None
    return states


def arm_stats(events: list[dict] | None = None) -> dict[int, matcher.ArmStats]:
    """The bandit's counts per challenge, from every fan's events."""
    events = _events() if events is None else events
    stats: dict[int, matcher.ArmStats] = {}
    taken: set[tuple[int, int]] = set()          # accepted
    finished: set[tuple[int, int]] = set()       # completed or dropped
    passed: set[tuple[int, int]] = set()         # "Not for me" before taking it
    for e in events:
        s = stats.setdefault(e["challenge_id"], matcher.ArmStats())
        pair = (e["challenge_id"], e["fan_id"])
        kind = e["event"]
        if kind == "shown":
            matcher.record(s, "shown")
        elif kind == "accepted" and pair not in taken:
            taken.add(pair)
            matcher.record(s, "accepted")
        elif kind == "completed" and pair not in finished:
            finished.add(pair)
            matcher.record(s, "completed")
        elif kind == "expired" and pair not in taken:
            matcher.record(s, "ignored")
        elif kind == "dismissed":
            if pair in taken and pair not in finished:
                finished.add(pair)
                matcher.record(s, "dropped")
            elif pair not in taken and pair not in passed:
                passed.add(pair)
                matcher.record(s, "ignored")
    return stats


def _family(row: dict) -> str:
    return matcher.family_key(row["song"], row["section"], row["sponsor"] if row["source"] == "sponsor" else None)


def _tokens(row: dict) -> tuple[str, ...]:
    return matcher.challenge_tokens(zone=row["zone"], song=row["song"], section=row["section"],
                                    sponsor=row["sponsor"], encore=row["song"] == config.SETLIST[-1]["title"])


def _candidate(row: dict) -> matcher.Candidate:
    return matcher.Candidate(row["id"], _tokens(row), float(row["gap_score"] or 0.0), _family(row))


def token_names() -> dict[str, str]:
    names = {f"zone:{matcher._slug(z)}": z for z in config.ZONES}
    names.update({f"song:{matcher._slug(s['title'])}": s["title"] for s in config.SETLIST})
    names.update({f"sponsor:{matcher._slug(s['name'])}": s["name"] for s in config.SPONSORS})
    return names


def fan_document(fan: dict) -> tuple[str, ...]:
    """The fan's TF-IDF document: their zone and what their available clips filmed."""
    rows = db.query_all("SELECT show_offset_s, duration_s, song, scan_json FROM clips WHERE fan_id = ? "
                        "AND status = 'available' AND show_offset_s IS NOT NULL", (fan["id"],))
    filmed = []
    for r in rows:
        mid = r["show_offset_s"] + (r["duration_s"] or 0) / 2
        sec = config.section_at(mid)
        scan = db.loads(r["scan_json"], {}) or {}
        filmed.append({"song": r["song"] or (sec and sec["song"]), "section": sec and sec["section"],
                       "encore": bool(sec and sec["encore"]),
                       "sponsors": [s.get("sponsor") for s in scan.get("sponsors") or () if s.get("sponsor")]})
    return matcher.fan_tokens(fan.get("zone"), filmed)


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------
def spent(challenge_id: int) -> int:
    row = db.query_one("SELECT COALESCE(SUM(amount), 0) AS n FROM points WHERE challenge_id = ? AND reason = ?",
                       (challenge_id, rewards.REASON_CHALLENGE))
    return int(row["n"])


def budget_left(row: dict) -> int | None:
    if row["budget_points"] is None:
        return None
    return max(0, int(row["budget_points"]) - spent(row["id"]))


def _payable(row: dict) -> bool:
    left = budget_left(row)
    return left is None or left >= row["reward_points"]


def _eligible(row: dict, fan: dict) -> bool:
    return row["zone"] is None or row["zone"] == fan.get("zone")


# ---------------------------------------------------------------------------
# Matching: which challenges a fan sees
# ---------------------------------------------------------------------------
def offers_for(fan: dict, *, now: datetime | None = None, rng: random.Random | None = None) -> dict[int, FanState]:
    """Lapse stale offers, then fill the fan's free offer slots with the matcher. Returns the fan's states."""
    now = now or _now()
    rng = rng or _rng
    with _offer_lock:
        states = fan_states(fan["id"])
        rows = {r["id"]: r for r in db.query_all("SELECT * FROM challenges WHERE status != 'draft'")}
        active = {cid: r for cid, r in rows.items() if r["status"] == "active"}
        for cid, st in states.items():          # lapse stale offers (a closed challenge's offer just goes away)
            if st.offer and cid in active and _age_s(st.offer["created_at"], now) > OFFER_TTL_S:
                db.insert("challenge_events", {"challenge_id": cid, "fan_id": fan["id"], "event": "expired",
                                               "created_at": now.isoformat()})
                st.offer, st.expired_at = None, now.isoformat()
        current = [cid for cid, st in states.items() if st.offer and cid in active]
        open_taken = sum(1 for cid, st in states.items() if st.open_taken and cid in active)
        slots = matcher.offer_slots(len(current), open_taken, rewards.cap_left(fan["id"]))
        if not slots:
            return states
        pool = []
        for cid, r in active.items():
            st = states.get(cid)
            if not _eligible(r, fan) or not _payable(r):
                continue
            if st and (st.done or st.offer or (st.expired_at and _age_s(st.expired_at, now) < OFFER_COOLDOWN_S)):
                continue
            pool.append(r)
        if not pool:
            return states
        fan_doc = fan_document(fan)
        tfidf = matcher.TfIdf([_tokens(r) for r in active.values()] + [fan_doc])
        stats = arm_stats()
        families = matcher.family_stats([_candidate(r) for r in rows.values()], stats)   # closed ones teach too
        ranked = matcher.rank(tfidf.vector(fan_doc), [_candidate(r) for r in pool], stats, tfidf, rng,
                              "thompson", families)
        names = token_names()
        for s in ranked[:slots]:
            detail = {"policy": "thompson", "score": round(s.score, 4), "relevance": round(s.relevance, 3),
                      "sampled_rate": round(s.sampled_rate or 0.0, 3), "expected_rate": round(s.expected_rate, 3),
                      "reasons": matcher.explain(fan_doc, s.candidate.tokens, names)}
            event = {"challenge_id": s.candidate.id, "fan_id": fan["id"], "event": "shown",
                     "created_at": now.isoformat(), "detail": db.dumps(detail)}
            event["id"] = db.insert("challenge_events", event)
            st = states.setdefault(s.candidate.id, FanState())
            st.offer = st.last_shown = event
        return states


# ---------------------------------------------------------------------------
# Completing
# ---------------------------------------------------------------------------
def _complete(fan_id: int, challenge: dict, clip_id: str) -> rewards.ClipPoints:
    """Record the completion and pay the reward (once), within the sponsor's budget and the fan's cap."""
    with _complete_lock:
        with db.transaction() as conn:
            done = conn.execute("SELECT 1 FROM challenge_events WHERE fan_id = ? AND challenge_id = ? "
                                "AND event = 'completed'", (fan_id, challenge["id"])).fetchone()
            if not done:
                conn.execute("INSERT INTO challenge_events (challenge_id, fan_id, event, clip_id, created_at) "
                             "VALUES (?, ?, 'completed', ?, ?)", (challenge["id"], fan_id, clip_id, db.now_iso()))
        left = budget_left(challenge)
        reward = challenge["reward_points"] if left is None else min(challenge["reward_points"], left)
        points = rewards.award_for_challenge(fan_id, challenge["id"], challenge["title"], reward)
        left = budget_left(challenge)
        if left is not None and left < challenge["reward_points"] and challenge["status"] == "active":
            db.execute("UPDATE challenges SET status = 'closed', closed_reason = 'budget', updated_at = ? "
                       "WHERE id = ? AND status = 'active'", (db.now_iso(), challenge["id"]))
    return points


def on_clip_available(clip_id: str) -> dict:
    """After a clip becomes available: complete the challenges its fan took, then sync the gaps."""
    completed = []
    clip = db.get("clips", "id", clip_id)
    if clip and clip["fan_id"] is not None:
        pc = _pulse_clip(clip_id)
        if pc is not None:
            states = fan_states(clip["fan_id"])
            for cid, st in states.items():
                if not st.open_taken:
                    continue
                ch = db.get("challenges", "id", cid)
                if ch and clip["created_at"] >= ch["created_at"] and covers(pc, ch):
                    _complete(clip["fan_id"], ch, clip_id)
                    completed.append(cid)
    result = sync()
    return {**result, "completed": completed}


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------
class ArmOut(BaseModel):
    shown: int
    accepted: int
    ignored: int
    completed: int
    dropped: int
    expected_rate: float = Field(description="Posterior mean P(taken and filmed | shown), with the family's "
                                             "and all challenges' counts (empirical Bayes).")


class MatchOut(BaseModel):
    relevance: float = Field(description="TF-IDF cosine between the fan's filming history and the challenge.")
    sampled_rate: float = Field(description="The Thompson-sampled completion rate when it was offered.")
    expected_rate: float
    score: float
    reasons: list[str]


class ChallengeOut(BaseModel):
    id: int
    title: str
    description: str
    zone: str | None
    song: str | None
    section: str | None
    window_start_s: float | None = Field(description="Null: any time in the show (manual challenges).")
    window_end_s: float | None
    window_label: str = Field(description="When in the show, e.g. '4:27–4:47', or 'Any time'.")
    window_s: float | None
    suggested_filmed_at: str | None = Field(description="A filming time inside the window, for the demo's "
                                                        "simulated time (null when there is no window).")
    gap_score: float
    reward_points: int
    status: str = Field(description="active, or closed (see closed_reason).")
    closed_reason: str | None = Field(description="covered, not_a_gap, budget or manual.")
    closed_label: str | None
    source: str = Field(description="show_pulse (a gap), sponsor or manual.")
    sponsored: bool
    sponsor: str | None
    sponsor_color: str | None
    budget_points: int | None
    budget_left: int | None
    your_zone: bool | None = Field(default=None, description="With a token: the challenge is in the fan's zone.")
    my_status: str | None = Field(default=None, description="With a token: new (offered), accepted, completed, "
                                                            "dropped or dismissed.")
    offered: bool | None = Field(default=None, description="With a token: one of the fan's current offers.")
    reward_for_you: int | None = Field(default=None, description="With a token: what the fan would get now "
                                                                 "(the reward within their cap and the budget).")
    match: MatchOut | None = Field(default=None, description="With a token: why the matcher picked it.")
    completed_clip_id: str | None = None
    points: rewards.ClipPoints | None = None
    stats: ArmOut
    accepted_count: int
    completed_count: int
    created_at: str


class CompleteIn(BaseModel):
    clip_id: str = Field(min_length=1, max_length=64)


class SponsoredIn(BaseModel):
    sponsor: str = Field(description="One of the show's sponsors.")
    song: str
    section: str = Field(description="A song section, e.g. 'final chorus'.")
    title: str | None = Field(default=None, max_length=90)
    description: str | None = Field(default=None, max_length=300)
    zone: str | None = Field(default=None, description="Null: any zone.")
    reward_points: int = Field(ge=5, le=100)
    budget_points: int = Field(ge=5, le=20000)

    @field_validator("sponsor")
    @classmethod
    def _known_sponsor(cls, v: str) -> str:
        if v not in SPONSOR_COLORS:
            raise ValueError(f"unknown sponsor; use one of: {', '.join(SPONSOR_COLORS)}")
        return v

    @field_validator("zone")
    @classmethod
    def _known_zone(cls, v: str | None) -> str | None:
        if v is not None and v not in config.ZONES:
            raise ValueError(f"unknown zone; use one of: {', '.join(config.ZONES)}")
        return v


class FunnelOut(BaseModel):
    shown: int
    accepted: int
    ignored: int
    completed: int
    dropped: int


class FamilyOut(BaseModel):
    family: str
    label: str
    challenges: int
    shown: int
    accepted: int
    completed: int
    expected_rate: float


class SponsoredOut(BaseModel):
    id: int
    title: str
    sponsor: str
    color: str | None
    song: str | None
    section: str | None
    zone: str | None
    reward_points: int
    budget_points: int | None
    spent: int
    budget_left: int | None
    completed: int
    status: str
    closed_reason: str | None


class SummaryOut(BaseModel):
    caps: dict[str, int]
    funnel: dict[str, FunnelOut] = Field(description="all, real fans, simulated fans.")
    open: dict[str, int]
    closed: dict[str, int]
    families: list[FamilyOut] = Field(description="What the bandit learned, per family of challenges.")
    sponsored: list[SponsoredOut]
    note: str


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------
def _counts() -> dict[int, dict[str, int]]:
    rows = db.query_all("SELECT challenge_id, event, COUNT(DISTINCT fan_id) AS n FROM challenge_events "
                        "WHERE event IN ('accepted', 'completed') GROUP BY challenge_id, event")
    out: dict[int, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["challenge_id"], {})[r["event"]] = r["n"]
    return out


@dataclass
class _Ctx:
    counts: dict
    stats: dict
    families: dict
    fan: dict | None = None
    states: dict = field(default_factory=dict)
    cap_left: int | None = None


def _context(fan: dict | None, states: dict | None = None) -> _Ctx:
    stats = arm_stats()
    rows = db.query_all("SELECT * FROM challenges WHERE status != 'draft'")
    families = matcher.family_stats([_candidate(r) for r in rows], stats)
    return _Ctx(_counts(), stats, families, fan, states or {},
                rewards.cap_left(fan["id"]) if fan is not None else None)


def _out(row: dict, ctx: _Ctx) -> ChallengeOut:
    has_window = row["window_start_s"] is not None and row["window_end_s"] is not None
    suggested = window_label = window_s = None
    if has_window:
        middle = (row["window_start_s"] + row["window_end_s"]) / 2 - 5     # a clip filmed here sits in the window
        suggested = (config.show_start() + timedelta(seconds=max(row["window_start_s"], middle))).isoformat()
        window_label = f"{_mmss(row['window_start_s'])}–{_mmss(row['window_end_s'])}"
        window_s = row["window_end_s"] - row["window_start_s"]
    left = budget_left(row)
    own = ctx.stats.get(row["id"], matcher.ArmStats())
    post = matcher.posterior(own, ctx.families.get(_family(row)), ctx.families.get(matcher.OVERALL))
    fan = ctx.fan
    my_status = completed_clip = points = offered = reward_for_you = match = None
    if fan is not None:
        st = ctx.states.get(row["id"], FanState())
        my_status = st.status
        offered = bool(st.offer) and row["status"] == "active"
        completed_clip = st.clip_id
        points = rewards.challenge_points(fan["id"], row["id"]) if st.completed else None
        reward_for_you = min(row["reward_points"], ctx.cap_left or 0, row["reward_points"] if left is None else left)
        detail = db.loads((st.last_shown or {}).get("detail"), None)
        if detail and detail.get("policy") == "thompson":
            match = MatchOut(relevance=detail["relevance"], sampled_rate=detail["sampled_rate"],
                             expected_rate=detail["expected_rate"], score=detail["score"], reasons=detail["reasons"])
    c = ctx.counts.get(row["id"], {})
    return ChallengeOut(
        id=row["id"], title=row["title"], description=row["description"], zone=row["zone"], song=row["song"],
        section=row["section"], window_start_s=row["window_start_s"], window_end_s=row["window_end_s"],
        window_label=window_label or "Any time", window_s=window_s, suggested_filmed_at=suggested,
        gap_score=row["gap_score"] or 0.0, reward_points=row["reward_points"], status=row["status"],
        closed_reason=row["closed_reason"], closed_label=CLOSED_REASONS.get(row["closed_reason"] or ""),
        source=row["source"], sponsored=row["source"] == "sponsor", sponsor=row["sponsor"],
        sponsor_color=SPONSOR_COLORS.get(row["sponsor"] or ""), budget_points=row["budget_points"], budget_left=left,
        your_zone=(row["zone"] in (None, fan["zone"])) if fan is not None else None,
        my_status=my_status, offered=offered, reward_for_you=reward_for_you, match=match,
        completed_clip_id=completed_clip, points=points,
        stats=ArmOut(shown=round(own.shown), accepted=round(own.accepted), ignored=round(own.ignored),
                     completed=round(own.completed), dropped=round(own.dropped),
                     expected_rate=round(post.expected_rate(), 3)),
        accepted_count=c.get("accepted", 0), completed_count=c.get("completed", 0), created_at=row["created_at"],
    )


def list_challenges(fan: dict | None = None, status: str = "active") -> list[ChallengeOut]:
    if fan is None:
        if status == "all":       # drafts are not published
            rows = db.query_all("SELECT * FROM challenges WHERE status != 'draft' ORDER BY id")
        else:
            rows = db.query_all("SELECT * FROM challenges WHERE status = ? ORDER BY id", (status,))
        ctx = _context(None)
        out = [_out(r, ctx) for r in rows]
        out.sort(key=lambda c: (c.status != "active", c.sponsored, -c.gap_score, c.window_start_s or 0.0))
        return out
    states = offers_for(fan)
    ids = [cid for cid, st in states.items() if st.offer or st.accepted or st.completed]
    if not ids:
        return []
    rows = db.query_all("SELECT * FROM challenges WHERE id IN (%s) AND status != 'draft'" % ",".join("?" * len(ids)),
                        ids)
    ctx = _context(fan, states)
    out = [_out(r, ctx) for r in rows]
    if status != "all":
        out = [c for c in out if c.offered or c.my_status in ("accepted", "completed")]
    rank = {"accepted": 0, "new": 1, "completed": 2, "dropped": 3, "dismissed": 4}
    out.sort(key=lambda c: (rank.get(c.my_status, 5), c.status != "active",
                            -(c.match.score if c.match else 0.0), c.id))
    return out


def summary() -> SummaryOut:
    events = db.query_all("SELECT e.*, COALESCE(f.is_simulated, 0) AS simulated FROM challenge_events e "
                          "LEFT JOIN fans f ON f.id = e.fan_id ORDER BY e.id")

    def funnel(evs: list[dict]) -> FunnelOut:
        total = matcher.ArmStats()
        for s in arm_stats(evs).values():
            total = total.add(s)
        return FunnelOut(**{k: round(v) for k, v in zip(("shown", "accepted", "ignored", "completed", "dropped"),
                                                        total.astuple())})

    rows = db.query_all("SELECT * FROM challenges WHERE status != 'draft'")
    stats = arm_stats(events)
    families = matcher.family_stats([_candidate(r) for r in rows], stats)
    overall = families.get(matcher.OVERALL)
    fam_rows: dict[str, list[dict]] = {}
    for r in rows:
        if _family(r):
            fam_rows.setdefault(_family(r), []).append(r)
    fam_out = []
    for key, members in fam_rows.items():
        s = families.get(key, matcher.ArmStats())
        if not s.shown:
            continue
        label = f"Sponsored: {key.split(':', 1)[1]}" if key.startswith("sponsor:") else \
            f"{key.split('|')[0]} {key.split('|')[1]}es" if key.endswith("chorus") else f"{key.replace('|', ' ')}s"
        fam_out.append(FamilyOut(family=key, label=label, challenges=len(members), shown=round(s.shown),
                                 accepted=round(s.accepted), completed=round(s.completed),
                                 expected_rate=round(matcher.posterior(s, None, overall).expected_rate(), 3)))
    fam_out.sort(key=lambda f: -f.expected_rate)
    sponsored = []
    for r in rows:
        if r["source"] != "sponsor":
            continue
        n = db.query_one("SELECT COUNT(DISTINCT fan_id) AS n FROM challenge_events WHERE challenge_id = ? "
                         "AND event = 'completed'", (r["id"],))["n"]
        sponsored.append(SponsoredOut(
            id=r["id"], title=r["title"], sponsor=r["sponsor"] or "", color=SPONSOR_COLORS.get(r["sponsor"] or ""),
            song=r["song"], section=r["section"], zone=r["zone"], reward_points=r["reward_points"],
            budget_points=r["budget_points"], spent=spent(r["id"]), budget_left=budget_left(r), completed=n,
            status=r["status"], closed_reason=r["closed_reason"]))

    def by_status(status: str) -> dict[str, int]:
        return {"gaps": sum(1 for r in rows if r["status"] == status and r["source"] == "show_pulse"),
                "sponsored": sum(1 for r in rows if r["status"] == status and r["source"] == "sponsor"),
                "manual": sum(1 for r in rows if r["status"] == status and r["source"] == "manual")}

    closed = by_status("closed")
    closed["covered"] = sum(1 for r in rows if r["closed_reason"] == "covered")
    return SummaryOut(
        caps={"max_offers": matcher.MAX_OFFERS, "max_open": matcher.MAX_OPEN,
              "points_cap": config.POINTS_CAP_PER_TICKET, "offer_ttl_s": OFFER_TTL_S,
              "offer_cooldown_s": OFFER_COOLDOWN_S},
        funnel={"all": funnel(events), "real": funnel([e for e in events if not e["simulated"]]),
                "simulated": funnel([e for e in events if e["simulated"]])},
        open=by_status("active"), closed=closed, families=fam_out, sponsored=sponsored,
        note="Counts come from challenge events. Simulated fans (the seed and the live demo) are counted "
             "separately from real fans.")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
router = APIRouter(tags=["challenges"])


@router.get("/api/challenges", response_model=list[ChallengeOut])
def get_challenges(status: str = Query("active", pattern="^(active|closed|all)$"),
                   fan: dict | None = Depends(fanlink.optional_fan)) -> list[ChallengeOut]:
    """No token: every challenge with that status (organizer). With a fan's token: the matcher's
    offers for that fan (refilled within the caps) and the challenges they took."""
    sync()
    return list_challenges(fan, status)


@router.get("/api/challenges/summary", response_model=SummaryOut)
def get_summary() -> SummaryOut:
    """The matcher's funnel (real and simulated fans), its caps, what it learned, sponsor budgets."""
    sync()
    return summary()


def _challenge(challenge_id: int) -> dict:
    row = db.get("challenges", "id", challenge_id)
    if not row or row["status"] == "draft":
        raise HTTPException(404, "Challenge not found.")
    return row


def _one(challenge_id: int, fan: dict) -> ChallengeOut:
    return _out(_challenge(challenge_id), _context(fan, fan_states(fan["id"])))


def add_sponsored(body: SponsoredIn) -> int:
    """Create a sponsored challenge (window: the whole song section). Raises ValueError on a bad request."""
    sec = next((s for s in config.song_sections() if s["song"] == body.song and s["section"] == body.section), None)
    if sec is None:
        raise ValueError("Unknown song or section.")
    if body.budget_points < body.reward_points:
        raise ValueError("The budget must pay at least one reward.")
    moment = next((m for m in show_pulse.compute()["moments"]
                   if m["song"] == body.song and m["section"] == body.section), None)
    importance = (moment or {}).get("energy") or 0.6
    now = db.now_iso()
    return db.insert("challenges", {
        "title": body.title or f"{body.sponsor.split()[0]}: film {body.song} {body.section}",
        "description": body.description or f"Sponsored by {body.sponsor}.",
        "zone": body.zone, "song": body.song, "section": body.section, "window_start_s": sec["start_s"],
        "window_end_s": sec["end_s"], "gap_score": round(float(importance), 3), "sponsor": body.sponsor,
        "reward_points": body.reward_points, "budget_points": body.budget_points, "status": "active",
        "source": "sponsor", "created_at": now, "updated_at": now})


@router.post("/api/challenges/sponsored", response_model=ChallengeOut, status_code=201)
def create_sponsored(body: SponsoredIn) -> ChallengeOut:
    """A sponsor's challenge: a song section, a reward per clip and a points budget (demo: no sponsor login)."""
    try:
        cid = add_sponsored(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _out(db.get("challenges", "id", cid), _context(None))


@router.post("/api/challenges/{challenge_id}/accept", response_model=ChallengeOut)
def accept(challenge_id: int, fan: dict = Depends(fanlink.current_fan)) -> ChallengeOut:
    row = _challenge(challenge_id)
    with _offer_lock:
        states = fan_states(fan["id"])
        st = states.get(challenge_id, FanState())
        if st.accepted or st.completed:
            if st.dismissed and not st.completed:
                raise HTTPException(409, "You dropped this challenge.")
            return _out(row, _context(fan, states))
        if row["status"] != "active":
            raise HTTPException(409, "Someone already filmed this. Pick another challenge.")
        if not _eligible(row, fan):
            raise HTTPException(409, f"This challenge is for fans in {row['zone']}.")
        if not _payable(row):
            raise HTTPException(409, "This sponsored challenge has used up its budget.")
        open_taken = sum(1 for cid, s in states.items() if s.open_taken
                         and (db.get("challenges", "id", cid) or {}).get("status") == "active")
        if open_taken >= matcher.MAX_OPEN:
            raise HTTPException(409, f"You already have {matcher.MAX_OPEN} challenges open. Film one or drop one first.")
        if rewards.cap_left(fan["id"]) <= 0:
            raise HTTPException(409, f"This ticket already earned the maximum of {config.POINTS_CAP_PER_TICKET} "
                                     "points, so there are no more challenges for it.")
        _take(challenge_id, fan["id"], offered=bool(st.offer))
    return _one(challenge_id, fan)


def _take(challenge_id: int, fan_id: int, *, offered: bool) -> None:
    """Record 'accepted'; a challenge taken without an offer (e.g. from the organizer's list) counts as shown too."""
    now = db.now_iso()
    if not offered:
        db.insert("challenge_events", {"challenge_id": challenge_id, "fan_id": fan_id, "event": "shown",
                                       "created_at": now, "detail": db.dumps({"policy": "direct"})})
    db.insert("challenge_events", {"challenge_id": challenge_id, "fan_id": fan_id, "event": "accepted",
                                   "created_at": now})


@router.post("/api/challenges/{challenge_id}/dismiss", response_model=ChallengeOut)
def dismiss(challenge_id: int, fan: dict = Depends(fanlink.current_fan)) -> ChallengeOut:
    """'Not for me' for an offer (never offered again), or drop a challenge you took."""
    _challenge(challenge_id)
    with _offer_lock:
        st = fan_states(fan["id"]).get(challenge_id, FanState())
        if st.completed:
            raise HTTPException(409, "You already completed this challenge.")
        if not st.dismissed:
            db.insert("challenge_events", {"challenge_id": challenge_id, "fan_id": fan["id"], "event": "dismissed",
                                           "created_at": db.now_iso()})
    return _one(challenge_id, fan)


@router.post("/api/challenges/{challenge_id}/complete", response_model=ChallengeOut)
def complete(challenge_id: int, body: CompleteIn, fan: dict = Depends(fanlink.current_fan)) -> ChallengeOut:
    row = _challenge(challenge_id)
    st = fan_states(fan["id"]).get(challenge_id, FanState())
    if st.completed:
        return _one(challenge_id, fan)
    if row["status"] != "active" and not st.open_taken:
        raise HTTPException(409, "This gap is already covered. Pick another challenge.")
    if st.dismissed:
        raise HTTPException(409, "You dropped this challenge.")
    if not _eligible(row, fan):
        raise HTTPException(409, f"This challenge is for fans in {row['zone']}.")
    clip = db.get("clips", "id", body.clip_id)
    if not clip or clip["fan_id"] != fan["id"]:
        raise HTTPException(404, "Clip not found.")
    if clip["status"] != "available":
        raise HTTPException(409, "This clip is still being processed. Try again when it is available.")
    if clip["created_at"] < row["created_at"]:
        raise HTTPException(422, "This clip was uploaded before the challenge was posted.")
    pc = _pulse_clip(body.clip_id)
    if pc is None:
        raise HTTPException(422, "This clip does not count for show totals (Clip Passport), so it cannot fill a gap.")
    if not pc.useful:
        raise HTTPException(422, f"This clip is too shaky, dark or quiet to fill the gap (quality {pc.quality:.2f}; "
                                 f"at least {show_pulse.USEFUL_QUALITY:.2f} counts).")
    if not covers(pc, row):
        start, end = _window(row)
        raise HTTPException(422, f"This clip does not cover the challenge: it needs at least "
                                 f"{show_pulse.MIN_COVER_S} s from {row['zone'] or 'any zone'} between "
                                 f"{_mmss(start)} and {_mmss(end)} "
                                 f"(it has {_covered(pc, row)} s there, filmed from {clip['zone'] or 'no zone'}).")
    if not st.accepted:
        with _offer_lock:
            _take(challenge_id, fan["id"], offered=bool(st.offer))
    _complete(fan["id"], row, body.clip_id)
    sync()
    return _one(challenge_id, fan)
