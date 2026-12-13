"""Role dashboards: numbers the tabs of /app/dashboard.html lead with that no single module owns.

- GET /api/dashboard/funnel  tickets -> accounts -> fans who filmed -> fans who took a challenge: each step's count,
                             the share of the step before, how many are simulated fans, and the points fans earned.
- GET /api/dashboard/scan    Moment Scan status: real AI or simulated, clips analyzed per kind, average time, and the
                             cost. Measured from Claude's own token counts when there are some; otherwise estimated
                             from the request Moment Scan would send (frames, prompt, schema) and Claude's list price.
- GET /api/dashboard/posts   the artist's edits, each marked ready to post when every Privacy Guard step is on the
                             file, in order of their Style DNA match. Views and likes are SIMULATED: no edit is posted
                             anywhere, and the numbers are invented, the same every time for the same edit.
"""

from __future__ import annotations

import hashlib

from fastapi import APIRouter
from pydantic import BaseModel

from . import config, db, moment_scan, pipeline, studio, style_dna

router = APIRouter(tags=["dashboards"])


# ---------------------------------------------------------------------------
# Funnel
# ---------------------------------------------------------------------------
def funnel() -> dict:
    tickets = db.query_one("SELECT COUNT(*) AS n, COALESCE(SUM(kind = 'simulated'), 0) AS sim FROM tickets")
    accounts = db.query_one("SELECT COUNT(*) AS n, COALESCE(SUM(is_simulated), 0) AS sim FROM fans")
    filmed = db.query_one(
        "SELECT COUNT(DISTINCT c.fan_id) AS n, COUNT(DISTINCT CASE WHEN f.is_simulated = 1 THEN c.fan_id END) AS sim, "
        "COUNT(*) AS clips FROM clips c JOIN fans f ON f.id = c.fan_id WHERE c.status != 'failed'")
    took = db.query_one(
        "SELECT COUNT(DISTINCT e.fan_id) AS n, COUNT(DISTINCT CASE WHEN f.is_simulated = 1 THEN e.fan_id END) AS sim, "
        "COUNT(*) AS taken FROM challenge_events e JOIN fans f ON f.id = e.fan_id WHERE e.event = 'accepted'")
    steps = [
        {"key": "tickets", "label": "Tickets", "count": tickets["n"], "simulated": tickets["sim"], "detail": None},
        {"key": "accounts", "label": "Accounts", "count": accounts["n"], "simulated": accounts["sim"],
         "detail": "one per ticket"},
        {"key": "filmed", "label": "Filmed a clip", "count": filmed["n"], "simulated": filmed["sim"],
         "detail": f"{filmed['clips']} clip{'' if filmed['clips'] == 1 else 's'}"},
        {"key": "took_challenge", "label": "Took a challenge", "count": took["n"], "simulated": took["sim"],
         "detail": f"{took['taken']} challenge{'' if took['taken'] == 1 else 's'} taken"},
    ]
    for prev, step in zip([None, *steps], steps):
        step["from_previous"] = (round(step["count"] / prev["count"], 4) if prev and prev["count"] else None)
    earned = db.query_all("SELECT fan_id, SUM(amount) AS pts FROM points WHERE amount > 0 GROUP BY fan_id")
    return {
        "steps": steps, "clips": filmed["clips"],
        "points": {"earned": sum(r["pts"] for r in earned), "cap": config.POINTS_CAP_PER_TICKET,
                   "fans_at_cap": sum(1 for r in earned if r["pts"] >= config.POINTS_CAP_PER_TICKET)},
    }


# ---------------------------------------------------------------------------
# Moment Scan status
# ---------------------------------------------------------------------------
KINDS = [  # key, label (as on the dashboard)
    ("claude", "Analyzed by Claude"),
    ("mock_fallback", "Simulated after Claude failed"),
    ("mock", "Simulated analysis"),
    ("virtual", "Seeded, no video"),
]


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def scan_status() -> dict:
    s = config.settings
    groups: dict[str, list[tuple[dict, dict]]] = {k: [] for k, _ in KINDS}
    failed = waiting = 0
    for r in db.query_all("SELECT status, width, height, duration_s, scan_json FROM clips"):
        if r["status"] == "failed":
            failed += 1
            continue
        if not r["scan_json"]:
            waiting += r["status"] in ("uploaded", "analyzing")
            continue
        meta = (db.loads(r["scan_json"], {}) or {}).get("_meta") or {}
        key = "virtual" if meta.get("virtual") else meta.get("mode", "mock")
        groups.setdefault(key, []).append((r, meta))

    model = s.model
    priced = moment_scan.price(model)
    spent = 0.0
    spent_estimated = False
    measured: list[tuple[int, int]] = []
    kinds = []
    for key, label in KINDS:
        rows = groups.get(key, [])
        fresh = [m for _, m in rows if not m.get("cached")]
        tokens_in = sum(m.get("input_tokens") or 0 for _, m in rows)
        tokens_out = sum(m.get("output_tokens") or 0 for _, m in rows)
        cost = 0.0 if key == "mock" else None            # the simulated analysis sends nothing to Claude
        if key in ("claude", "mock_fallback"):
            cost = 0.0
            for r, m in rows:
                if m.get("cached"):
                    continue                     # a cached analysis sent nothing to Claude
                if m.get("input_tokens") is not None:
                    c = moment_scan.cost_usd(m.get("model") or model, m["input_tokens"], m.get("output_tokens") or 0)
                    if key == "claude" and m["input_tokens"]:
                        measured.append((m["input_tokens"], m.get("output_tokens") or 0))
                elif key == "claude":            # from before token counts were kept: estimate it
                    est_in, est_out = _estimate(r, m)
                    c = moment_scan.cost_usd(m.get("model") or model, est_in, est_out)
                    spent_estimated = True
                else:
                    c = 0.0
                cost += c or 0.0
            spent += cost
        kinds.append({"key": key, "label": label, "clips": len(rows), "cached": len(rows) - len(fresh),
                      "avg_s": _avg([m.get("analysis_ms", 0) / 1000 for m in fresh]) if key != "virtual" else None,
                      "input_tokens": tokens_in, "output_tokens": tokens_out,
                      "cost_usd": round(cost, 4) if cost is not None else None})

    with_video = [(r, m) for k in ("claude", "mock_fallback", "mock") for r, m in groups.get(k, [])]
    if measured:
        per_in = sum(i for i, _ in measured) / len(measured)
        per_out = sum(o for _, o in measured) / len(measured)
        image = None
        basis = "measured"
    else:
        est = [_estimate(r, m) for r, m in with_video] or [_estimate({}, {"frames_analyzed": s.max_frames})]
        per_in = sum(i for i, _ in est) / len(est)
        per_out = moment_scan.OUTPUT_TOKENS_GUESS
        image = round(sum(moment_scan.image_tokens(r.get("width"), r.get("height")) * (m.get("frames_analyzed") or 0)
                          for r, m in with_video) / len(with_video)) if with_video else \
            moment_scan.image_tokens(None, None) * s.max_frames
        basis = "estimate"
    per_clip = moment_scan.cost_usd(model, int(per_in), int(per_out))
    reasons: dict[str, int] = {}
    for _, m in groups.get("mock_fallback", []):
        reason = m.get("fallback_reason") or "unknown"
        reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "mode": s.scan_mode, "model": model, "effort": s.scan_effort, "key_present": s.has_api_key,
        "real_ai": s.scan_mode == "claude" and s.has_api_key,
        "queue": pipeline.pending(), "waiting": waiting, "failed": failed,
        "with_video": len(with_video), "kinds": kinds,
        "fallback_reasons": [{"reason": k, "clips": v} for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])][:3],
        "cost": {
            "spent_usd": round(spent, 4), "spent_estimated": spent_estimated,
            "per_clip_usd": round(per_clip, 4) if per_clip is not None else None, "basis": basis,
            "basis_clips": len(measured) if measured else len(with_video),
            "input_tokens_per_clip": int(per_in), "image_tokens_per_clip": image, "output_tokens_per_clip": int(per_out),
            "all_with_video_usd": round(per_clip * len(with_video), 2) if per_clip is not None else None,
            "price_in_per_mtok": priced[0] if priced else None, "price_out_per_mtok": priced[1] if priced else None,
            "prices_as_of": moment_scan.PRICES_AS_OF,
        },
    }


def _estimate(row: dict, meta: dict) -> tuple[int, int]:
    """(input, output) tokens Moment Scan's request would use for this clip with Claude."""
    frames = meta.get("frames_analyzed") or 0
    images = moment_scan.image_tokens(row.get("width"), row.get("height")) * frames
    return images + moment_scan.text_tokens(row.get("duration_s"), frames), moment_scan.OUTPUT_TOKENS_GUESS


# ---------------------------------------------------------------------------
# Edits ready to post
# ---------------------------------------------------------------------------
CHECKS = (("faces_blurred", "the crowd blur"), ("ai_label", "the AI label"), ("provenance", "a provenance manifest"))


def simulated_reach(edit_id: str) -> tuple[int, int]:
    """Invented views and likes for the demo, fixed per edit. Nothing is posted; nothing here is measured."""
    h = hashlib.sha256(f"afterglow-reach|{edit_id}".encode()).digest()
    u1, u2 = (int.from_bytes(h[i:i + 4], "big") / 2 ** 32 for i in (0, 4))
    views = int(round(1200 + 46000 * u1 ** 2, -1))
    return views, int(round(views * (0.04 + 0.08 * u2)))


def posts() -> dict:
    taste = style_dna.fit(style_dna.choices())
    learned = taste.n >= style_dna.MIN_CHOICES
    out = []
    for r in db.query_all("SELECT * FROM edits e WHERE status = 'ready'" + db.no_test_edit("e")
                          + " ORDER BY created_at DESC, rowid DESC"):
        e = studio._edit_out(r)
        safety = e.safety.model_dump()
        missing = [name for key, name in CHECKS if not safety.get(key)]
        realized = (db.loads(r["style_vector"], {}) or {}).get("realized")
        match = None
        if learned and realized:
            match = round(float(style_dna._sigmoid(taste.w @ (style_dna.vec(realized) - 0.5))), 4)
        views, likes = simulated_reach(r["id"])
        out.append({"id": r["id"], "song": e.song, "duration_s": e.duration_s, "clip_count": e.clip_count,
                    "created_at": e.created_at, "video_url": e.video_url, "safety": safety,
                    "ready": not missing, "missing": missing, "match": match,
                    "not_for_licensing": bool(safety.get("not_licensable_clips")),
                    "views": views, "likes": likes})
    if learned:
        out.sort(key=lambda p: (not p["ready"], -(p["match"] if p["match"] is not None else -1)))
    else:
        out.sort(key=lambda p: not p["ready"])          # stable: newest first within each group
    ready = [p for p in out if p["ready"]]
    return {
        "edits": out, "ready": len(ready), "not_ready": len(out) - len(ready),
        "ordered_by": "style" if learned else "newest", "n_choices": taste.n,
        "views": sum(p["views"] for p in ready), "likes": sum(p["likes"] for p in ready),
        "simulated_reach": True,
        "note": "Simulated: no edit has been posted anywhere. Views and likes are invented for the demo.",
    }


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class FunnelOut(BaseModel):
    steps: list[dict]
    clips: int
    points: dict


class PostsOut(BaseModel):
    edits: list[dict]
    ready: int
    not_ready: int
    ordered_by: str
    n_choices: int
    views: int
    likes: int
    simulated_reach: bool
    note: str


@router.get("/api/dashboard/funnel", response_model=FunnelOut)
def get_funnel() -> dict:
    """Tickets, accounts, fans who filmed, fans who took a challenge; counts include simulated fans (said per step)."""
    return funnel()


@router.get("/api/dashboard/scan")
def get_scan() -> dict:
    """Moment Scan status for the organizer: mode, clips analyzed per kind, average time, cost (measured or estimated)."""
    return scan_status()


@router.get("/api/dashboard/posts", response_model=PostsOut)
def get_posts() -> dict:
    """The artist's edits, ready to post when every Privacy Guard step is on the file. Views and likes are simulated."""
    return posts()
