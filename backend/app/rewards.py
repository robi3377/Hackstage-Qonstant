"""Fan Rewards: points for clips by quality, and a small store to spend them in (simulated rewards).

- A clip earns points once, when it becomes available, from its Moment Scan: up to 15 for a steady camera, 15 for a
  sharp image and 20 for an intense moment, x a length factor (full points from 10 s, shorter clips earn less,
  never below 30%). A usable clip earns at least 1 point. Every award says why in one line:
  "+40: steady shot during the Glass Tide chorus".
- Cap: a ticket earns at most 500 points in total (one ticket = one account =
  one show). Past the cap, clips are still analyzed and used, but earn 0 points,
  and the fan is told why. Expired points still count toward the cap.
- Points expire 90 days after they are earned; the balance counts only points
  that have not expired.
- The same video (same SHA-256) earns points only once.
- A clip that the Clip Passport holds (under 16 without a parent's confirmation)
  earns nothing.
- Completing a challenge (challenges.py) earns its reward once, within the same cap
  and with the same expiry.
- The store: four invented rewards. Getting one spends the points that expire first. Spending does not change what
  the ticket earned, so it gives no new room under the cap and does not move the fan on the leaderboard.

- GET  /api/me/points            balance, cap, expiry and history
- GET  /api/rewards              the store, with what the fan can afford
- POST /api/rewards/{id}/claim   spend points on one reward (each reward once per ticket)
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import config, db, fanlink

STABILITY_POINTS, SHARPNESS_POINTS, PEAK_POINTS = 15, 15, 20       # 50 for a perfect clip
GOOD, POOR = 0.7, 0.45             # above: "steady", "sharp"; below: "shaky", "blurry"
PEAK = 0.8                         # energy from which a clip is "at the peak of" its song section
FULL_POINTS_FROM_S = 10.0
MIN_LENGTH_FACTOR = 0.3
REASON_CLIP = "clip_quality"
REASON_CHALLENGE = "challenge"
REASON_LABELS = {REASON_CLIP: "Clip quality", REASON_CHALLENGE: "Challenge"}

# Invented rewards for the demo. Nothing is handed out.
REWARDS = [
    {"id": "setlist-print", "name": "Printed setlist", "price": 80,
     "description": "Tonight's five songs on paper, from the merch stand."},
    {"id": "first-demo", "name": "Glass Tide, the first demo", "price": 150,
     "description": "The early recording of the song, as a download."},
    {"id": "early-entry", "name": "Early entry", "price": 300,
     "description": "Through the doors 20 minutes before everyone else at the next show."},
    {"id": "soundcheck", "name": "Watch the soundcheck", "price": 450,
     "description": "You and one guest, before the next show."},
]

_award_lock = threading.Lock()     # the cap or balance check and the insert happen together


@dataclass(frozen=True)
class Scores:
    """What Moment Scan says about a clip, 0-1, and where in the show its strongest moment is."""
    stability: float
    sharpness: float
    peak: float                    # energy of the strongest moment in the clip
    place: str | None = None       # "the Glass Tide chorus", or None outside the setlist

    @classmethod
    def of(cls, clip: dict) -> "Scores":
        scan = db.loads(clip["scan_json"], None)
        if not scan:                                    # no record: the overall score stands in for all three
            q = float(clip["quality_score"] or 0.0)
            return cls(q, q, q, _place(clip["show_offset_s"]))
        top = max(scan["key_moments"], key=lambda m: m["energy"])
        offset = clip["show_offset_s"]
        return cls(scan["quality"]["stability"], scan["quality"]["sharpness"], top["energy"],
                   _place(None if offset is None else offset + top["t_s"]))


def _place(offset_s: float | None) -> str | None:
    """The song section at this show time, without its number: "the Glass Tide chorus"."""
    section = config.section_at(offset_s) if offset_s is not None else None
    return f"the {section['song']} {section['section'].rstrip(' 12')}" if section else None


class PointsDetail(BaseModel):
    quality: float | None = None
    length_factor: float | None = None
    requested: int = 0
    capped: bool = False
    duplicate_of: str | None = None
    held: bool = False
    challenge: str | None = None       # title of the challenge these points are for
    stability: float | None = None
    sharpness: float | None = None
    peak: float | None = None
    why: str | None = None             # "steady shot during the Glass Tide chorus"


class ClipPoints(BaseModel):
    amount: int
    reason: str
    note: str
    created_at: str
    expires_at: str
    expired: bool
    detail: PointsDetail


class PointsEntry(ClipPoints):
    clip_id: str | None
    song: str | None
    reason_label: str


class PointsSummary(BaseModel):
    balance: int = Field(description="Points the fan has now: not expired and not spent.")
    earned_total: int
    spent: int
    cap: int
    cap_left: int
    expiry_days: int
    next_expiry_at: str | None
    next_expiry_amount: int
    entries: list[PointsEntry]


# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def points_for(scores: Scores, duration_s: float) -> tuple[int, float]:
    """(points before the cap, length factor) for one clip."""
    length_factor = min(1.0, max(MIN_LENGTH_FACTOR, (duration_s or 0.0) / FULL_POINTS_FROM_S))
    unit = lambda x: min(1.0, max(0.0, x))   # noqa: E731
    full = (STABILITY_POINTS * unit(scores.stability) + SHARPNESS_POINTS * unit(scores.sharpness)
            + PEAK_POINTS * unit(scores.peak))
    return max(1, round(full * length_factor)), round(length_factor, 2)


def why(scores: Scores, duration_s: float) -> str:
    """The reason in a few words: what was good or poor about the shot, where in the show, and if it was short."""
    good = [w for w, v in (("steady", scores.stability), ("sharp", scores.sharpness)) if v >= GOOD]
    poor = [w for w, v in (("shaky", scores.stability), ("blurry", scores.sharpness)) if v < POOR]
    words = " but ".join(", ".join(group) for group in (good, poor) if group)
    when = "outside the setlist" if not scores.place else \
        f"at the peak of {scores.place}" if scores.peak >= PEAK else f"during {scores.place}"
    short = f", only {duration_s:.0f} s long" if duration_s < FULL_POINTS_FROM_S - 0.5 else ""
    return f"{words} shot {when}{short}" if words else f"clip {when}{short}"


def note_for(amount: int, d: PointsDetail) -> str:
    if d.held:
        return "No points while a parent or guardian has not confirmed (simulated check)"
    if d.duplicate_of:
        return "No points: the same video was uploaded before"
    if d.challenge:
        if amount == 0 and d.capped:
            return (f"No points for the challenge “{d.challenge}”: this ticket already earned the maximum "
                    f"of {config.POINTS_CAP_PER_TICKET} points.")
        return f"{amount} points for the challenge “{d.challenge}”" + (
            f" (capped at {config.POINTS_CAP_PER_TICKET} points per ticket)." if d.capped else ".")
    if amount == 0 and d.capped:
        return f"No points: this ticket already earned the maximum of {config.POINTS_CAP_PER_TICKET}"
    reason = d.why or (f"clip quality {d.quality:.2f}" if d.quality is not None else "points")    # awards from before v10
    return f"+{amount}: {reason}" + (
        f", up to the cap of {config.POINTS_CAP_PER_TICKET} per ticket" if d.capped else "")


class ChallengeDone(BaseModel):
    title: str
    points: int


def clip_line(points: ClipPoints | None, done: list[ChallengeDone]) -> str | None:
    """Everything one clip earned, on one line: "+87: steady shot during the Glass Tide chorus, challenge completed"."""
    if points is None or not done:
        return points.note if points else None
    total = points.amount + sum(c.points for c in done)
    reason = points.note.partition(": ")[2] if points.amount else points.note[0].lower() + points.note[1:]
    finished = "challenge completed" if len(done) == 1 else f"{len(done)} challenges completed"
    return f"+{total}: {reason}, {finished}" if points.amount else f"+{total}: {finished}, {reason}"


def clip_points_from(amount: int | None, reason: str | None, detail_json: str | None, created_at: str | None,
                     expires_at: str | None, *, now: datetime | None = None) -> ClipPoints | None:
    if amount is None or not reason:
        return None
    detail = PointsDetail.model_validate_json(detail_json) if detail_json else PointsDetail()
    return ClipPoints(amount=amount, reason=reason, note=note_for(amount, detail), created_at=created_at,
                      expires_at=expires_at, expired=expires_at <= (now or _now()).isoformat(), detail=detail)


def _earned_total(fan_id: int, conn=None) -> int:
    row = db.query_one("SELECT COALESCE(SUM(amount), 0) AS n FROM points WHERE fan_id = ?", (fan_id,), conn=conn)
    return int(row["n"])


def cap_left(fan_id: int) -> int:
    """Points this ticket can still earn under the cap."""
    return max(0, config.POINTS_CAP_PER_TICKET - _earned_total(fan_id))


def award_for_clip(clip_id: str, *, now: datetime | None = None) -> ClipPoints | None:
    """Give a clip its points (once). Returns what it got, or None if it has no fan."""
    with _award_lock, db.transaction() as conn:
        existing = db.query_one("SELECT * FROM points WHERE clip_id = ? AND reason = ?", (clip_id, REASON_CLIP),
                                conn=conn)
        if existing:
            return clip_points_from(existing["amount"], existing["reason"], existing["detail"],
                                    existing["created_at"], existing["expires_at"], now=now)
        clip = db.get("clips", "id", clip_id, conn=conn)
        if not clip or clip["fan_id"] is None:
            return None
        passport_row = db.get("passports", "clip_id", clip_id, conn=conn)
        uses = (db.loads(passport_row["uses_json"], {}) or {}).get("uses", {}) if passport_row else {}
        held = bool(uses) and not any(u.get("allowed") for u in uses.values())
        duplicate = None
        if clip["sha256"]:
            dup = db.query_one(
                "SELECT c.id FROM points p JOIN clips c ON c.id = p.clip_id "
                "WHERE c.sha256 = ? AND c.id != ? AND p.reason = ? AND p.amount > 0 LIMIT 1",
                (clip["sha256"], clip_id, REASON_CLIP), conn=conn)
            duplicate = dup["id"] if dup else None
        scores = Scores.of(clip)
        requested, length_factor = points_for(scores, clip["duration_s"] or 0.0)
        cap_left = max(0, config.POINTS_CAP_PER_TICKET - _earned_total(clip["fan_id"], conn))
        if held or duplicate:
            amount = 0
        else:
            amount = min(requested, cap_left)
        detail = PointsDetail(quality=clip["quality_score"], length_factor=length_factor, requested=requested,
                              capped=not (held or duplicate) and amount < requested,
                              duplicate_of=duplicate, held=held, stability=scores.stability,
                              sharpness=scores.sharpness, peak=scores.peak, why=why(scores, clip["duration_s"] or 0.0))
        created = now or _now()
        expires = created + timedelta(days=config.POINTS_EXPIRY_DAYS)
        db.insert("points", {
            "fan_id": clip["fan_id"], "amount": amount, "reason": REASON_CLIP, "clip_id": clip_id,
            "created_at": created.isoformat(), "expires_at": expires.isoformat(),
            "detail": detail.model_dump_json(),
        }, conn=conn)
    return clip_points_from(amount, REASON_CLIP, detail.model_dump_json(), created.isoformat(),
                            expires.isoformat(), now=now)


def challenge_points(fan_id: int, challenge_id: int) -> ClipPoints | None:
    row = db.query_one("SELECT * FROM points WHERE fan_id = ? AND challenge_id = ? AND reason = ?",
                       (fan_id, challenge_id, REASON_CHALLENGE))
    if not row:
        return None
    return clip_points_from(row["amount"], row["reason"], row["detail"], row["created_at"], row["expires_at"])


def award_for_challenge(fan_id: int, challenge_id: int, title: str, reward: int, *,
                        now: datetime | None = None) -> ClipPoints:
    """Give a fan a challenge's reward (once per fan and challenge), within the cap."""
    with _award_lock, db.transaction() as conn:
        existing = db.query_one("SELECT * FROM points WHERE fan_id = ? AND challenge_id = ? AND reason = ?",
                                (fan_id, challenge_id, REASON_CHALLENGE), conn=conn)
        if existing:
            return clip_points_from(existing["amount"], existing["reason"], existing["detail"],
                                    existing["created_at"], existing["expires_at"], now=now)
        requested = max(0, int(reward))
        cap_left = max(0, config.POINTS_CAP_PER_TICKET - _earned_total(fan_id, conn))
        amount = min(requested, cap_left)
        detail = PointsDetail(requested=requested, capped=amount < requested, challenge=title)
        created = now or _now()
        expires = created + timedelta(days=config.POINTS_EXPIRY_DAYS)
        db.insert("points", {
            "fan_id": fan_id, "amount": amount, "reason": REASON_CHALLENGE, "challenge_id": challenge_id,
            "created_at": created.isoformat(), "expires_at": expires.isoformat(),
            "detail": detail.model_dump_json(),
        }, conn=conn)
    return clip_points_from(amount, REASON_CHALLENGE, detail.model_dump_json(), created.isoformat(),
                            expires.isoformat(), now=now)


def _left(rows: list[dict], claims: list[dict]) -> dict[int, int]:
    """{points row: what is left of it}. Each claim used up the points that were valid then and expired first."""
    left = {r["id"]: r["amount"] for r in rows}
    for claim in sorted(claims, key=lambda c: (c["created_at"], c["id"])):
        due = claim["price"]
        for r in sorted(rows, key=lambda r: (r["expires_at"], r["id"])):
            if r["expires_at"] > claim["created_at"]:
                used = min(left[r["id"]], due)
                left[r["id"]] -= used
                due -= used
    return left


def _claims(fan_id: int, conn=None) -> list[dict]:
    return db.query_all("SELECT * FROM reward_claims WHERE fan_id = ?", (fan_id,), conn=conn)


def summary(fan_id: int, *, now: datetime | None = None, conn=None) -> PointsSummary:
    now = now or _now()
    rows = db.query_all(
        "SELECT p.*, c.song AS song FROM points p LEFT JOIN clips c ON c.id = p.clip_id "
        "WHERE p.fan_id = ? ORDER BY p.created_at DESC, p.id DESC", (fan_id,), conn=conn)
    claims = _claims(fan_id, conn)
    left = _left(rows, claims)
    entries = []
    for r in rows:
        cp = clip_points_from(r["amount"], r["reason"], r["detail"], r["created_at"], r["expires_at"], now=now)
        entries.append(PointsEntry(**cp.model_dump(), clip_id=r["clip_id"], song=r["song"],
                                   reason_label=REASON_LABELS.get(r["reason"], r["reason"])))
    earned = sum(e.amount for e in entries)
    active = [(r["expires_at"], left[r["id"]]) for r in rows if r["expires_at"] > now.isoformat() and left[r["id"]] > 0]
    next_at = min((at for at, _ in active), default=None)
    return PointsSummary(
        balance=sum(n for _, n in active), earned_total=earned, spent=sum(c["price"] for c in claims),
        cap=config.POINTS_CAP_PER_TICKET, cap_left=max(0, config.POINTS_CAP_PER_TICKET - earned),
        expiry_days=config.POINTS_EXPIRY_DAYS, next_expiry_at=next_at,
        next_expiry_amount=sum(n for at, n in active if at == next_at), entries=entries,
    )


# ---------------------------------------------------------------------------
# The store (simulated rewards)
# ---------------------------------------------------------------------------
class RewardOut(BaseModel):
    id: str
    name: str
    description: str
    price: int
    short_by: int = Field(description="Points the fan still needs; 0 if they can get it now.")
    claimed_at: str | None


class StoreOut(BaseModel):
    balance: int
    items: list[RewardOut]
    simulated: bool = True
    note: str = "Simulated: these rewards are invented and nothing is handed out."


def store(fan_id: int, *, now: datetime | None = None) -> StoreOut:
    balance = summary(fan_id, now=now).balance
    claimed = {c["reward_id"]: c["created_at"] for c in _claims(fan_id)}
    return StoreOut(balance=balance, items=[
        RewardOut(**r, short_by=max(0, r["price"] - balance), claimed_at=claimed.get(r["id"])) for r in REWARDS])


def claim(fan_id: int, reward_id: str, *, now: datetime | None = None) -> StoreOut:
    """Spend points on a reward. Raises 404, or 409 when the fan has it already or has too few points."""
    reward = next((r for r in REWARDS if r["id"] == reward_id), None)
    if reward is None:
        raise HTTPException(404, "Reward not found.")
    with _award_lock, db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")                # the balance cannot change between the check and the insert
        if any(c["reward_id"] == reward_id for c in _claims(fan_id, conn)):
            raise HTTPException(409, f"You already have this one: {reward['name']}.")
        missing = reward["price"] - summary(fan_id, now=now, conn=conn).balance
        if missing > 0:
            raise HTTPException(409, f"You need {missing} more points for this.")
        db.insert("reward_claims", {"fan_id": fan_id, "reward_id": reward_id, "price": reward["price"],
                                    "created_at": (now or _now()).isoformat()}, conn=conn)
    return store(fan_id, now=now)


# ---------------------------------------------------------------------------
router = APIRouter(tags=["rewards"])


@router.get("/api/me/points", response_model=PointsSummary)
def my_points(fan: dict = Depends(fanlink.current_fan)) -> PointsSummary:
    return summary(fan["id"])


@router.get("/api/rewards", response_model=StoreOut)
def get_store(fan: dict = Depends(fanlink.current_fan)) -> StoreOut:
    return store(fan["id"])


@router.post("/api/rewards/{reward_id}/claim", response_model=StoreOut)
def post_claim(reward_id: str, fan: dict = Depends(fanlink.current_fan)) -> StoreOut:
    """Spend points on a simulated reward, once per ticket."""
    return claim(fan["id"], reward_id)
