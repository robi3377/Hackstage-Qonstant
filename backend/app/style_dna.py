"""Style DNA: the artist picks between two edits; Afterglow learns how they like their edits cut.

- The space: 8 explainable dimensions from 0 to 1 (edit_planner.DIMS).
- The model: Bradley-Terry over style vectors: P(A beats B) = sigmoid(w . (a - b)), i.e. logistic regression on
  the vector difference, with a Gaussian prior (L2) and a full-covariance Laplace posterior, in NumPy.
  "Can't decide" counts as half a win for each side. It learns from the style each edit really has
  (`realized`, measured from its cuts), not from what was asked for.
- Exploration: Thompson sampling. Variants and pairs come from weights drawn from the posterior, whose spread
  is scaled by the Safe <-> Explore slider.
- Three variants per request, kept apart from each other in the style space. They render in the background;
  "Prepare for demo" renders variants for every song ahead of time.
- The written edit plan: one short text by Claude about the next edit (numbers about the cut only, nothing
  about fans), or a simulated text in mock mode or when Claude is not available.

A linear model can say "faster" or "slower", not "medium": a taste for the middle shows up as no preference.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import queue
import threading
import uuid
from dataclasses import asdict
from typing import Literal

import anthropic
import numpy as np
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from . import config, db, edit_planner as planner, moment_scan, studio

log = logging.getLogger("afterglow.style")

ARTIST = config.SHOW["artist"]
STYLE_VERSION = "style-2"       # 2: made through Privacy Guard. Older variants stay in the list but are not compared
DIMS, KEYS = planner.DIMS, planner.KEYS
D = len(KEYS)
PRIOR_SD = 2.0                # of each weight, in logits over the dimension's whole range
VALUE_GAIN = 1.0              # weight -> position on the 0-1 axis: sigmoid(gain * weight)
DRAW_GAIN = 2.0               # variants go further out than the estimate: clearer differences teach more
VARIANTS = 3
DEFAULT_EXPLORE = 0.5
PREPARE_EXPLORE = 0.8         # pre-rendered variants should cover the space
MIN_CHOICES = 3               # no sentence about the taste before this many choices
PLAN_TIMEOUT_S = 30.0
PLAN_MAX_TOKENS = 4000        # room for the model's own thinking; the text itself is about 80 words

PHRASES = {   # (high, low)
    "cut_rate": ("fast cuts in the loud parts", "slow cuts in the loud parts"),
    "shot_length": ("long shots in the quiet parts", "short shots in the quiet parts"),
    "crowd": ("more crowd than stage", "more stage than crowd"),
    "sync": ("cuts on the beat", "cuts that run free of the beat"),
    "color": ("punchy color", "natural color"),
    "motion": ("zooms that keep moving", "a still camera"),
    "peaks": ("the peak moments", "the calmer moments"),
    "length": ("longer edits", "short edits"),
}


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------
def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def vec(style: dict) -> np.ndarray:
    return np.array([float(style.get(k, 0.5)) for k in KEYS])


class Taste:
    """Bradley-Terry weights: posterior mean `w` and covariance `cov` after n choices."""

    def __init__(self, diffs: np.ndarray, y: np.ndarray):
        self.n = len(y)
        precision = np.eye(D) / PRIOR_SD ** 2
        w, hess = np.zeros(D), precision
        for _ in range(25):                                  # Newton: the objective is convex
            p = _sigmoid(diffs @ w) if self.n else np.zeros(0)
            grad = precision @ w + (diffs.T @ (p - y) if self.n else 0)
            hess = precision + ((diffs * (p * (1 - p))[:, None]).T @ diffs if self.n else 0)
            step = np.linalg.solve(hess, grad)
            w = w - step
            if np.abs(step).max() < 1e-9:
                break
        self.w, self.cov = w, np.linalg.inv(hess)
        self.chol = np.linalg.cholesky(self.cov + 1e-12 * np.eye(D))

    def draw(self, rng: np.random.Generator, explore: float) -> np.ndarray:
        """Thompson sampling; the slider scales the spread (Safe 0.15x, Explore 1.35x)."""
        return self.w + (0.15 + 1.2 * explore) * self.chol @ rng.standard_normal(D)

    def values(self) -> np.ndarray:
        return _sigmoid(VALUE_GAIN * self.w)

    @property
    def sd(self) -> np.ndarray:
        return np.sqrt(np.diag(self.cov))


def choices(artist: str = ARTIST) -> list[dict]:
    rows = db.query_all("SELECT c.*, a.style_vector AS style_a, b.style_vector AS style_b, a.song FROM style_choices c "
                        "JOIN edits a ON a.id = c.edit_a_id JOIN edits b ON b.id = c.edit_b_id "
                        "WHERE c.artist = ? ORDER BY c.id", (artist,))
    for r in rows:
        r["a"], r["b"] = ((db.loads(r[k], {}) or {}).get("realized") or {} for k in ("style_a", "style_b"))
    return rows


def fit(rows: list[dict]) -> Taste:
    diffs = np.array([vec(r["a"]) - vec(r["b"]) for r in rows]).reshape(-1, D)
    y = np.array([{"a": 1.0, "b": 0.0, "tie": 0.5}[r["winner"]] for r in rows])
    return Taste(diffs, y)


def sentence(t: Taste) -> str:
    name = ARTIST.split()[0]
    if t.n == 0:
        return f"Pick between two edits and {name}'s style shows up here."
    count = f"{t.n} choice{'' if t.n == 1 else 's'}"
    if t.n < MIN_CHOICES:
        return f"{count} so far. After {MIN_CHOICES}, {name}'s style shows up here."
    sure = np.abs(t.w) / t.sd
    top = [i for i in np.argsort(-np.abs(t.w)) if sure[i] > 1.0 and abs(t.w[i]) > 0.5][:2]
    if not top:
        return f"No clear style after {count} yet."
    return f"{name} prefers {' and '.join(PHRASES[KEYS[i]][0 if t.w[i] > 0 else 1] for i in top)}."


# ---------------------------------------------------------------------------
# Variants: different points in the style space
# ---------------------------------------------------------------------------
def propose(t: Taste, rng: np.random.Generator, explore: float, n: int = VARIANTS) -> list[np.ndarray]:
    """n style points: the first is the best guess, the others are Thompson draws that differ from it
    where the model is least sure (the posterior's own distance), so each choice teaches the most."""
    draws = [_sigmoid(DRAW_GAIN * t.draw(rng, 0.4 + 0.6 * explore)) for _ in range(96)]
    # Without choices the best guess is the middle of the space, which makes a dull edit: start from a draw.
    out = [t.values() if t.n else draws.pop()]
    gain = np.array([float(x @ t.w) for x in draws])
    gain = (gain - gain.min()) / max(1e-9, float(np.ptp(gain)))
    weight = 0.5 + 0.45 * explore                            # how much learning matters, next to pleasing
    while len(out) < n:
        apart = np.array([min(float((x - o) @ t.cov @ (x - o)) for o in out) for x in draws])
        apart = np.sqrt(apart / max(1e-9, float(apart.max())))
        best = int(np.argmax(weight * apart + (1 - weight) * gain))
        out.append(draws.pop(best))
        gain = np.delete(gain, best)
    return out


def _rng(*parts) -> np.random.Generator:
    """The same state gives the same draw, so a page reload does not change the pair."""
    return np.random.default_rng(int.from_bytes(hashlib.sha256("|".join(map(str, parts)).encode()).digest()[:8], "big"))


# ---------------------------------------------------------------------------
# Background rendering (one worker: ffmpeg already uses every core)
# ---------------------------------------------------------------------------
_jobs: "queue.Queue[tuple[str, planner.Plan]]" = queue.Queue()
_state_lock = threading.Lock()
_state = {"total": 0, "done": 0, "song": None, "error": None}
_worker: threading.Thread | None = None


def progress() -> dict:
    with _state_lock:
        return {"active": _state["done"] < _state["total"], **_state}


def _work() -> None:
    while True:
        edit_id, plan = _jobs.get()
        with _state_lock:
            _state["song"] = plan.song
        error = None
        try:
            row = db.get("edits", "id", edit_id)
            db.update("edits", "id", edit_id, {"status": "rendering", "updated_at": db.now_iso()})
            style = db.loads(row["style_vector"], {})
            path = config.settings.data_dir / row["render_path"]
            with studio._render_lock:
                style["duration_s"], safety = studio.produce(
                    song=plan.song, clip_ids=plan.clip_ids, options=studio.Options(**style["options"]), heard=plan.heard(),
                    track=plan.bed_kind == "track", out=path,
                    draw=lambda out, files, srt: planner.render(plan, out, files, srt))
            db.update("edits", "id", edit_id, {"status": "ready", "style_vector": db.dumps(style),
                                               "safety_json": db.dumps(safety), "updated_at": db.now_iso()})
        except Exception as exc:                             # a failed edit must not stop the worker
            error = str(exc) or type(exc).__name__
            log.warning("edit %s failed: %s", edit_id, error)
            if not isinstance(exc, studio.RenderError):     # RenderError messages are written for people
                error = "Rendering failed on the server. Make the variants again."
            try:
                style = db.loads((db.get("edits", "id", edit_id) or {}).get("style_vector"), {}) or {}
                db.update("edits", "id", edit_id, {"status": "failed", "updated_at": db.now_iso(),
                                                   "style_vector": db.dumps({**style, "error": error[:300]})})
            except Exception:
                log.exception("could not record the failure of edit %s", edit_id)
        finally:
            with _state_lock:
                _state["done"] += 1
                _state["error"] = error or _state["error"]
            _jobs.task_done()


def _enqueue(items: list[tuple[str, planner.Plan]]) -> None:
    global _worker
    with _state_lock:
        if _state["done"] >= _state["total"]:                # a new run
            _state.update(total=0, done=0, song=None, error=None)
        _state["total"] += len(items)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="style-render", daemon=True)
            _worker.start()
    for item in items:
        _jobs.put(item)


def recover() -> None:
    """At server start: variants that were waiting when the last server stopped will never render."""
    db.execute("UPDATE edits SET status = 'failed', updated_at = ? WHERE status IN ('planned', 'rendering')",
               (db.now_iso(),))


def create_batch(song: str, explore: float = DEFAULT_EXPLORE, artist: str = ARTIST,
                 options: studio.Options = studio.Options()) -> dict:
    """Plan three variants of a song at different points of the style space and queue their renders."""
    footage = planner.gather(song, options.blur_crowd)
    if not footage:
        raise HTTPException(409, f"No clips the artist may use for {song} yet.")
    taste = fit(choices(artist))
    made = db.query_one("SELECT COUNT(DISTINCT batch_id) AS n FROM edits WHERE song = ?", (song,))["n"]
    batch_id, now, items = uuid.uuid4().hex, db.now_iso(), []
    for i, point in enumerate(propose(taste, _rng("variants", artist, song, taste.n, made, explore), explore)):
        plan = planner.plan(song, dict(zip(KEYS, point)), footage)
        edit_id = uuid.uuid4().hex
        style = {"version": STYLE_VERSION, "target": {k: round(v, 4) for k, v in plan.target.items()},
                 "realized": plan.realized, "facts": planner.facts(plan), "explore": explore,
                 "options": asdict(options)}
        db.insert("edits", {
            "id": edit_id, "batch_id": batch_id, "variant": i, "song": song,
            "clip_ids": db.dumps(plan.clip_ids), "style_vector": db.dumps(style),
            "status": "planned", "render_path": f"renders/{edit_id}.mp4", "ai_label": studio.EDIT_LABEL,
            "provenance_json": db.dumps(planner.provenance(plan, edit_id)), "created_at": now, "updated_at": now})
        items.append((edit_id, plan))
    _enqueue(items)
    return {"batch_id": batch_id, "song": song, "edits": [e for e, _ in items], "explore": explore}


def prepare(options: studio.Options = studio.Options()) -> dict:
    """Render three variants for every song that has usable clips and fewer than three style edits like this."""
    queued, kept, skipped = [], [], []
    for s in config.SETLIST:
        song = s["title"]
        have = sum(1 for e in style_edits(song, ("ready", "planned", "rendering")) if e["style"]["options"] == asdict(options))
        if have >= VARIANTS:
            kept.append(song)
        elif not planner.gather(song, options.blur_crowd):
            skipped.append(song)
        else:
            create_batch(song, PREPARE_EXPLORE, options=options)
            queued.append(song)
    return {"queued": queued, "already_ready": kept, "no_clips": skipped, "rendering": progress()}


# ---------------------------------------------------------------------------
# Pairs and choices
# ---------------------------------------------------------------------------
def style_edits(song: str | None = None, statuses: tuple[str, ...] = ("ready",)) -> list[dict]:
    sql = f"SELECT *, rowid AS rid FROM edits e WHERE status IN ({','.join('?' * len(statuses))})" + db.no_test_edit("e")
    params: list = list(statuses)
    if song:
        sql += " AND song = ?"
        params.append(song)
    out = []
    for r in db.query_all(sql + " ORDER BY rowid", params):
        r["style"] = db.loads(r["style_vector"], {}) or {}
        if r["style"].get("version") == STYLE_VERSION:
            out.append(r)
    return out


def next_pair(song: str | None = None, explore: float = DEFAULT_EXPLORE, artist: str = ARTIST) -> tuple[dict, dict] | None:
    """Two ready edits of the same song that were not compared yet: each one the favorite of its own
    Thompson draw. The newest batch goes first, so fresh variants are seen at once."""
    judged = {frozenset((r["edit_a_id"], r["edit_b_id"])) for r in choices(artist)}
    by_batch: dict[tuple[str, str], list[dict]] = {}
    edits = style_edits(song)
    for e in edits:
        by_batch.setdefault((e["song"], e["batch_id"]), []).append(e)
    groups = sorted(by_batch.values(), key=lambda g: -max(e["rid"] for e in g))
    by_song: dict[tuple[str, bool], list[dict]] = {}          # with or without subtitles is not a question of style
    for e in edits:
        by_song.setdefault((e["song"], e["style"]["options"]["subtitles"]), []).append(e)
    taste = fit(choices(artist))
    rng = _rng("pair", artist, taste.n, song, round(explore, 2), len(edits))
    for group in groups + list(by_song.values()):
        open_to = {e["id"]: [o for o in group if o is not e and frozenset((e["id"], o["id"])) not in judged] for e in group}
        first = [e for e in group if open_to[e["id"]]]
        if not first:
            continue
        w1, w2 = taste.draw(rng, explore), taste.draw(rng, explore)
        a = max(first, key=lambda e: float(vec(e["style"]["realized"]) @ w1))
        b = max(open_to[a["id"]], key=lambda e: float(vec(e["style"]["realized"]) @ w2))
        return (a, b) if rng.random() < 0.5 else (b, a)      # no side is always the favorite
    return None


def choose(a_id: str, b_id: str, winner: str, artist: str = ARTIST) -> dict:
    a, b = db.get("edits", "id", a_id), db.get("edits", "id", b_id)
    if not a or not b or a_id == b_id:
        raise HTTPException(404, "Edit not found.")
    if a["song"] != b["song"] or any((db.loads(e["style_vector"], {}) or {}).get("version") != STYLE_VERSION for e in (a, b)):
        raise HTTPException(422, "Choose between two Style DNA edits of the same song.")
    if frozenset((a_id, b_id)) in {frozenset((r["edit_a_id"], r["edit_b_id"])) for r in choices(artist)}:
        raise HTTPException(409, "These two edits were already compared.")
    db.insert("style_choices", {"artist": artist, "edit_a_id": a_id, "edit_b_id": b_id, "winner": winner,
                                "created_at": db.now_iso()})
    return dna(artist)


def dna(artist: str = ARTIST) -> dict:
    rows = choices(artist)
    now, before = fit(rows), fit(rows[:-1])
    values, previous = now.values(), before.values()
    return {
        "artist": artist, "n_choices": now.n, "sentence": sentence(now),
        "dims": [{"key": k, "name": name, "low": low, "high": high, "value": round(float(values[i]), 4),
                  "previous": round(float(previous[i]), 4) if now.n else None,
                  "weight": round(float(now.w[i]), 4), "sd": round(float(now.sd[i]), 4)}
                 for i, (k, name, low, high) in enumerate(DIMS)],
        "ready": len(style_edits()), "rendering": progress(),
    }


# ---------------------------------------------------------------------------
# The written edit plan
# ---------------------------------------------------------------------------
PLAN_SYSTEM = """\
You write a short edit plan for a concert artist who is about to see a new vertical edit of their song. \
You get numbers about the planned cut and about the artist's taste (0 to 1 per dimension, 0.5 = no preference). \
Write 3 or 4 plain sentences, at most 80 words, in the present tense: how the edit opens, how it is paced, what it \
shows, and which of the artist's preferences it follows. Use only the numbers given. Never mention fans by \
name, credits, or anything not in the data. No headings, lists, markdown or emoji, and no advertising language."""


def plan_facts(song: str) -> tuple[dict, Taste]:
    taste = fit(choices())
    plan = planner.plan(song, dict(zip(KEYS, taste.values())))
    opening = plan.shots[0]
    return {
        "edit": planner.facts(plan),
        "opening_shot": {"zone": opening.clip.zone, "seconds": round(opening.dur, 2)},
        "style_of_this_edit": {name: {"value": plan.realized[k], "0": low, "1": high} for k, name, low, high in DIMS},
        "artist_taste": {name: round(float(v), 2) for (_, name, _, _), v in zip(DIMS, taste.values())},
        "choices_so_far": taste.n,
    }, taste


def simulated_plan(facts: dict, taste: Taste) -> str:
    e, opening = facts["edit"], facts["opening_shot"]
    sound = "the song's own track" if e["sound"] == "track" else "the clips' own sound"
    follows = sentence(taste) if taste.n >= MIN_CHOICES else "There are too few choices yet to follow a clear style."
    return (f"The edit of {e['song']} opens from {opening['zone'] or 'the crowd'} with a shot of {opening['seconds']:.1f} seconds. "
            f"It runs {e['length_s']:.0f} seconds over {sound}, in {e['shots']} shots from {e['clips']} clips, "
            f"{e['average_shot_s']:.1f} seconds each on average. {follows}")


def _ask_claude(facts: dict) -> tuple[str, str]:
    """(text, model). Same client, refusal fallback and settings as Moment Scan; raises ScanFailure."""
    model = config.settings.model
    request: dict = {"model": model, "max_tokens": PLAN_MAX_TOKENS, "system": PLAN_SYSTEM,
                     "messages": [{"role": "user", "content": "The planned edit and the artist's taste:\n"
                                                              + json.dumps(facts, ensure_ascii=False)}]}
    if not model.startswith(moment_scan.NO_EFFORT_PREFIXES):
        request["output_config"] = {"effort": "low"}
    client = moment_scan.make_client(PLAN_TIMEOUT_S)
    try:
        if model in moment_scan.FALLBACK_MODELS:
            try:
                response = client.beta.messages.create(**request, betas=[moment_scan.FALLBACK_BETA], fallbacks="default")
            except anthropic.BadRequestError:                # the fallback beta may not be enabled here
                response = client.messages.create(**request)
        else:
            response = client.messages.create(**request)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        raise moment_scan.ScanFailure("API key rejected", retryable=False) from exc
    except anthropic.RateLimitError as exc:
        raise moment_scan.ScanFailure("rate limited", retryable=True) from exc
    except anthropic.APIStatusError as exc:
        raise moment_scan.ScanFailure(f"API error {exc.status_code}", retryable=False) from exc
    except anthropic.APIConnectionError as exc:              # includes timeouts
        raise moment_scan.ScanFailure("could not reach the Claude API in time", retryable=True) from exc
    except anthropic.AnthropicError as exc:                  # e.g. no credentials configured
        raise moment_scan.ScanFailure("Claude client error", retryable=False) from exc
    text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()
    if response.stop_reason != "end_turn" or not text:
        raise moment_scan.ScanFailure(f"no complete answer ({response.stop_reason})", retryable=False)
    return text, response.model


def written_plan(song: str) -> dict:
    facts, taste = plan_facts(song)
    reason = None
    if config.settings.scan_mode == "claude":
        try:
            text, model = _ask_claude(facts)
            return {"song": song, "text": text, "label": "Written by Claude", "simulated": False, "model": model, "reason": None}
        except moment_scan.ScanFailure as exc:
            reason = exc.reason
            log.warning("edit plan: Claude failed (%s), using the simulated text", reason)
    return {"song": song, "text": simulated_plan(facts, taste), "label": "Simulated", "simulated": True, "model": None,
            "reason": reason}


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
router = APIRouter(tags=["style dna"])


class OptionsIn(BaseModel):
    blur_crowd: bool = Field(default=True, description="Blur the crowd's faces (Privacy Guard).")
    subtitles: bool = Field(default=False, description="Burn in the song's lyrics.")

    def options(self) -> studio.Options:
        return studio.Options(blur_crowd=self.blur_crowd, subtitles=self.subtitles)


class VariantsIn(OptionsIn):
    song: str
    explore: float = Field(default=DEFAULT_EXPLORE, ge=0, le=1, description="0 = Safe, 1 = Explore.")


class ChoiceIn(BaseModel):
    a: str = Field(max_length=64)
    b: str = Field(max_length=64)
    winner: Literal["a", "b", "tie"]


class PlanIn(BaseModel):
    song: str


@router.get("/api/studio/style")
def get_style() -> dict:
    """The learned Style DNA: one value per dimension (0-1), the value before the last choice, and the sentence."""
    return dna()


@router.post("/api/studio/variants", status_code=202)
def post_variants(body: VariantsIn) -> dict:
    """Plan three variants of a song (different points of the style space) and render them in the background."""
    return {**create_batch(studio._song_or_404(body.song), body.explore, options=body.options()), "rendering": progress()}


@router.get("/api/studio/pair")
def get_pair(song: str | None = None, explore: float = Query(DEFAULT_EXPLORE, ge=0, le=1)) -> dict:
    """Two ready edits of one song to choose between, or null when every ready pair was compared."""
    pair = next_pair(studio._song_or_404(song) if song else None, explore)
    if not pair:
        return {"pair": None, "rendering": progress()}
    return {"pair": {k: studio._edit_out(e).model_dump() for k, e in zip(("a", "b"), pair)}, "rendering": progress()}


@router.post("/api/studio/choices", status_code=201)
def post_choice(body: ChoiceIn) -> dict:
    """The artist prefers A or B, or can't decide. Returns the updated Style DNA."""
    return choose(body.a, body.b, body.winner)


@router.post("/api/studio/style/reset")
def post_style_reset() -> dict:
    """Forget every choice (for example after a rehearsal). The edits stay."""
    db.execute("DELETE FROM style_choices WHERE artist = ?", (ARTIST,))
    return dna()


@router.post("/api/studio/prepare", status_code=202)
def post_prepare(body: OptionsIn | None = None) -> dict:
    """Prepare for demo: render three variants for every song that has none yet, in the background."""
    return prepare((body or OptionsIn()).options())


@router.post("/api/studio/plan")
def post_plan(body: PlanIn) -> dict:
    """A short written plan for the next edit of a song: by Claude, or simulated (said in `label`)."""
    try:
        return written_plan(studio._song_or_404(body.song))
    except studio.RenderError as exc:
        raise HTTPException(409, str(exc)) from exc
