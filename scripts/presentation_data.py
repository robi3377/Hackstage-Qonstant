#!/usr/bin/env python3
"""Every number and every sentence with a number in docs/presentation, from the running demo.

    python scripts/presentation_data.py       (after capture_screens.py, on the same state)

Calls the endpoints the screens call and writes docs/presentation/data.json. "rules" are the product's own constants
(backend/app/config.py and the matcher), so the text cannot drift from the code. index.html shows these values by key;
build_presentation.py stops if a page has a number that does not come from here.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime

import capture_screens
import presentation_state as state

sys.path.insert(0, str(state.ROOT / "backend"))


def one(items, **match):
    return next(x for x in items if all(x[k] == v for k, v in match.items()))


def collect() -> dict:
    from app import config, matcher, style_dna

    get = lambda path: state.api("GET", path)                       # noqa: E731
    health, show, pulse, brand = get("/api/health"), get("/api/show"), get("/api/pulse"), get("/api/brand")
    funnel, scan, posts, board = (get(f"/api/{p}") for p in ("dashboard/funnel", "dashboard/scan", "dashboard/posts", "leaderboard"))
    style, prefs, queue, songs = (get(f"/api/{p}") for p in ("studio/style", "artist/preferences", "artist/review/queue?n=1", "studio/songs"))
    challenges, sim = get("/api/challenges?status=all"), get("/api/demo/bandit-simulation")
    venue, points, rules = get("/api/venue"), get("/api/venue/viewpoints"), get("/api/passport/rules")
    estimate = state.api("POST", "/api/venue/estimate", {"sponsor_id": "quilla", **capture_screens.BANNER_SPOT})
    crowd = get("/api/crowd/live")

    steps = {s["key"]: s for s in funnel["steps"]}
    kinds = {k["key"]: k for k in scan["kinds"]}
    gaps_in = {}
    for g in pulse["gaps"]:
        gaps_in[g["zone"]] = gaps_in.get(g["zone"], 0) + 1
    worst = max(gaps_in, key=gaps_in.get)
    top = max(pulse["peaks"], key=lambda p: p["energy"])
    zentrix = one(brand["sponsors"], id="zentrix")
    half = (sim["rounds"] + 1) // 2 - 1
    matched, random = sim["policies"]["thompson"], sim["policies"]["random"]
    tfidf = sim["policies"]["relevance"]
    merged = [z for g in pulse["zone_groups"] if g["merged"] for z in g["zones"]]
    best = next(e for e in posts["edits"] if e["ready"])
    fan = fan_story()
    return {
        "made": {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "version": health["version"], "scan_mode": health["scan_mode"]},
        "show": {"artist": show["artist"], "name": show["name"].split(" - ")[1].replace(" (demo)", ""), "venue": venue["name"],
                 "date": datetime.fromisoformat(show["start"]).strftime("%d %B %Y").lstrip("0"), "minutes": show["duration_s"] // 60,
                 "songs": len(show["setlist"]), "zones": len(show["zones"]), "brands": len(show["sponsors"])},
        "fans": {"accounts": steps["accounts"]["count"], "simulated": steps["accounts"]["simulated"],
                 "points": funnel["points"]["earned"], "on_leaderboard": board["total"],
                 "took_challenge": steps["took_challenge"]["count"]},
        "clips": {"all": funnel["clips"], "with_video": scan["with_video"], "no_video": kinds["virtual"]["clips"],
                  "useful": pulse["totals"]["useful_clips"], "ai_generated": ai_generated(), "usable_by_artist": sum(s["usable_clips"] for s in songs)},
        "pulse": {"covered": pulse["totals"]["covered_share"], "gaps": len(pulse["gaps"]), "worst_zone": worst, "worst_gaps": gaps_in[worst],
                  "closed": sum(1 for c in challenges if c["source"] == "show_pulse" and c["closed_reason"] == "covered"),
                  "top_moment": top["label"], "merged_zones": " and ".join(merged), "first_gap": pulse["gaps"][0]["label"],
                  "first_gap_zone": pulse["gaps"][0]["zone"]},
        "brand": {"name": zentrix["sponsor"], "short": zentrix["short"], "adjusted": zentrix["adjusted"], "raw": zentrix["exposure"],
                  "seconds": zentrix["seconds"], "clips": zentrix["clips"], "best_song": zentrix["best_song"],
                  "place_zone": zentrix["suggestions"][0]["zone"], "place_song": zentrix["suggestions"][0]["song"],
                  "place_gain": zentrix["suggestions"][0]["gain"]},
        "venue": {"points": estimate["points"], "delta": estimate["delta"], "from": estimate["main_zone"], "clips": len(points["viewpoints"]),
                  "hidden": points["hidden"], **venue_size(venue)},
        "style": {"choices": style["n_choices"], "sentence": style["sentence"], "dimensions": len(style["dims"]), "edits": posts["ready"],
                  "best_match": best["match"], "best_song": best["song"]},
        "review": {"decisions": prefs["n_decisions"], "simulated": prefs["n_simulated"], "sentence": taste(prefs["sentence"]),
                   "waiting": queue["remaining"], "left_out": queue["left_out"]["count"]},
        "matcher": {"rounds": sim["rounds"], "runs": sim["runs"], "half_matcher": round(matched["mean"][half]), "half_random": round(random["mean"][half]),
                    "lift": matched["mean"][half] / random["mean"][half] - 1, "end_matcher": round(matched["mean"][-1]),
                    "end_random": round(random["mean"][-1]), "end_tfidf": round(tfidf["mean"][-1])},
        "scan": {"clips": sum(k["clips"] for key, k in kinds.items() if key != "virtual"), "by_claude": kinds["claude"]["clips"],
                 "seconds": kinds["mock"]["avg_s"], "cost": scan["cost"]["per_clip_usd"], "tokens": scan["cost"]["input_tokens_per_clip"],
                 "model": scan["model"], "prices_as_of": scan["cost"]["prices_as_of"]},
        "fan": fan,
        "crowd": {"people": crowd["people"]},
        "rules": {"chunk_mb": config.UPLOAD_CHUNK_BYTES // 2 ** 20, "cap": config.POINTS_CAP_PER_TICKET, "expiry_days": config.POINTS_EXPIRY_DAYS,
                  "frames": health["max_frames"], "k": config.K_ANONYMITY, "offers": matcher.MAX_OFFERS, "open": matcher.MAX_OPEN,
                  "parent_age": config.PARENT_CONSENT_BELOW_AGE, "license_age": config.LICENSE_MIN_AGE, "levels": len(rules["levels"]),
                  "variants": style_dna.VARIANTS, "test_clips_hidden": hidden_test_clips()},
    }


def taste(sentence: str) -> str:
    """"Ranked by your 10 decisions (10 simulated): you skip ..." -> "You skip ...", as the Artist page shows it."""
    text = sentence.split(": ", 1)[-1]
    return text[0].upper() + text[1:]


def venue_size(venue: dict) -> dict:
    xs, ys = [p[0] for p in venue["outline"]], [p[1] for p in venue["outline"]]
    return {"width_m": max(xs) - min(xs), "depth_m": max(ys) - min(ys)}


def database():
    import sqlite3
    return sqlite3.connect(f"file:{(state.DATA_DIR / 'afterglow.db').as_posix()}?mode=ro", uri=True)


def ai_generated() -> int:
    with database() as db:
        return db.execute("SELECT COUNT(*) FROM clips WHERE source = 'ai_generated'").fetchone()[0]


def hidden_test_clips() -> int:
    with database() as db:
        return db.execute("SELECT COUNT(*) FROM clips WHERE source = 'synthetic_test'").fetchone()[0]


def fan_story() -> dict:
    """The fan of the phone screens, through the fan's own login."""
    import urllib.request
    account = json.loads(capture_screens.ACCOUNT.read_text(encoding="utf-8"))
    token = state.api("POST", "/api/fanlink/login", {"ticket_code": account["ticket"], "password": account["password"]})["token"]

    def get(path):
        req = urllib.request.Request(state.BASE + path, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.loads(res.read())
    clips, points, recap, board, me = (get(p) for p in ("/api/me/clips", "/api/me/points", "/api/me/highlight", "/api/leaderboard", "/api/me"))
    done = next(c for c in clips if "challenge" in (c["earned"] or ""))
    return {"ticket": account["ticket"], "handle": me["leaderboard"]["handle"], "clips": len(clips), "points": points["balance"],
            "earned_line": done["earned"], "challenge_song": done["song"], "challenge_points": int(done["earned"].split(":")[0]),
            "recap_s": round(recap["recap"]["duration_s"]), "recap_clips": recap["recap"]["clips"], "rank": board["me"]["rank"], "of": board["total"]}


def main() -> int:
    with state.server():
        data = collect()
    path = state.DOCS / "data.json"
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{path.relative_to(state.ROOT).as_posix()}: {sum(len(v) for v in data.values())} values")
    return 0


if __name__ == "__main__":
    sys.exit(main())
