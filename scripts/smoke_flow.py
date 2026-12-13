#!/usr/bin/env python3
"""End-to-end smoke test of the Afterglow loop, through the API like a fan's phone.

    python scripts/smoke_flow.py                        against a running server (scripts/run.sh)
    python scripts/smoke_flow.py --base-url http://127.0.0.1:8000
    python scripts/smoke_flow.py --in-process           no server: the app runs inside this script,
                                                        on the configured data folder
    python scripts/smoke_flow.py --no-render            skip rendering a Studio edit

Steps (each prints OK, FAIL or SKIP; after a FAIL the rest are skipped):
  health     the API answers
  ticket     a fresh demo ticket (POST /api/fanlink/demo-ticket)
  gap        Show Pulse's most important coverage gap (or, if none is left, the show's peak)
  signup     sign up in that zone and accept the Clip Passport (artist license)
  challenge  find the gap's challenge and accept it
  clip       render a synthetic clip (scripts/make_synthetic_clip.py) filmed inside the gap
  upload     upload in chunks; the connection drops in the middle of a chunk; resume from
             the last byte the server received
  complete   complete the upload; the server's sha256 matches the local file
  analysis   wait until Moment Scan, the Clip Passport and points make the clip available
  pulse      the clip counts in Show Pulse coverage (zone x song) and the gap is gone
  brand      if Moment Scan saw a sponsor logo: Brand View counts the clip
  venue      the Venue Plan places the clip and its wall segments gain hits
  reward     the challenge is completed by the clip (points) and no longer active
  studio     the clip is usable in Artist Studio, and an edit renders from it: crowd faces blurred, AI label,
             provenance manifest valid
  board      the fan is on the leaderboard as a handle, then public with a name, then hidden: gone for everybody else
  recap      a recap renders from the fan's own clip; only a signed address plays it, and the studio does not list it

It leaves one demo fan, one clip and one edit behind: run it on a demo database
(scripts/reset_demo.sh makes a clean one). The password it uses is random and never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import importlib.util
import json
import math
import secrets
import socket
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

ROOT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT_DIR / "scripts"
CLIP_SECONDS = 10
ANALYSIS_TIMEOUT_S = 240.0
MIN_CHUNKS = 3                 # the test clip is ~1 MB, so chunks shrink to give at least 3 of them


class StepFailed(Exception):
    pass


class StepSkipped(Exception):
    pass


@dataclass
class Resp:
    status: int
    body: bytes

    def json(self):
        try:
            return json.loads(self.body or b"null")
        except ValueError:
            return None

    def detail(self) -> str:
        data = self.json()
        if isinstance(data, dict) and "detail" in data:
            return f"HTTP {self.status}: {data['detail']}"
        return f"HTTP {self.status}: {self.body[:200].decode('utf-8', 'replace')}"


# ---------------------------------------------------------------------------
# Two ways to reach the API
# ---------------------------------------------------------------------------
class LiveApi:
    """A running server, over HTTP (stdlib only)."""

    def __init__(self, base_url: str, timeout: float = 120.0):
        u = urllib.parse.urlsplit(base_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise SystemExit(f"--base-url must look like http://127.0.0.1:8000, not {base_url!r}")
        self.https = u.scheme == "https"
        self.host, self.port = u.hostname, u.port or (443 if self.https else 80)
        self.prefix = u.path.rstrip("/")
        self.timeout = timeout
        self.where = base_url

    def _conn(self):
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        return cls(self.host, self.port, timeout=self.timeout)

    def _url(self, path: str, params: dict | None) -> str:
        return self.prefix + path + ("?" + urllib.parse.urlencode(params) if params else "")

    def request(self, method: str, path: str, *, json_body=None, data: bytes | None = None,
                params: dict | None = None, headers: dict | None = None) -> Resp:
        h = dict(headers or {})
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            h["Content-Type"] = "application/json"
        elif data is not None:
            body = data
            h.setdefault("Content-Type", "application/octet-stream")
        conn = self._conn()
        try:
            conn.request(method, self._url(path, params), body=body, headers=h)
            res = conn.getresponse()
            return Resp(res.status, res.read())
        except OSError as exc:
            raise StepFailed(f"cannot reach {self.where}: {exc}") from exc
        finally:
            conn.close()

    def interrupted_put(self, path: str, params: dict, headers: dict, data: bytes, send: int) -> None:
        """Announce the whole chunk, send only `send` bytes, then drop the connection (lost signal)."""
        conn = self._conn()
        try:
            conn.putrequest("PUT", self._url(path, params))
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(len(data)))
            conn.endheaders()
            conn.send(data[:send])
            time.sleep(0.5)                        # let the server read what arrived
            conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        finally:
            conn.close()


class InProcessApi:
    """The app inside this process (FastAPI's TestClient, with the Moment Scan workers running)."""

    def __init__(self, client, app):
        self.client, self.app = client, app
        self.where = "in-process app"

    def request(self, method: str, path: str, *, json_body=None, data: bytes | None = None,
                params: dict | None = None, headers: dict | None = None) -> Resp:
        h = dict(headers or {})
        if data is not None:
            h.setdefault("Content-Type", "application/octet-stream")
        res = self.client.request(method, path, json=json_body, content=data, params=params, headers=h)
        return Resp(res.status_code, res.content)

    def interrupted_put(self, path: str, params: dict, headers: dict, data: bytes, send: int) -> None:
        """Call the ASGI app directly: the body stops after `send` bytes and the client disconnects."""
        query = urllib.parse.urlencode(params).encode()
        hdrs = [(b"host", b"testserver"), (b"content-type", b"application/octet-stream"),
                (b"content-length", str(len(data)).encode())]
        hdrs += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT",
                 "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query,
                 "headers": hdrs, "client": ("smoke", 50000), "server": ("testserver", 80)}
        pieces = [data[i:min(send, i + 65536)] for i in range(0, send, 65536)]
        state = {"i": 0}

        async def receive():
            i = state["i"]
            state["i"] += 1
            if i < len(pieces):
                return {"type": "http.request", "body": pieces[i], "more_body": True}
            return {"type": "http.disconnect"}

        async def send_(message):
            pass

        asyncio.run(self.app(scope, receive, send_))


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------
def _expect(res: Resp, *codes: int) -> dict | list:
    if res.status not in codes:
        raise StepFailed(res.detail())
    return res.json()


def _mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}:{s % 60:02d}"


def _load_synth():
    spec = importlib.util.spec_from_file_location("afterglow_make_synthetic_clip", SCRIPTS_DIR / "make_synthetic_clip.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run(api, *, render: bool = True, out: Callable[[str], None] = print, work_dir: Path | None = None) -> dict:
    """Run every step; returns {"ok": bool, "steps": [(name, status, detail)], "ctx": {...}}."""
    ctx: dict = {}
    steps: list[tuple[str, str, str]] = []
    failed = False
    tmp = None
    if work_dir is None:
        tmp = tempfile.TemporaryDirectory(prefix="afterglow-smoke-")
        work_dir = Path(tmp.name)

    def auth() -> dict:
        return {"Authorization": f"Bearer {ctx['token']}"}

    # -- the steps --------------------------------------------------------
    def health():
        body = _expect(api.request("GET", "/api/health"), 200)
        ctx["show"] = _expect(api.request("GET", "/api/show"), 200)
        if not body.get("ffmpeg") or not body.get("ffprobe"):
            raise StepFailed("the server has no ffmpeg/ffprobe, so it cannot analyze clips")
        return (f"{api.where}: status {body['status']}, Moment Scan mode {body['scan_mode']}, "
                f"schema v{(body.get('db') or {}).get('schema_version')}")

    def ticket():
        body = _expect(api.request("POST", "/api/fanlink/demo-ticket"), 201)
        ctx["ticket"] = body["ticket_code"]
        return f"{body['ticket_code']} (simulated demo ticket)"

    def gap():
        pulse = _expect(api.request("GET", "/api/pulse"), 200)
        ctx["pulse_before"] = pulse
        ctx["brand_before"] = _expect(api.request("GET", "/api/brand"), 200)
        ctx["venue_before"] = _expect(api.request("GET", "/api/venue"), 200)
        if pulse["gaps"]:
            g = pulse["gaps"][0]
            ctx["gap"] = g
            ctx["zone"], ctx["song"] = g["zone"], g["song"]
            ctx["window"] = (g["focus_start_s"], g["focus_end_s"])
            return (f"{g['label']} from {g['zone']} ({_mmss(g['focus_start_s'])}-{_mmss(g['focus_end_s'])}, "
                    f"{g['covered_s']} s filmed, importance {g['score']:.2f}); {len(pulse['gaps'])} gaps open")
        peaks = [p for p in pulse["peaks"] if p["energy"] is not None]
        peak = max(peaks, key=lambda p: p["energy"]) if peaks else {"t_s": 960, "song": "Afterglow"}
        ctx["gap"] = None
        ctx["zone"], ctx["song"] = "Front-Left", peak["song"]
        ctx["window"] = (max(0, peak["t_s"] - 5), peak["t_s"] + 5)
        return f"no gap open: filming the peak at {_mmss(peak['t_s'])} ({peak['song']}) from Front-Left"

    def signup():
        ctx["password"] = secrets.token_urlsafe(18)
        birth_year = datetime.fromisoformat(ctx["show"]["start"]).year - 30
        body = _expect(api.request("POST", "/api/fanlink/register", json_body={
            "ticket_code": ctx["ticket"], "password": ctx["password"], "birth_year": birth_year,
            "zone": ctx["zone"], "parent_confirmed": False}), 201)
        ctx["token"] = body["token"]
        me = _expect(api.request("PUT", "/api/me/passport", json_body={"consent_level": "artist_license"},
                                 headers=auth()), 200)
        return f"adult fan in {ctx['zone']}, Clip Passport: {me['passport'].get('consent_level')}"

    def challenge():
        g = ctx["gap"]
        if g is None:
            raise StepSkipped("no coverage gap, so no gap challenge to accept")
        offers = _expect(api.request("GET", "/api/challenges", headers=auth()), 200)     # the matcher's picks
        items = _expect(api.request("GET", "/api/challenges", params={"status": "active"}), 200)   # every open one
        c = next((c for c in items if (c["zone"], c["song"], c["section"]) == (g["zone"], g["song"], g["section"])),
                 None)
        if c is None:
            raise StepFailed(f"no active challenge for the gap {g['key']}")
        _expect(api.request("POST", f"/api/challenges/{c['id']}/accept", headers=auth()), 200)
        ctx["challenge"] = c
        how = "one of the fan's matched offers" if any(o["id"] == c["id"] for o in offers) else \
            f"taken from the open list (the matcher offered {len(offers)} others)"
        return (f"#{c['id']} \"{c['title']}\" accepted, {how} ({c['reward_points']} points, "
                f"window {c['window_label']})")

    def clip():
        start = datetime.fromisoformat(ctx["show"]["start"])
        if ctx.get("challenge"):
            filmed_at = datetime.fromisoformat(ctx["challenge"]["suggested_filmed_at"])
        else:
            a, b = ctx["window"]
            filmed_at = start + timedelta(seconds=max(a, (a + b) / 2 - CLIP_SECONDS / 2))
        ctx["filmed_at"] = filmed_at.isoformat()
        ctx["offset_s"] = (filmed_at - start).total_seconds()
        path = work_dir / f"smoke-{ctx['ticket']}.mp4"
        sponsor = "Lunora Mobile"
        _load_synth().make_clip(path, duration=CLIP_SECONDS, width=720, height=1280, fps=30, sponsor=sponsor,
                                seed=secrets.randbelow(10_000), filmed_at=ctx["filmed_at"])
        ctx["path"] = path
        ctx["bytes"] = path.read_bytes()
        ctx["sha256"] = hashlib.sha256(ctx["bytes"]).hexdigest()
        return (f"{CLIP_SECONDS} s, 720x1280, {len(ctx['bytes']) / 1e6:.2f} MB, '{sponsor}' banner, "
                f"filmed at show time {_mmss(ctx['offset_s'])} (simulated time)")

    def upload():
        data = ctx["bytes"]
        body = _expect(api.request("POST", "/api/uploads", headers=auth(), json_body={
            "filename": ctx["path"].name, "total_bytes": len(data), "mime_type": "video/mp4",
            "filmed_at": ctx["filmed_at"], "filmed_at_source": "simulated", "zone": ctx["zone"]}), 201)
        uid = body["id"]
        ctx["upload_id"] = uid
        chunk = min(body["chunk_size"], max(64 * 1024, math.ceil(len(data) / MIN_CHUNKS)))
        path = f"/api/uploads/{uid}"
        res = _expect(api.request("PUT", path, params={"offset": 0}, data=data[:chunk], headers=auth()), 200)
        first_end = res["received_bytes"]
        second = data[first_end:first_end + chunk]
        sent = len(second) // 2
        api.interrupted_put(path, {"offset": first_end}, auth(), second, sent)   # the signal drops
        received, deadline = -1, time.monotonic() + 10
        while time.monotonic() < deadline:                                    # the server notices the drop
            now = _expect(api.request("GET", path, headers=auth()), 200)["received_bytes"]
            if now == received and now > first_end:
                break
            received = now
            time.sleep(0.4)
        kept = received - first_end
        pos, puts = received, 0
        while pos < len(data):
            res = api.request("PUT", path, params={"offset": pos}, data=data[pos:pos + chunk], headers=auth())
            if res.status == 409:                                             # resync: the server says where
                pos = res.json()["received_bytes"]
                continue
            pos = _expect(res, 200)["received_bytes"]
            puts += 1
            if puts > 100:
                raise StepFailed("the upload does not advance")
        ctx["resumed_from"] = received
        return (f"{math.ceil(len(data) / chunk)} chunks of {chunk // 1024} KB; the connection dropped after "
                f"{sent:,} of {len(second):,} bytes of chunk 2; the server kept {kept:,} of them; "
                f"resumed from byte {received:,}")

    def complete():
        clip = _expect(api.request("POST", f"/api/uploads/{ctx['upload_id']}/complete", headers=auth()), 200)
        ctx["clip_id"] = clip["id"]
        if clip["sha256"] != ctx["sha256"]:
            raise StepFailed(f"sha256 differs: server {clip['sha256'][:12]}..., local {ctx['sha256'][:12]}...")
        return f"clip {clip['id'][:8]}, sha256 matches ({ctx['sha256'][:12]}...), status {clip['status']}"

    def analysis():
        started = time.monotonic()
        clip = {}
        while time.monotonic() - started < ANALYSIS_TIMEOUT_S:
            clip = _expect(api.request("GET", f"/api/clips/{ctx['clip_id']}", headers=auth()), 200)
            if clip["status"] in ("available", "failed", "rejected"):
                break
            time.sleep(0.5)
        if clip.get("status") != "available":
            raise StepFailed(f"status {clip.get('status')} after {time.monotonic() - started:.0f} s: "
                             f"{clip.get('scan_error') or clip.get('status_label')}")
        ctx["clip"] = clip
        sponsors = [s["sponsor"] for s in (clip.get("scan") or {}).get("sponsors") or []]
        ctx["sponsors"] = sponsors
        points = (clip.get("points") or {}).get("amount")
        return (f"available after {time.monotonic() - started:.1f} s ({clip['scan_label']}); song {clip['song']}, "
                f"zone {clip['zone']}, quality {clip['quality_score']:.2f}, sponsors seen: "
                f"{', '.join(sponsors) or 'none'}, {points} points")

    def pulse():
        after = _expect(api.request("GET", "/api/pulse"), 200)
        ctx["pulse_after"] = after
        zone, song = ctx["clip"]["zone"], ctx["clip"]["song"]

        def cell(p):            # zones under k=5 fans share a merged row
            return next((c for c in p["coverage"] if zone in c.get("zones", [c["zone"]]) and c["song"] == song),
                        {"zone": zone, "clips": 0, "covered_s": 0})
        before_cell, after_cell = cell(ctx["pulse_before"]), cell(after)
        row = after_cell["zone"]
        if after_cell["clips"] < before_cell["clips"] + 1 and before_cell["zone"] == row:
            raise StepFailed(f"{row} x {song}: {before_cell['clips']} -> {after_cell['clips']} clips (expected +1)")
        text = (f"{row} x {song}: {before_cell['clips']} -> {after_cell['clips']} clips, "
                f"{before_cell['covered_s']} -> {after_cell['covered_s']} s filmed")
        if before_cell["zone"] != row:
            text += f" (the zone's row changed from {before_cell['zone']}: k-anonymity merging)"
        if ctx["gap"] is not None:
            if ctx["gap"]["key"] in {g["key"] for g in after["gaps"]}:
                raise StepFailed(text + f"; the gap {ctx['gap']['key']} is still open")
            text += f"; gap closed ({len(ctx['pulse_before']['gaps'])} -> {len(after['gaps'])} open)"
        return text

    def brand():
        if not ctx["sponsors"]:
            raise StepSkipped("Moment Scan saw no sponsor logo in this clip, so there is nothing for Brand View")
        after = _expect(api.request("GET", "/api/brand"), 200)
        before = {s["sponsor"]: s for s in ctx["brand_before"]["sponsors"]}
        parts = []
        for name in ctx["sponsors"]:
            a = next((s for s in after["sponsors"] if s["sponsor"] == name), None)
            b = before.get(name, {"clips": 0, "exposure": 0.0})
            if a is None or a["clips"] < b["clips"] + 1:
                raise StepFailed(f"{name}: {b['clips']} -> {a['clips'] if a else 0} clips (expected +1)")
            parts.append(f"{name}: {b['clips']} -> {a['clips']} clips, raw exposure {b['exposure']:.1f} -> "
                         f"{a['exposure']:.1f}")
        return "; ".join(parts)

    def venue():
        before = {w["id"]: w for w in ctx["venue_before"]["walls"]}
        deadline = time.monotonic() + 10                  # the plan follows right after "available"
        while True:
            after = _expect(api.request("GET", "/api/venue"), 200)
            if after["clips"] > ctx["venue_before"]["clips"] or time.monotonic() > deadline:
                break
            time.sleep(0.3)
        if after["clips"] != ctx["venue_before"]["clips"] + 1:
            raise StepFailed(f"{ctx['venue_before']['clips']} -> {after['clips']} clips on the plan (expected +1)")
        hit = [w for w in after["walls"] if w["clips"] > before[w["id"]]["clips"]]
        if not hit:
            raise StepFailed("the new clip points at no wall segment")
        top = max(hit, key=lambda w: w["weighted_hits"] - before[w["id"]]["weighted_hits"])
        shown = _expect(api.request("GET", "/api/venue/viewpoints"), 200)
        if "ticket" in json.dumps(shown) or "fan_id" in json.dumps(shown):
            raise StepFailed("the viewpoints carry a fan or ticket field")
        return (f"{ctx['venue_before']['clips']} -> {after['clips']} clips on the plan; {len(hit)} wall segments gained hits, "
                f"most on {top['label']} ({before[top['id']]['weighted_hits']:.1f} -> {top['weighted_hits']:.1f})")

    def reward():
        c = ctx.get("challenge")
        if c is None:
            raise StepSkipped("no challenge was accepted")
        items = _expect(api.request("GET", "/api/challenges", params={"status": "all"}, headers=auth()), 200)
        mine = next((x for x in items if x["id"] == c["id"]), None)
        how = "automatically when the clip became available"
        if mine and mine["my_status"] == "accepted":                 # not auto-completed: complete it by hand
            _expect(api.request("POST", f"/api/challenges/{c['id']}/complete", json_body={"clip_id": ctx["clip_id"]},
                                headers=auth()), 200)
            items = _expect(api.request("GET", "/api/challenges", params={"status": "all"}, headers=auth()), 200)
            mine = next((x for x in items if x["id"] == c["id"]), None)
            how = "with POST /api/challenges/{id}/complete"
        if not mine or mine["my_status"] != "completed" or mine["completed_clip_id"] != ctx["clip_id"]:
            raise StepFailed(f"challenge #{c['id']} is {mine and mine['my_status']}, not completed by this clip")
        active = _expect(api.request("GET", "/api/challenges", params={"status": "active"}), 200)   # what others see
        if mine["status"] != "closed" or any(x["id"] == c["id"] for x in active):
            raise StepFailed(f"challenge #{c['id']} is still open for other fans")
        points = (mine.get("points") or {}).get("amount")
        total = _expect(api.request("GET", "/api/me/points", headers=auth()), 200)
        return (f"#{c['id']} completed {how}: +{points} points (fan balance {total['balance']} of {total['cap']}); "
                f"the challenge is closed for everyone")

    def studio():
        # The smoke clip is a synthetic test clip: the artist never sees it, so the flow asks for it explicitly.
        song = ctx["clip"]["song"]
        test_clip = ctx["clip"].get("source") == "synthetic_test"
        shown = _expect(api.request("GET", "/api/studio/clips", params={"song": song}), 200)
        if test_clip and any(c["id"] == ctx["clip_id"] for c in shown["clips"]):
            raise StepFailed("a synthetic test clip is listed for the artist")
        listed = _expect(api.request("GET", "/api/studio/clips", params={"song": song, "include_test": "true"}), 200)
        entry = next((c for c in listed["clips"] if c["id"] == ctx["clip_id"]), None)
        if entry is None:
            reason = next((s["reason"] for s in listed["skipped"] if s["clip_id"] == ctx["clip_id"]), "not listed")
            raise StepFailed(f"not usable for {song}: {reason}")
        text = (f"usable for {song} (moment {entry['moment']} of {listed['moments']}, "
                f"{len(listed['clips'])} usable clips{'; hidden from the artist as a test clip' if test_clip else ''})")
        if not render:
            return text
        edit = _expect(api.request("POST", "/api/studio/edits",
                                   json_body={"song": song, "clip_ids": [ctx["clip_id"]], "max_seconds": 10,
                                              "include_test": True}), 201)
        video = api.request("GET", edit["video_url"])
        if video.status != 200 or len(video.body) < 1000:
            raise StepFailed(f"edit {edit['id'][:8]}: the video does not download ({video.status})")
        safety = edit["safety"]
        if not (safety["faces_blurred"] and safety["ai_label"] and safety["provenance"]):
            raise StepFailed(f"edit {edit['id'][:8]} is not safe to publish: {safety}")
        manifest = _expect(api.request("GET", f"/api/studio/edits/{edit['id']}/provenance"), 200)
        if manifest["state"] != "Valid":
            raise StepFailed(f"edit {edit['id'][:8]}: the provenance manifest is {manifest['state']}")
        ctx["edit_id"] = edit["id"]
        return text + (f"; edit {edit['id'][:8]} rendered: {edit['duration_s']:.1f} s, "
                       f"{len(video.body) / 1e6:.2f} MB, labeled '{edit['ai_label']}', faces checked, {manifest['kind']} manifest valid")

    def board():
        def seen(headers=None):
            return _expect(api.request("GET", "/api/leaderboard", headers=headers), 200)
        own = seen(auth())["me"]
        if not own["name"].startswith("Fan ") or own["rank"] is None:
            raise StepFailed(f"a new fan should be ranked as a handle, not {own}")
        name = "Smoke " + secrets.token_hex(3)
        _expect(api.request("PATCH", "/api/me/leaderboard", json_body={"visibility": "public", "display_name": name},
                            headers=auth()), 200)
        if seen(auth())["me"]["name"] != name:
            raise StepFailed("the display name does not show")
        before = seen()["total"]
        _expect(api.request("PATCH", "/api/me/leaderboard", json_body={"visibility": "hidden"}, headers=auth()), 200)
        after, hidden = seen(), seen(auth())["me"]
        if after["total"] != before - 1 or name in json.dumps(after) or not hidden["only_you_see_this"]:
            raise StepFailed("a hidden fan is still on the list")
        return f"number {own['rank']} of {before} as {own['name']}; public with a name; hidden: {after['total']} on the list, own rank kept"

    def recap():
        started = time.monotonic()
        test = {"include_test": "true"}            # the fan's only clip is the synthetic test clip
        made = _expect(api.request("POST", "/api/me/highlight", headers=auth(), params=test), 202)["recap"]
        while made["status"] == "rendering" and time.monotonic() - started < 120:
            time.sleep(0.5)
            made = _expect(api.request("GET", "/api/me/highlight", headers=auth(), params=test), 200)["recap"]
        if made["status"] != "ready":
            raise StepFailed(f"the recap is {made['status']}: {made['error']}")
        video = api.request("GET", made["video_url"])
        if video.status != 200 or len(video.body) < 1000:
            raise StepFailed(f"the recap does not download ({video.status})")
        if api.request("GET", made["video_url"].split("sig=")[0] + "sig=wrong").status != 404:
            raise StepFailed("the recap plays without a valid signature")
        if made["id"] in json.dumps(_expect(api.request("GET", "/api/studio/edits"), 200)):
            raise StepFailed("the Artist Studio lists the recap")
        if not (made["safety"]["faces_blurred"] and made["safety"]["ai_label"] and made["safety"]["provenance"]):
            raise StepFailed(f"the recap is not safe: {made['safety']}")
        return (f"{made['duration_s']:.1f} s from {made['clips']} clip in {time.monotonic() - started:.0f} s, "
                f"labeled '{made['ai_label']}', only for the fan")

    plan = [("health", health), ("ticket", ticket), ("gap", gap), ("signup", signup), ("challenge", challenge),
            ("clip", clip), ("upload", upload), ("complete", complete), ("analysis", analysis), ("pulse", pulse),
            ("brand", brand), ("venue", venue), ("reward", reward), ("studio", studio), ("board", board)]
    if render:
        plan.append(("recap", recap))
    try:
        for name, fn in plan:
            if failed:
                status, detail = "SKIP", "an earlier step failed"
            else:
                try:
                    status, detail = "OK", fn()
                except StepSkipped as exc:
                    status, detail = "SKIP", str(exc)
                except StepFailed as exc:
                    status, detail, failed = "FAIL", str(exc), True
                except Exception as exc:                     # a bug or an unexpected answer: report it
                    status, detail, failed = "FAIL", f"{type(exc).__name__}: {exc}", True
            steps.append((name, status, detail))
            out(f"{status:<4}  {name:<9}  {detail}")
    finally:
        if tmp is not None:
            tmp.cleanup()
    counts = {s: sum(1 for _, st, _ in steps if st == s) for s in ("OK", "FAIL", "SKIP")}
    out(f"Smoke flow: {counts['OK']} OK, {counts['FAIL']} FAIL, {counts['SKIP']} SKIP.")
    ctx.pop("password", None)
    ctx.pop("bytes", None)
    return {"ok": not failed, "steps": steps, "ctx": ctx}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="End-to-end smoke test of the Afterglow loop through the API.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="a running server (default %(default)s)")
    parser.add_argument("--in-process", action="store_true", help="run the app inside this script instead")
    parser.add_argument("--no-render", action="store_true", help="only check the clip is usable in Studio")
    args = parser.parse_args(argv)
    if args.in_process:
        sys.path.insert(0, str(ROOT_DIR / "backend"))
        from fastapi.testclient import TestClient

        from app.main import app
        with TestClient(app) as client:
            result = run(InProcessApi(client, app), render=not args.no_render)
    else:
        result = run(LiveApi(args.base_url), render=not args.no_render)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
