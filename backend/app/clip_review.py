"""Clip Review: the artist swipes through Passport-approved fan clips and Afterglow learns their taste.

- Features: one vector per clip from its Moment Scan record (stability, sharpness, sound, energy, an
  estimated stage share, peak moment, sponsor in view, foreground faces, length) plus one-hot zone and
  song. Continuous and yes/no features are scaled to -1..1; zones and songs are 0/1.
- Model: Bayesian online logistic regression (like = 1, nope = 0) with a diagonal Gaussian posterior
  and the Laplace approximation, one update per decision (Chapelle & Li 2011, "An empirical evaluation of
  Thompson sampling", algorithm 3). The Gaussian prior is the L2 term. A quick reason ("Shaky") adds a
  second, weighted update that sees only that reason's feature, so one tap teaches more than a swipe;
  the swipe itself then counts less, because the reason already explains the skip.
- Every decision is stored; the weights are the replay of all of them from the prior, so undo restores
  the previous weights exactly. The result is also stored in artist_prefs after each change.
- Queue: clips ordered by the predicted like probability; about 1 card in 5 is picked by Thompson
  sampling (a draw from the weights' uncertainty) so the model also sees clips it is unsure about.
- Only clips whose Clip Passport allows artist use enter the queue (`left_out` counts the others); a reviewed
  clip never comes back.

The artist is the show's artist (one per demo show). The note is stored and shown, never parsed.
"""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import numpy as np
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db, passport

ARTIST = config.SHOW["artist"]
NOTE_MAX = 140
EXPLORE_EVERY = 5               # about 1 card in 5 is a Thompson-sampling pick
REASON_WEIGHT = 1.5             # how much a quick reason counts, next to the swipe itself (1)
EXPLAINED_SWIPE_WEIGHT = 0.4    # a skip with a stated reason says little about the clip's other features
REASON_MIN_DISTANCE = 0.5       # a reason always teaches something, even if Moment Scan rated that feature well
MIN_DECISIONS = 5               # no claims about the artist's taste before this many decisions
NEWTON_STEPS = 12
MIN_EFFECT = 0.3                # a learned shift worth a phrase in the explanation (in logit units over the range)

# Base features: (key, plain name). Continuous / yes-no, scaled to -1..1.
BASE_FEATURES: list[tuple[str, str]] = [
    ("stability", "Steady camera"),
    ("sharpness", "Sharp, bright image"),
    ("sound", "Sound quality"),
    ("energy", "Energy of the moment"),
    ("stage", "Stage in view (estimated)"),
    ("peak", "Peak moment"),
    ("sponsor", "Sponsor in view"),
    ("faces", "Faces in the foreground"),
    ("duration", "Length"),
]
FEATURES: list[tuple[str, str]] = (
    [("bias", "Overall")] + BASE_FEATURES
    + [(f"zone:{z}", z) for z in config.ZONES]
    + [(f"song:{s['title']}", s["title"]) for s in config.SETLIST]
)
INDEX = {k: i for i, (k, _) in enumerate(FEATURES)}
DIM = len(FEATURES)

# The prior: before any decision, rank by Moment Scan quality with a small lean to intense moments.
PRIOR_MEAN = {"stability": 0.5, "sharpness": 0.3, "sound": 0.3, "energy": 0.2}
PRIOR_VAR = 1.0
PRIOR_VAR_BIAS = 2.0

# Quick rejection reasons, each tied to the features it says are too low. "Not our look" only counts.
REASONS: dict[str, list[str]] = {
    "Shaky": ["stability"],
    "Too dark": ["sharpness"],
    "Bad sound": ["sound"],
    "Stage blocked": ["stage"],
    "Wrong moment": ["energy", "peak"],
    "Not our look": [],
}

# Stage share is not in the Moment Scan record: an estimate from where the fan stood, moved by the moments
# Moment Scan saw (stage moments up, crowd reactions down). Said as an estimate wherever it is shown.
ZONE_STAGE = {"Front-Left": 0.75, "Front-Right": 0.75, "Back-Left": 0.55, "Back-Right": 0.55, "Stands": 0.4}

PHRASES = {   # (when the weight went up, when it went down)
    "stability": ("you skip shaky clips", "a shaky camera does not put you off"),
    "sharpness": ("you skip dark or blurry clips", "a dark or soft image does not put you off"),
    "sound": ("you skip clips with bad sound", "sound quality matters little to you"),
    "energy": ("you like the most intense moments", "you like the calmer moments"),
    "stage": ("you like a clear view of the stage", "you like more crowd than stage"),
    "peak": ("you like peak moments", "you skip the peaks"),
    "sponsor": ("you like clips with a sponsor in view", "you skip clips with a sponsor logo in view"),
    "faces": ("you like faces in the foreground", "you skip clips with faces in the foreground"),
    "duration": ("you like longer clips", "you like short clips"),
}


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------
def _signed(x: float) -> float:
    return 2.0 * min(1.0, max(0.0, float(x))) - 1.0


def raw_features(scan: dict, zone: str | None, song: str | None, duration_s: float | None) -> dict[str, float]:
    """Base features in 0..1, as the artist would read them (before scaling)."""
    q = scan.get("quality") or {}
    moments = scan.get("key_moments") or []
    kinds = [m.get("kind") for m in moments]
    n_stage, n_crowd = kinds.count("stage_moment"), kinds.count("crowd_reaction")
    stage = ZONE_STAGE.get(zone or "", 0.5) + 0.25 * (n_stage - n_crowd) / max(1, len(moments))
    return {
        "stability": float(q.get("stability", 0.5)),
        "sharpness": float(q.get("sharpness", 0.5)),
        "sound": float(q.get("sound", 0.5)),
        "energy": max([float(m.get("energy", 0.0)) for m in moments] or [0.5]),
        "stage": min(0.95, max(0.05, stage)),
        "peak": 1.0 if any(k in ("peak", "drop") for k in kinds) else 0.0,
        "sponsor": 1.0 if scan.get("sponsors") else 0.0,
        "faces": 1.0 if (scan.get("faces") or {}).get("foreground_faces") else 0.0,
        "duration": min(30.0, float(duration_s or scan.get("duration_s") or 0.0)) / 30.0,
    }


def vector(raw: dict[str, float], zone: str | None, song: str | None) -> np.ndarray:
    x = np.zeros(DIM)
    x[INDEX["bias"]] = 1.0
    for key, _ in BASE_FEATURES:
        x[INDEX[key]] = _signed(raw[key])
    if zone and f"zone:{zone}" in INDEX:
        x[INDEX[f"zone:{zone}"]] = 1.0
    if song and f"song:{song}" in INDEX:
        x[INDEX[f"song:{song}"]] = 1.0
    return x


def reason_vector(raw: dict[str, float], reason: str) -> np.ndarray | None:
    """The reason's own observation: only its features, each as how far the clip is from the best (< 0)."""
    keys = REASONS.get(reason) or []
    if not keys:
        return None
    x = np.zeros(DIM)
    for key in keys:
        x[INDEX[key]] = min(_signed(raw[key]) - 1.0, -REASON_MIN_DISTANCE)
    return x


# ---------------------------------------------------------------------------
# The model: diagonal-Gaussian Bayesian logistic regression, updated online
# ---------------------------------------------------------------------------
def _sigmoid(z: float | np.ndarray):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


@dataclass
class Model:
    m: np.ndarray            # posterior mean of the weights
    q: np.ndarray            # posterior precision (diagonal)
    n: int = 0               # decisions seen
    n_simulated: int = 0

    @classmethod
    def prior(cls) -> "Model":
        m = np.zeros(DIM)
        for key, value in PRIOR_MEAN.items():
            m[INDEX[key]] = value
        q = np.full(DIM, 1.0 / PRIOR_VAR)
        q[INDEX["bias"]] = 1.0 / PRIOR_VAR_BIAS
        return cls(m=m, q=q)

    def update(self, x: np.ndarray, y: int, weight: float = 1.0) -> None:
        """One observation: Newton steps on the Laplace objective, then the precision grows by p(1-p)x^2."""
        w = self.m.copy()
        for _ in range(NEWTON_STEPS):
            p = float(_sigmoid(w @ x))
            grad = self.q * (w - self.m) - weight * (y - p) * x
            hess = np.diag(self.q) + weight * p * (1 - p) * np.outer(x, x)
            step = np.linalg.solve(hess, grad)
            w -= step
            if float(np.abs(step).max()) < 1e-9:
                break
        p = float(_sigmoid(w @ x))
        self.m = w
        self.q = self.q + weight * p * (1 - p) * x * x

    def predict(self, x: np.ndarray) -> float:
        """Like probability, averaged over the weights' uncertainty (probit approximation)."""
        mu = float(self.m @ x)
        var = float(np.sum(x * x / self.q))
        return float(_sigmoid(mu / math.sqrt(1.0 + math.pi * var / 8.0)))

    def sample(self, rng: np.random.Generator) -> np.ndarray:
        return self.m + rng.standard_normal(DIM) / np.sqrt(self.q)

    def to_json(self) -> dict:
        return {"features": [k for k, _ in FEATURES], "mean": [round(float(v), 6) for v in self.m],
                "precision": [round(float(v), 6) for v in self.q], "n_decisions": self.n,
                "n_simulated": self.n_simulated}


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def _approved_rows(*, with_video: bool | None = None, clip_id: str | None = None) -> list[dict]:
    """Available clips whose Clip Passport allows artist use. with_video: only clips with a video file."""
    sql = ("SELECT c.id, c.source, c.zone, c.song, c.duration_s, c.filmed_at, c.show_offset_s, c.file_path, "
           "c.scan_json, c.quality_score FROM clips c JOIN passports p ON p.clip_id = c.id "
           "WHERE c.status = 'available' AND p.consent_artist_use = 1 AND c.scan_json IS NOT NULL" + db.no_test_clip("c"))
    params: list = []
    if with_video is True:
        sql += " AND c.source != 'simulated' AND c.file_path != ''"
    elif with_video is False:
        sql += " AND c.source = 'simulated'"
    if clip_id is not None:
        sql += " AND c.id = ?"
        params.append(clip_id)
    rows = db.query_all(sql + " ORDER BY c.show_offset_s, c.id", params)
    if with_video:
        rows = [r for r in rows if (config.settings.data_dir / r["file_path"]).is_file()]
    return rows


@dataclass
class ClipFeatures:
    row: dict
    raw: dict
    x: np.ndarray


def _features(row: dict) -> ClipFeatures:
    scan = json.loads(row["scan_json"] or "{}")
    raw = raw_features(scan, row["zone"], row["song"], row["duration_s"])
    return ClipFeatures(row=row, raw=raw, x=vector(raw, row["zone"], row["song"]))


def decisions(artist: str = ARTIST) -> list[dict]:
    rows = db.query_all("SELECT r.*, c.zone, c.song, c.duration_s, c.scan_json, c.source FROM clip_reviews r "
                        "JOIN clips c ON c.id = r.clip_id WHERE r.artist = ? ORDER BY r.id", (artist,))
    for r in rows:
        r["reasons"] = json.loads(r["reasons"] or "[]")
    return rows


def replay(rows: list[dict]) -> Model:
    """The model after every decision in order, from the prior (deterministic: undo is exact)."""
    model = Model.prior()
    for r in rows:
        scan = json.loads(r["scan_json"] or "{}")
        raw = raw_features(scan, r["zone"], r["song"], r["duration_s"])
        like = r["decision"] == "like"
        why = [] if like else [x for x in (reason_vector(raw, reason) for reason in r["reasons"]) if x is not None]
        model.update(vector(raw, r["zone"], r["song"]), int(like), EXPLAINED_SWIPE_WEIGHT if why else 1.0)
        for x in why:
            model.update(x, 0, REASON_WEIGHT)
        model.n += 1
        model.n_simulated += int(r["simulated"])
    return model


def current_model(artist: str = ARTIST) -> Model:
    return replay(decisions(artist))


def _store(artist: str, model: Model) -> None:
    db.execute("INSERT INTO artist_prefs (artist, weights, n_decisions, updated_at) VALUES (?, ?, ?, ?) "
               "ON CONFLICT(artist) DO UPDATE SET weights = excluded.weights, n_decisions = excluded.n_decisions, "
               "updated_at = excluded.updated_at", (artist, db.dumps(model.to_json()), model.n, db.now_iso()))


def stored_weights(artist: str = ARTIST) -> dict | None:
    row = db.query_one("SELECT weights FROM artist_prefs WHERE artist = ?", (artist,))
    return json.loads(row["weights"]) if row else None


def scores(clip_ids: list[str] | None = None, artist: str = ARTIST, model: Model | None = None) -> dict[str, float]:
    """Predicted like probability per Passport-approved clip (for the Studio planner too)."""
    model = model or current_model(artist)
    rows = _approved_rows()
    if clip_ids is not None:
        wanted = set(clip_ids)
        rows = [r for r in rows if r["id"] in wanted]
    return {r["id"]: model.predict(_features(r).x) for r in rows}


# ---------------------------------------------------------------------------
# Explanation
# ---------------------------------------------------------------------------
def learned(model: Model) -> list[dict]:
    """Each feature's learned shift from the prior, as an effect over the feature's range (logit units)."""
    prior = Model.prior()
    out = []
    for i, (key, name) in enumerate(FEATURES):
        if key == "bias":
            continue
        span = 1.0 if ":" in key else 2.0
        shift = float(model.m[i] - prior.m[i])
        out.append({"feature": key, "name": name, "weight": round(float(model.m[i]), 4),
                    "prior": round(float(prior.m[i]), 4), "shift": round(shift, 4),
                    "effect": round(shift * span, 4), "sd": round(float(1 / math.sqrt(model.q[i])), 4)})
    return out


def _phrase(key: str, up: bool) -> str:
    if key.startswith("zone:"):
        return f"you {'like' if up else 'skip'} the {key[5:]} angle"
    if key.startswith("song:"):
        return f"you {'like' if up else 'skip'} clips of {key[5:]}"
    return PHRASES[key][0 if up else 1]


def sentence(model: Model) -> str:
    if model.n == 0:
        return "Ranked by Moment Scan quality until you have reviewed a few clips."
    count = f"{model.n} decision{'s' if model.n != 1 else ''}"
    if model.n_simulated:
        count += f" ({model.n_simulated} simulated)"
    if model.n < MIN_DECISIONS:
        return f"Ranked by Moment Scan quality and your {count}. It takes about {MIN_DECISIONS} to see a pattern."
    top = sorted((f for f in learned(model) if abs(f["effect"]) >= MIN_EFFECT), key=lambda f: -abs(f["effect"]))[:2]
    if not top:
        return f"Ranked by your {count}: no clear pattern yet."
    phrases = [_phrase(f["feature"], f["effect"] > 0) for f in top]
    if len(phrases) == 2 and all(p.startswith("you ") for p in phrases):
        phrases[1] = phrases[1][4:]                          # "you skip shaky clips and like the Back-Left angle"
    return f"Ranked by your {count}: {' and '.join(phrases)}."


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------
def _venue_clock(filmed_at: str | None) -> str | None:
    if not filmed_at:
        return None
    try:
        return datetime.fromisoformat(filmed_at).astimezone(config.show_start().tzinfo).strftime("%H:%M")
    except ValueError:
        return None


SOURCE_LABEL = {"ai_generated": "AI-generated demo content", "synthetic": "Synthetic demo clip (ffmpeg)",
                "synthetic_test": "Synthetic test clip (ffmpeg)",
                "upload": None, "simulated": "Simulated clip (no video)"}


def _card(cf: ClipFeatures, score: float, pick: str) -> dict:
    r = cf.row
    return {
        "clip_id": r["id"], "video_url": f"/api/artist/review/clips/{r['id']}/video",
        "song": r["song"], "zone": r["zone"], "filmed_clock": _venue_clock(r["filmed_at"]),
        "show_offset_s": r["show_offset_s"], "duration_s": r["duration_s"], "source": r["source"],
        "source_label": SOURCE_LABEL.get(r["source"]), "score": round(score, 4), "pick": pick,
        "features": {k: round(v, 3) for k, v in cf.raw.items()},
    }


def _rng_seed(artist: str, n: int) -> int:
    """Same queue for the same state: a refresh does not reshuffle the cards."""
    return int.from_bytes(hashlib.sha256(f"{artist}|{n}".encode()).digest()[:8], "big")


def queue(n: int = 5, artist: str = ARTIST) -> dict:
    rows = decisions(artist)
    model = replay(rows)
    reviewed = {r["clip_id"] for r in rows}
    pool = [_features(r) for r in _approved_rows(with_video=True)]
    left = [cf for cf in pool if cf.row["id"] not in reviewed]
    scored = sorted(((model.predict(cf.x), cf) for cf in left), key=lambda t: (-t[0], t[1].row["id"]))
    rng = random.Random(_rng_seed(artist, model.n))
    nrng = np.random.default_rng(_rng_seed(artist, model.n))
    cards, taken = [], set()
    while len(cards) < n and len(taken) < len(scored):
        explore = rng.randrange(EXPLORE_EVERY) == 0
        if explore:
            w = model.sample(nrng)
            score, cf = max(((p, cf) for p, cf in scored if cf.row["id"] not in taken),
                            key=lambda t: (float(_sigmoid(w @ t[1].x)), t[1].row["id"]))
        else:
            score, cf = next((p, cf) for p, cf in scored if cf.row["id"] not in taken)
        taken.add(cf.row["id"])
        cards.append(_card(cf, score, "explore" if explore else "score"))
    video_reviewed = sum(1 for cf in pool if cf.row["id"] in reviewed)
    return {"artist": artist, "cards": cards, "reviewed": video_reviewed, "total": len(pool),
            "remaining": len(left), "n_decisions": model.n, "n_simulated": model.n_simulated,
            "sentence": sentence(model), "can_undo": bool(rows), "left_out": passport.left_out()}


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------
class ReviewError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def record(clip_id: str, decision: str, reasons: list[str] | None = None, note: str | None = None, *,
           simulated: bool = False, artist: str = ARTIST) -> dict:
    """Store one decision. Posting the clip of the last decision again amends its reasons and note."""
    reasons = list(dict.fromkeys(reasons or []))
    unknown = [r for r in reasons if r not in REASONS]
    if unknown:
        raise ReviewError(422, f"Unknown reason: {', '.join(unknown)}.")
    if decision == "like" and reasons:
        raise ReviewError(422, "Reasons are for clips you skip.")
    note = (note or "").strip() or None
    if note and len(note) > NOTE_MAX:
        raise ReviewError(422, f"The note can be at most {NOTE_MAX} characters.")
    if not _approved_rows(clip_id=clip_id):
        raise ReviewError(404, "No Passport-approved clip with that id.")
    with db.transaction() as conn:
        existing = db.query_one("SELECT id, decision FROM clip_reviews WHERE artist = ? AND clip_id = ?",
                                (artist, clip_id), conn=conn)
        if existing:
            last = db.query_one("SELECT max(id) AS id FROM clip_reviews WHERE artist = ?", (artist,), conn=conn)
            if existing["id"] != last["id"] or existing["decision"] != decision:
                raise ReviewError(409, "This clip was already reviewed.")
            conn.execute("UPDATE clip_reviews SET reasons = ?, note = ? WHERE id = ?",
                         (db.dumps(reasons), note, existing["id"]))
            review_id, amended = existing["id"], True
        else:
            cur = conn.execute("INSERT INTO clip_reviews (artist, clip_id, decision, reasons, note, simulated, "
                               "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (artist, clip_id, decision, db.dumps(reasons), note, int(simulated), db.now_iso()))
            review_id, amended = cur.lastrowid, False
    model = current_model(artist)
    _store(artist, model)
    return {"id": review_id, "clip_id": clip_id, "decision": decision, "reasons": reasons, "note": note,
            "amended": amended, "n_decisions": model.n, "sentence": sentence(model)}


def undo(artist: str = ARTIST) -> dict:
    last = db.query_one("SELECT * FROM clip_reviews WHERE artist = ? ORDER BY id DESC LIMIT 1", (artist,))
    if not last:
        raise ReviewError(409, "Nothing to undo.")
    db.execute("DELETE FROM clip_reviews WHERE id = ?", (last["id"],))
    model = current_model(artist)
    _store(artist, model)
    return {"undone": {"clip_id": last["clip_id"], "decision": last["decision"],
                       "reasons": json.loads(last["reasons"] or "[]"), "simulated": bool(last["simulated"])},
            "n_decisions": model.n, "sentence": sentence(model)}


def reset(artist: str = ARTIST) -> dict:
    with db.transaction() as conn:
        n = conn.execute("DELETE FROM clip_reviews WHERE artist = ?", (artist,)).rowcount
        conn.execute("DELETE FROM artist_prefs WHERE artist = ?", (artist,))
    return {"deleted": n, "sentence": sentence(Model.prior())}


def preferences(artist: str = ARTIST, top: int = 5) -> dict:
    rows = decisions(artist)
    model = replay(rows)
    by_clip = {r["clip_id"]: r for r in rows}
    pool = [_features(r) for r in _approved_rows(with_video=True)]
    ranked = sorted(((model.predict(cf.x), cf) for cf in pool), key=lambda t: (-t[0], t[1].row["id"]))[:top]
    reason_counts = {k: 0 for k in REASONS}
    for r in rows:
        for reason in r["reasons"]:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    history = [{"clip_id": r["clip_id"], "decision": r["decision"], "reasons": r["reasons"], "note": r["note"],
                "simulated": bool(r["simulated"]), "song": r["song"], "zone": r["zone"], "created_at": r["created_at"]}
               for r in reversed(rows[-20:]) if not (db.hide_test_clips() and r["source"] == db.TEST_SOURCE)]
    return {
        "artist": artist, "n_decisions": model.n, "n_simulated": model.n_simulated, "sentence": sentence(model),
        "likes": sum(1 for r in rows if r["decision"] == "like"), "nopes": sum(1 for r in rows if r["decision"] == "nope"),
        "reasons": reason_counts, "features": learned(model),
        "top_clips": [dict(_card(cf, p, "score"), decision=(by_clip.get(cf.row["id"]) or {}).get("decision"))
                      for p, cf in ranked],
        "history": history,
        "method": "Bayesian online logistic regression (Laplace approximation, diagonal Gaussian prior = L2), "
                  "replayed from all decisions; about 1 card in 5 picked by Thompson sampling.",
    }


# ---------------------------------------------------------------------------
# Simulated decisions (demo only)
# ---------------------------------------------------------------------------
# A simulated artist taste for the demo button: dislikes shaky clips, likes intense moments and the
# Back-Left angle. Decisions go to simulated clips (no video), so the artist's real queue stays full.
def simulated_taste(raw: dict, zone: str | None) -> float:
    z = 5.0 * (raw["stability"] - 0.55) + 2.0 * (raw["energy"] - 0.6) + (1.0 if zone == "Back-Left" else 0.0)
    return float(_sigmoid(z))


def simulate(n: int = 10, artist: str = ARTIST, seed: int | None = None) -> dict:
    reviewed = {r["clip_id"] for r in decisions(artist)}
    pool = [r for r in _approved_rows(with_video=False) if r["id"] not in reviewed]
    if len(pool) < n:
        pool += [r for r in _approved_rows(with_video=True) if r["id"] not in reviewed]
    rng = random.Random(seed if seed is not None else _rng_seed(artist, len(reviewed)) ^ 0x5EED)
    picked = rng.sample(pool, min(n, len(pool)))
    made = []
    for row in picked:
        cf = _features(row)
        like = rng.random() < simulated_taste(cf.raw, row["zone"])
        reasons = []
        if not like:
            if cf.raw["stability"] < 0.55:
                reasons.append("Shaky")
            if cf.raw["energy"] < 0.5:
                reasons.append("Wrong moment")
        made.append(record(row["id"], "like" if like else "nope", reasons, simulated=True, artist=artist))
    model = current_model(artist)
    return {"made": len(made), "likes": sum(1 for m in made if m["decision"] == "like"),
            "nopes": sum(1 for m in made if m["decision"] == "nope"), "n_decisions": model.n,
            "sentence": sentence(model), "simulated": True,
            "note": "Simulated decisions by an invented taste (dislikes shaky clips, likes intense moments and "
                    "the Back-Left angle), on simulated clips, so the real review queue stays full."}


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
router = APIRouter(tags=["clip review"])

Reason = Literal["Shaky", "Too dark", "Bad sound", "Stage blocked", "Wrong moment", "Not our look"]


class ReviewIn(BaseModel):
    clip_id: str = Field(min_length=1, max_length=64)
    decision: Literal["like", "nope"]
    reasons: list[Reason] = Field(default_factory=list, max_length=6)
    note: str | None = Field(default=None, max_length=NOTE_MAX, description="Stored and shown, never parsed.")


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ReviewError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/api/artist/review/queue")
def get_queue(n: int = Query(5, ge=1, le=20)) -> dict:
    """The next clips to review, best first; about 1 in 5 picked by Thompson sampling ("explore")."""
    return queue(n)


@router.post("/api/artist/review", status_code=201)
def post_review(body: ReviewIn) -> dict:
    """Like or nope a clip. Posting the clip of the last decision again amends its reasons and note."""
    return _run(record, body.clip_id, body.decision, list(body.reasons), body.note)


@router.post("/api/artist/review/undo")
def post_undo() -> dict:
    """Remove the last decision; the weights go back to what they were before it."""
    return _run(undo)


@router.get("/api/artist/preferences")
def get_preferences() -> dict:
    return preferences()


@router.post("/api/artist/preferences/reset")
def post_reset() -> dict:
    return reset()


@router.get("/api/artist/review/clips/{clip_id}/video", response_class=FileResponse)
def clip_video(clip_id: str) -> FileResponse:
    """A Passport-approved clip's video (never a clip the fan kept private)."""
    rows = _approved_rows(with_video=True, clip_id=clip_id)
    if not rows:
        raise HTTPException(404, "No Passport-approved video with that id.")
    path = config.settings.data_dir / rows[0]["file_path"]
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "video/mp4")


@router.post("/api/demo/review/simulate", tags=["demo (simulated)"])
def post_simulate(n: int = Query(10, ge=1, le=50)) -> dict:
    """Simulated: n decisions by an invented artist taste, on simulated clips."""
    return simulate(n)
