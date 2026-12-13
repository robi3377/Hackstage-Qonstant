"""Demo seed: simulated fans and clips, so every dashboard has data. Idempotent.

    python -m app.seed                 (from backend/; --synthetic N renders fewer synthetic clips)

1. 30 simulated fans (tickets AG-SIM-0001 ... AG-SIM-0030) spread over the zones, with
   age groups and Clip Passport choices. Two of them are under 16: one with a parent's
   confirmation, one without (that fan's clips are held, so they never count).
   Each simulated fan can log in through the normal API with a password derived from
   the server's secret (simulated_fan_password), so scripts upload as them.
   Each fan also has favorite songs (they film those more), an eagerness to take challenges
   and a filming skill: the simulated behavior behind the live demo and the bandit simulation.
   On the leaderboard about half are anonymous, a third public with an invented nickname, the rest hidden.
2. About 200 "virtual" clips: no video, a Moment Scan record generated directly from a
   simulated show (energy curve, venue layout for the sponsor banners). Stored with
   source "simulated", scan mode "mock" and `_meta.virtual = true`. Every zone films every
   song section, except BLIND_CELLS: a few intense sections left unfilmed from one zone on
   purpose. Those are the coverage gaps that Show Pulse finds and the Challenge Matcher
   turns into challenges.
3. 10 short synthetic videos (scripts/make_synthetic_clip.py) uploaded through the
   same API as a fan (log in, 2 MB chunks, complete), then analyzed by the real
   pipeline: Moment Scan, Clip Passport, points. Clip source "synthetic_test": they serve the tests and the
   smoke flow, and artist- and fan-facing lists leave them out.
4. Three sponsored challenges (SPONSORED_CHALLENGES), each with a points budget.
5. The venue plan (venue_layout.json): the actual banner positions, and the estimated viewpoint and
   wall hits of every clip that counts (venue_plan.ensure).

Running it again adds nothing that is already there (tickets, fans, virtual clips by a
fixed id, synthetic clips by their upload file name, sponsored challenges by title).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import importlib.util
import math
import random
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Callable, Iterator

import numpy as np

from . import challenges, config, db, fanlink, media, moment_scan, passport, rewards, venue_plan
from .schemas import MomentScanRecord, ScanMeta, SponsorSighting, TimeRange

SEED = 2026
FANS_PER_ZONE = {"Front-Left": 8, "Front-Right": 7, "Back-Left": 5, "Back-Right": 4, "Stands": 6}
NICKNAMES = ["Juniper", "Moss", "Tangerine", "Pixel", "Wren", "Biscuit", "Nova K", "Otter", "Sable", "Fig"]   # invented
HIDDEN_FANS = 5
SIMULATED_FAN_PBKDF2_ITERATIONS = 20_000   # the password is a 192-bit secret, so stretching adds nothing
EXTRA_VIRTUAL_CLIPS = 12
ZONE_WEIGHTS = {"Front-Left": 0.27, "Front-Right": 0.27, "Back-Left": 0.17, "Back-Right": 0.12, "Stands": 0.17}
ZONE_ENERGY = {"Front-Left": 0.05, "Front-Right": 0.05, "Back-Left": -0.02, "Back-Right": -0.03, "Stands": -0.06}

# Zone x song section cells no virtual clip touches: the coverage gaps of the demo (the back
# and the stands film less). All are intense sections, well inside the top half by energy,
# so Show Pulse ranks every one of them as a gap.
BLIND_CELLS = {
    ("Back-Right", "Neon Ferry", "final chorus"), ("Stands", "Neon Ferry", "chorus 1"),
    ("Back-Left", "Glass Tide", "chorus 1"), ("Front-Left", "Glass Tide", "chorus 2"),
    ("Stands", "Glass Tide", "chorus 2"), ("Back-Right", "Glass Tide", "final chorus"),
    ("Back-Right", "Low Orbit Love", "chorus 1"), ("Back-Left", "Low Orbit Love", "chorus 2"),
    ("Stands", "Low Orbit Love", "final chorus"),
    ("Back-Left", "Afterglow", "chorus 1"), ("Stands", "Afterglow", "chorus 2"),
    ("Front-Right", "Afterglow", "bridge"), ("Back-Right", "Afterglow", "final chorus"),
}

# Sponsored challenges (fictional sponsors and show moments): any zone, a reward per clip and a
# points budget from the sponsor. The challenge closes when the budget cannot pay another reward.
SPONSORED_CHALLENGES = [
    {"sponsor": "Zentrix Energy", "title": "Zentrix: film the confetti moment", "song": "Afterglow",
     "section": "final chorus", "reward_points": 40, "budget_points": 400,
     "description": "The confetti drop in the encore's final chorus. Any zone counts."},
    {"sponsor": "Lunora Mobile", "title": "Lunora: catch the LED wall in Low Orbit Love", "song": "Low Orbit Love",
     "section": "chorus 2", "reward_points": 30, "budget_points": 300,
     "description": "The LED wall lights up in the second chorus. Any zone counts."},
    {"sponsor": "Quilla Water", "title": "Quilla: the lighters in Paper Comets", "song": "Paper Comets",
     "section": "final chorus", "reward_points": 25, "budget_points": 200,
     "description": "The slow last chorus of the ballad. Any zone counts."},
]

# How intense each song is (Paper Comets is the ballad, the encore is the peak).
SONG_INTENSITY = {"Neon Ferry": 0.62, "Glass Tide": 0.7, "Paper Comets": 0.5, "Low Orbit Love": 0.74,
                  "Afterglow": 0.86}

# Venue layout (fictional): three banners above the stage, Zentrix Energy on the left,
# Lunora Mobile in the middle, Quilla Water on the right. Per zone and sponsor: chance
# to be in view, logo size range (% of the frame) and where it shows up in the frame.
VIEW = {
    "Front-Left": {"Zentrix Energy": (0.65, (3.5, 9.0), ("top-left", "top-center")),
                   "Lunora Mobile": (0.45, (2.0, 5.0), ("top-center", "top-right")),
                   "Quilla Water": (0.2, (0.8, 2.0), ("top-right",))},
    "Front-Right": {"Quilla Water": (0.65, (3.5, 9.0), ("top-right", "top-center")),
                    "Lunora Mobile": (0.45, (2.0, 5.0), ("top-center", "top-left")),
                    "Zentrix Energy": (0.2, (0.8, 2.0), ("top-left",))},
    "Back-Left": {"Zentrix Energy": (0.5, (1.5, 3.5), ("top-left", "top-center")),
                  "Lunora Mobile": (0.5, (1.2, 3.0), ("top-center",)),
                  "Quilla Water": (0.4, (0.8, 2.0), ("top-center", "top-right"))},
    "Back-Right": {"Quilla Water": (0.5, (1.5, 3.5), ("top-right", "top-center")),
                   "Lunora Mobile": (0.5, (1.2, 3.0), ("top-center",)),
                   "Zentrix Energy": (0.4, (0.8, 2.0), ("top-center", "top-left"))},
    "Stands": {"Zentrix Energy": (0.55, (0.8, 2.2), ("top-left",)),
               "Lunora Mobile": (0.55, (0.8, 2.0), ("top-left", "top-center")),
               "Quilla Water": (0.35, (0.6, 1.5), ("top-center",))},
}
LED_SPONSOR = "Lunora Mobile"      # also on the LED screen during the big moments
LED_ENERGY = 0.75

# Synthetic videos: zone, song, section, banner, seconds. None of them is in a blind cell.
SYNTHETIC_PLAN = [
    ("Front-Left", "Neon Ferry", "chorus 2", "Zentrix Energy", 8),
    ("Front-Right", "Glass Tide", "final chorus", "Quilla Water", 10),
    ("Back-Left", "Glass Tide", "verse 1", "Lunora Mobile", 7),
    ("Stands", "Paper Comets", "chorus 1", "Zentrix Energy", 9),
    ("Front-Left", "Paper Comets", "final chorus", "Lunora Mobile", 8),
    ("Front-Right", "Low Orbit Love", "chorus 2", "Quilla Water", 12),
    ("Back-Left", "Low Orbit Love", "final chorus", "Zentrix Energy", 8),
    ("Back-Right", "Afterglow", "chorus 2", "Lunora Mobile", 10),
    ("Front-Left", "Afterglow", "final chorus", "Zentrix Energy", 12),
    ("Stands", "Afterglow", "bridge", "Quilla Water", 9),
]

SYNTHETIC_SIZE = (720, 1280)        # width, height of the synthetic videos

_NAMESPACE = uuid.UUID("6f1f0b8e-3c1a-4c55-9a77-a1f7e2c0d001")
Log = Callable[[str], None]


# ---------------------------------------------------------------------------
# Simulated fans
# ---------------------------------------------------------------------------
def simulated_fan_password(ticket_code: str) -> str:
    """Password of a simulated fan: derived from the server's secret, never stored or printed."""
    digest = hmac.new(fanlink.session_secret(), f"afterglow-simulated-fan:{ticket_code}".encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(digest.digest()[:24]).decode("ascii")


def fan_profiles() -> list[dict]:
    """The 30 simulated fans: ticket, zone, age group, Passport choice and filming habits.

    Favorite songs, eagerness and skill come from their own random stream, so adding them did
    not change the other traits.
    """
    rng = random.Random(SEED)
    habits = random.Random(SEED + 7)
    looks = random.Random(SEED + 11)
    songs = [s["title"] for s in config.SETLIST]
    zones = [z for z, n in FANS_PER_ZONE.items() for _ in range(n)]
    profiles = []
    for i, (code, zone) in enumerate(zip(config.simulated_ticket_codes(), zones)):
        if i == len(zones) - 2:
            age, parent, consent = "under16", True, "artist_use"
        elif i == len(zones) - 1:
            age, parent, consent = "under16", False, "artist_use"       # held: no parent confirmation
        elif i in (6, 13, 19, 23):
            age, parent, consent = "16to17", False, rng.choice(["artist_use", "artist_use", "private"])
        else:
            age, parent = "adult", False
            consent = rng.choices(["artist_license", "artist_use", "private"], weights=[0.6, 0.3, 0.1])[0]
        profiles.append({
            "ticket_code": code, "zone": zone, "age_group": age, "parent_consent": parent,
            "consent_level": consent, "shake": round(rng.uniform(0.03, 0.25), 3),
            "sharpness": round(rng.uniform(180, 700), 1),
            "favorites": sorted(habits.sample(songs, 2), key=songs.index),
            "eagerness": round(habits.uniform(0.3, 0.75), 2),      # how readily they take a challenge
            "skill": round(habits.uniform(0.55, 0.95), 2),         # how often they then film it
            "visibility": "anonymous", "display_name": None,
        })
    order = looks.sample(profiles, len(profiles))
    grown = [p for p in order if fanlink.may_be_public(p["age_group"])]           # under 16: never public
    for p, name in zip(grown, NICKNAMES):
        p.update(visibility="public", display_name=name)
    for p in [p for p in order if p["visibility"] != "public"][:HIDDEN_FANS]:
        p["visibility"] = "hidden"
    return profiles


def ensure_leaderboard_choices() -> int:
    """Give the simulated fans that exist their leaderboard choice (also in databases from before the leaderboard)."""
    with db.transaction() as conn:
        return sum(conn.execute(
            "UPDATE fans SET leaderboard_visibility = ?, display_name = ? WHERE ticket_code = ? AND is_simulated = 1 "
            "AND (leaderboard_visibility != ? OR display_name IS NOT ?)",
            (p["visibility"], p["display_name"], p["ticket_code"], p["visibility"], p["display_name"])).rowcount
            for p in fan_profiles())


def ensure_simulated_fans() -> list[dict]:
    """Create the simulated fans that are missing. Returns every profile with its fan_id."""
    profiles = fan_profiles()
    now = db.now_iso()
    existing = {r["ticket_code"] for r in db.query_all("SELECT ticket_code FROM fans")}
    # Hashed before the transaction: session_secret() may write the secret through its own connection.
    hashes = {p["ticket_code"]: fanlink.hash_password(simulated_fan_password(p["ticket_code"]),
                                                      iterations=SIMULATED_FAN_PBKDF2_ITERATIONS)
              for p in profiles if p["ticket_code"] not in existing}
    with db.transaction() as conn:
        for p in profiles:
            conn.execute("INSERT OR IGNORE INTO tickets(code, kind, zone, created_at) VALUES (?, 'simulated', ?, ?)",
                         (p["ticket_code"], p["zone"], now))
            fan = conn.execute("SELECT id FROM fans WHERE ticket_code = ?", (p["ticket_code"],)).fetchone()
            if fan is None:
                permissions = {"passport": {"consent_level": p["consent_level"], "accepted_at": now}}
                p["fan_id"] = db.insert("fans", {
                    "ticket_code": p["ticket_code"],
                    "password_hash": hashes[p["ticket_code"]],
                    "age_group": p["age_group"], "parent_consent": int(p["parent_consent"]),
                    "permissions": db.dumps(permissions), "is_simulated": 1, "created_at": now,
                    "leaderboard_visibility": p["visibility"], "display_name": p["display_name"],
                }, conn=conn)
            else:
                p["fan_id"] = fan["id"]
    return profiles


def is_held(p: dict) -> bool:
    return p["age_group"] == "under16" and not p["parent_consent"]


def artist_usable(p: dict) -> bool:
    """The fan's clips may go into artist edits (Clip Passport)."""
    return not is_held(p) and p["consent_level"] in ("artist_use", "artist_license")


def fans_in_zone(profiles: list[dict], zone: str, *, artist_use: bool = False) -> list[dict]:
    """Fans of a zone whose clips count (not held); with artist_use, preferably those the artist may use."""
    fans = [p for p in profiles if p["zone"] == zone and not is_held(p)]
    usable = [p for p in fans if artist_usable(p)]
    return usable if artist_use and usable else fans


# ---------------------------------------------------------------------------
# The simulated show
# ---------------------------------------------------------------------------
def _gauss(x: float, mu: float, sigma: float) -> float:
    return math.exp(-0.5 * ((x - mu) / sigma) ** 2)


def show_energy(t: float) -> float:
    """The simulated show's energy at t seconds (0-1): choruses, a bridge, the encore as the peak."""
    song = config.song_at(t)
    if not song:
        return 0.2
    x = (t - song["start_s"]) / (song["end_s"] - song["start_s"])
    chorus = max(_gauss(x, 0.33, 0.05), 0.9 * _gauss(x, 0.6, 0.05), 1.15 * _gauss(x, 0.86, 0.06))
    intro = min(1.0, x / 0.08)
    outro = min(1.0, (1.0 - x) / 0.04)
    e = SONG_INTENSITY[song["title"]] * (0.55 + 0.45 * chorus) * (0.7 + 0.3 * intro) * (0.75 + 0.25 * outro)
    return min(1.0, max(0.05, e))


def section_window(song: str, section: str) -> tuple[int, int]:
    sec = next(s for s in config.song_sections() if s["song"] == song and s["section"] == section)
    return sec["start_s"], sec["end_s"]


def _blind_windows() -> dict[str, list[tuple[int, int]]]:
    out: dict[str, list[tuple[int, int]]] = {z: [] for z in config.ZONES}
    for zone, song, section in BLIND_CELLS:
        out[zone].append(section_window(song, section))
    return out


def pick_fan(rng: random.Random, fans: list[dict], song: str | None) -> dict:
    """A fan of the zone, three times as likely when the song is one of their favorites."""
    return rng.choices(fans, weights=[3 if song in p["favorites"] else 1 for p in fans])[0]


def virtual_plan() -> list[dict]:
    """Where and when each virtual clip is filmed, and by whom (deterministic)."""
    rng = random.Random(SEED + 1)
    profiles = fan_profiles()
    blind = _blind_windows()
    durations = [6, 7, 8, 9, 10, 11, 12, 14, 16, 18]
    duration = config.SHOW["duration_s"]
    plan = []
    for sec in config.song_sections():                         # 1. one clip in every cell that is not a gap,
        a, b = sec["start_s"], sec["end_s"]                    #    fully inside the section
        for zone in config.ZONES:
            if (zone, sec["song"], sec["section"]) in BLIND_CELLS:
                continue
            dur = min(rng.choice(durations) + round(rng.random(), 1), b - a - 2)
            plan.append({"zone": zone, "start_s": round(rng.uniform(a + 0.5, b - dur - 0.5), 1), "duration_s": dur})
    extras = 0                                                 # 2. more clips where the energy is high
    while extras < EXTRA_VIRTUAL_CLIPS:
        zone = rng.choices(list(ZONE_WEIGHTS), weights=list(ZONE_WEIGHTS.values()))[0]
        t = rng.uniform(0, duration)
        if rng.random() > show_energy(t) ** 3:
            continue
        dur = rng.choice(durations) + round(rng.random(), 1)
        start = round(min(max(0.0, t - dur / 2), duration - dur - 1), 1)
        if any(start < wb + 1 and start + dur > wa - 1 for wa, wb in blind[zone]):
            continue
        plan.append({"zone": zone, "start_s": start, "duration_s": dur})
        extras += 1
    for i, item in enumerate(plan):                            # 3. a fan of the zone, favorite songs first
        song = config.song_at(item["start_s"] + item["duration_s"] / 2)
        item["ticket_code"] = pick_fan(rng, fans_in_zone(profiles, item["zone"]), song and song["title"])["ticket_code"]
        item["index"] = i
        item["id"] = uuid.uuid5(_NAMESPACE, f"virtual/{i}").hex
    held = next(p for p in profiles if is_held(p))             # 4. the held fan films too, but never counts
    for j, t in enumerate((925.0, 1080.0)):
        plan.append({"zone": held["zone"], "start_s": t, "duration_s": 9.0, "ticket_code": held["ticket_code"],
                     "index": len(plan), "id": uuid.uuid5(_NAMESPACE, f"virtual/held/{j}").hex})
    return plan


def _sightings(rng: random.Random, zone: str, dur: float, peak_energy: float) -> list[SponsorSighting]:
    out = []
    for sponsor in config.SPONSORS:
        name = sponsor["name"]
        chance, (lo, hi), positions = VIEW[zone][name]
        led = name == LED_SPONSOR and peak_energy >= LED_ENERGY and rng.random() < 0.6
        if not led and rng.random() > chance:
            continue
        area = rng.uniform(6.0, 12.0) if led else rng.uniform(lo, hi)
        position = "center" if led else rng.choice(positions)
        if rng.random() < 0.6 or dur < 4:
            ranges = [TimeRange(start_s=0.0, end_s=dur)]
        else:
            start = rng.uniform(0, dur - 2.0)
            ranges = [TimeRange(start_s=round(start, 1), end_s=round(rng.uniform(start + 2.0, dur), 1))]
        out.append(SponsorSighting(sponsor=name, area_pct=round(area, 1), position=position, time_ranges=ranges))
    return out


def virtual_record(item: dict, profile: dict) -> tuple[MomentScanRecord, str | None]:
    """A Moment Scan record for a virtual clip: simulated signals through the real mock analysis."""
    start, dur, zone = item["start_s"], item["duration_s"], item["zone"]
    rng = random.Random(SEED * 1000 + item["index"])
    noise = np.random.default_rng(SEED * 1000 + item["index"])
    n = max(1, math.ceil(dur))
    target = np.array([show_energy(start + k + 0.5) for k in range(n)]) + ZONE_ENERGY[zone]
    target = np.clip(target + noise.normal(0, 0.04, n), 0, 1)
    loudness = np.clip(target + noise.normal(0, 0.03, n), 0, 1)
    motion_norm = np.clip(target * 0.95 + noise.normal(0, 0.08, n), 0, 1)
    m = media.MediaSignals(
        duration_s=dur, width=720, height=1280, has_audio=True, frames=[],
        loudness_db=loudness * 54.0 - 60.0, clipping=np.clip((loudness - 0.93) * 0.3, 0, 1),
        motion=motion_norm * media.MOTION_REF,
        shake=np.clip(profile["shake"] + noise.normal(0, 0.02, n), 0, None),
        sharpness=np.clip(profile["sharpness"] * (1 + noise.normal(0, 0.08, n)), 1, None),
        thumbs=np.zeros((0, 2, 2, 3), dtype=np.uint8), thumb_times=np.zeros(0),
    )
    song_entry = config.song_at(start + dur / 2)
    song = song_entry["title"] if song_entry else None
    ctx = moment_scan.context_for_clip({"duration_s": dur, "show_offset_s": start, "song": song,
                                        "filmed_at_source": "simulated"})
    sightings = _sightings(rng, zone, dur, float(target.max()))
    analysis = moment_scan.analyze_mock(m, ctx, sponsors=sightings).fit_to_clip(dur)
    meta = ScanMeta(mode="mock", model=None, simulated=True, label="Simulated analysis", analysis_ms=0,
                    frames_analyzed=0, cached=False, attempts=0, virtual=True, scanned_at=db.now_iso())
    record = MomentScanRecord(**analysis.model_dump(), likely_song=moment_scan.likely_song(ctx), frames=[],
                              signals=moment_scan.signals_from(m), duration_s=dur, meta=meta)
    return record, song


def insert_virtual_clip(item: dict, profile: dict) -> bool:
    """Store one virtual clip (no video): its record, Clip Passport and points. False if it exists.

    item: id, index (seeds its randomness), zone, start_s, duration_s. profile: a fan_profiles()
    entry with its fan_id. Also used by the live demo (demo.py).
    """
    if db.get("clips", "id", item["id"]):
        rewards.award_for_clip(item["id"])      # no-op if it has its points (fills them in after a crash)
        return False
    record, song = virtual_record(item, profile)
    filmed_at = config.show_start() + timedelta(seconds=item["start_s"])
    decision = passport.evaluate(consent_level=profile["consent_level"], age_group=profile["age_group"],
                                 parent_consent=profile["parent_consent"], song=song)
    decision.checked_after_scan = True
    now = db.now_iso()
    with db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO clips (id, fan_id, upload_id, source, status, zone, filmed_at, "
                     "filmed_at_source, show_offset_s, duration_s, width, height, file_path, sha256, song, "
                     "scan_json, scan_mode, scanned_at, quality_score, available_at, created_at, updated_at) "
                     "VALUES (?, ?, NULL, 'simulated', 'available', ?, ?, 'simulated', ?, ?, 720, 1280, '', "
                     "NULL, ?, ?, 'mock', ?, ?, ?, ?, ?)",
                     (item["id"], profile["fan_id"], item["zone"], filmed_at.isoformat(), item["start_s"],
                      item["duration_s"], song, record.to_json(), record.meta.scanned_at,
                      record.quality.overall, now, now, now))
        passport.save_for_clip(conn, clip_id=item["id"], fan_id=profile["fan_id"], decision=decision)
    rewards.award_for_clip(item["id"])
    return True


def ensure_virtual_clips(profiles: list[dict], log: Log = print) -> int:
    """Insert the virtual clips that are missing (with passport and points). Returns how many were added."""
    by_ticket = {p["ticket_code"]: p for p in profiles}
    plan = virtual_plan()
    added = sum(insert_virtual_clip(item, by_ticket[item["ticket_code"]]) for item in plan)
    log(f"Virtual clips: {added} added, {len(plan) - added} already there.")
    return added


# ---------------------------------------------------------------------------
# Uploading through the API, like a fan (also used by scripts/ingest_assets.py)
# ---------------------------------------------------------------------------
@contextmanager
def api_client() -> Iterator:
    """The real API in-process (same routes, auth and validation as over HTTP), with its
    Moment Scan workers running. FastAPI's TestClient is an httpx client."""
    from fastapi.testclient import TestClient

    from .main import app
    with TestClient(app) as client:
        yield client


def api_login(client, ticket_code: str) -> dict:
    res = client.post("/api/fanlink/login", json={"ticket_code": ticket_code,
                                                  "password": simulated_fan_password(ticket_code)})
    if res.status_code != 200:
        raise RuntimeError(f"login as {ticket_code} failed: {res.status_code} {res.text[:200]}")
    return {"Authorization": f"Bearer {res.json()['token']}"}


def api_upload(client, headers: dict, path: Path, *, filename: str, filmed_at: str, zone: str | None,
               source: str, chunk: int = config.UPLOAD_CHUNK_BYTES) -> dict:
    """Create an upload, send it in 2 MB chunks, complete it. Returns the clip (status "uploaded")."""
    data = Path(path).read_bytes()
    res = client.post("/api/uploads", headers=headers, json={
        "filename": filename, "total_bytes": len(data), "mime_type": "video/mp4", "filmed_at": filmed_at,
        "filmed_at_source": "simulated", "zone": zone, "source": source})
    if res.status_code != 201:
        raise RuntimeError(f"creating the upload failed: {res.status_code} {res.text[:200]}")
    upload_id = res.json()["id"]
    pos = 0
    while pos < len(data):
        res = client.put(f"/api/uploads/{upload_id}", params={"offset": pos}, content=data[pos:pos + chunk],
                         headers={**headers, "Content-Type": "application/octet-stream"})
        if res.status_code != 200:
            raise RuntimeError(f"chunk at byte {pos} failed: {res.status_code} {res.text[:200]}")
        pos = res.json()["received_bytes"]
    res = client.post(f"/api/uploads/{upload_id}/complete", headers=headers)
    if res.status_code != 200:
        raise RuntimeError(f"completing the upload failed: {res.status_code} {res.text[:200]}")
    return res.json()


def api_wait(client, waits: list[tuple[dict, str]], timeout_s: float = 300.0) -> dict[str, dict]:
    """Poll GET /api/clips/{id} until every clip is available or failed. waits: (headers, clip id)."""
    deadline = time.monotonic() + timeout_s
    done: dict[str, dict] = {}
    while len(done) < len(waits) and time.monotonic() < deadline:
        for headers, clip_id in waits:
            if clip_id in done:
                continue
            clip = client.get(f"/api/clips/{clip_id}", headers=headers).json()
            if clip.get("status") in ("available", "failed", "rejected"):
                done[clip_id] = clip
        if len(done) < len(waits):
            time.sleep(0.3)
    return done


def uploaded_clip(filename: str, source: str) -> dict | None:
    """A clip a simulated fan already uploaded from this file name (for idempotency)."""
    return db.query_one("SELECT c.id, c.status, c.fan_id FROM clips c JOIN uploads u ON u.id = c.upload_id "
                        "WHERE u.filename = ? AND c.source = ? ORDER BY c.created_at LIMIT 1", (filename, source))


def _load_synth_script():
    path = config.SCRIPTS_DIR / "make_synthetic_clip.py"
    spec = importlib.util.spec_from_file_location("afterglow_make_synthetic_clip", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def synthetic_plan(count: int = len(SYNTHETIC_PLAN)) -> list[dict]:
    profiles = fan_profiles()
    turn = {z: 0 for z in config.ZONES}
    plan = []
    for i, (zone, song, section, sponsor, dur) in enumerate(SYNTHETIC_PLAN[:count]):
        a, b = section_window(song, section)
        start = max(range(a, b - dur - 1), key=show_energy)          # the most intense moment of that part
        fans = fans_in_zone(profiles, zone, artist_use=True)
        fan = fans[turn[zone] % len(fans)]
        turn[zone] += 1
        plan.append({"index": i, "zone": zone, "song": song, "sponsor": sponsor, "duration_s": dur,
                     "start_s": start, "ticket_code": fan["ticket_code"],
                     "filename": f"seed-synthetic-{i + 1:02d}.mp4",
                     "filmed_at": (config.show_start() + timedelta(seconds=start)).isoformat()})
    return plan


def ensure_synthetic_clips(count: int = len(SYNTHETIC_PLAN), log: Log = print, client=None) -> dict:
    """Render the missing synthetic clips and upload them through the API as simulated fans."""
    plan = synthetic_plan(count)
    todo = [item for item in plan if uploaded_clip(item["filename"], db.TEST_SOURCE) is None]
    log(f"Synthetic clips: {len(plan) - len(todo)} already there, {len(todo)} to render and upload.")
    if not todo:
        return {"added": 0, "available": 0, "failed": 0}
    if not media.ffmpeg_available():
        log("Synthetic clips skipped: ffmpeg/ffprobe not found.")
        return {"added": 0, "available": 0, "failed": 0, "skipped": len(todo)}
    synth = _load_synth_script()
    out_dir = config.settings.data_dir / "synthetic"
    out_dir.mkdir(parents=True, exist_ok=True)
    with (api_client() if client is None else _same(client)) as api:
        waits = []
        for item in todo:
            path = out_dir / item["filename"]
            synth.make_clip(path, duration=item["duration_s"], width=SYNTHETIC_SIZE[0], height=SYNTHETIC_SIZE[1], fps=30,
                            sponsor=item["sponsor"], seed=100 + item["index"], filmed_at=item["filmed_at"])
            headers = api_login(api, item["ticket_code"])
            clip = api_upload(api, headers, path, filename=item["filename"], filmed_at=item["filmed_at"],
                              zone=item["zone"], source="synthetic")
            waits.append((headers, clip["id"]))
            log(f"  uploaded {item['filename']} as {item['ticket_code']} ({item['zone']}, {item['song']})")
        results = api_wait(api, waits)
    available = sum(1 for c in results.values() if c["status"] == "available")
    failed = len(waits) - available
    log(f"Synthetic clips: {available} available, {failed} not available.")
    return {"added": len(waits), "available": available, "failed": failed}


@contextmanager
def _same(client) -> Iterator:
    yield client


def ensure_sponsored_challenges(log: Log = print) -> int:
    """Create the demo's sponsored challenges that are missing (by sponsor and title)."""
    added = 0
    for spec in SPONSORED_CHALLENGES:
        if db.query_one("SELECT id FROM challenges WHERE source = 'sponsor' AND sponsor = ? AND title = ?",
                        (spec["sponsor"], spec["title"])):
            continue
        challenges.add_sponsored(challenges.SponsoredIn(**spec))
        added += 1
    log(f"Sponsored challenges: {added} added, {len(SPONSORED_CHALLENGES) - added} already there.")
    return added


# ---------------------------------------------------------------------------
def run(synthetic: int = len(SYNTHETIC_PLAN), log: Log = print, client=None) -> dict:
    config.ensure_dirs()
    db.init_db()
    fanlink.seed_demo_tickets()
    profiles = ensure_simulated_fans()
    log(f"Simulated fans: {len(profiles)} ({sum(1 for p in profiles if is_held(p))} held: under 16, no parent).")
    virtual = ensure_virtual_clips(profiles, log)
    synced = challenges.sync()
    log(f"Challenges: {synced['created']} opened, {synced['closed']} closed, {synced['active']} active gaps.")
    ensure_sponsored_challenges(log)
    log(f"Venue plan: {venue_plan.layout().name}, {venue_plan.ensure()} clips placed on it.")
    synth = ensure_synthetic_clips(synthetic, log, client) if synthetic > 0 else {"added": 0}
    return {"fans": len(profiles), "virtual_added": virtual, "synthetic": synth}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the Afterglow demo (idempotent).")
    parser.add_argument("--synthetic", type=int, default=len(SYNTHETIC_PLAN),
                        help=f"synthetic clips to render and upload (0-{len(SYNTHETIC_PLAN)}, default all)")
    args = parser.parse_args(argv)
    result = run(synthetic=max(0, min(args.synthetic, len(SYNTHETIC_PLAN))))
    failed = (result["synthetic"] or {}).get("failed", 0)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
