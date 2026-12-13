"""Style DNA (stage 5c): the planner, the Bradley-Terry model, variants, pairs, the API, the written plan."""

import json
import sqlite3
import subprocess
from datetime import timedelta

import anthropic
import httpx2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import clip_review, config, db, edit_planner as ep, media, moment_scan, seed, studio, style_dna as sd
from conftest import isolated_data

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
MIDDLE = {k: 0.5 for k in sd.KEYS}


# ------------------------------------------------------------------- the model
def taste_after(n: int, rng_seed: int, w: np.ndarray) -> sd.Taste:
    """A simulated artist (weights w) answers n A/B questions about the variants the model proposes."""
    rng = np.random.default_rng(rng_seed)
    diffs, wins, taste = [], [], sd.Taste(np.zeros((0, sd.D)), np.zeros(0))

    def ask(a, b):
        wins.append(float((a - b) @ w > 0))
        diffs.append(a - b)
        return a if wins[-1] else b

    while len(wins) < n:
        x = sd.propose(taste, rng, 0.5)
        best = ask(x[0], x[1])
        if len(wins) < n:
            ask(best, x[2])
        taste = sd.Taste(np.array(diffs), np.array(wins))
    return taste


def test_the_model_converges_to_a_simulated_artists_taste_after_ten_choices():
    cosines, strongest, agree = {0: [], 10: []}, [], []
    for s in range(20):
        rng = np.random.default_rng(1000 + s)
        w = np.zeros(sd.D)
        dims = rng.permutation(sd.D)[:3]                       # three clear preferences
        w[dims] = rng.choice([-1, 1], 3) * np.array([1.0, 0.8, 0.6])
        taste = taste_after(10, s, w)
        cosines[10].append(taste.w @ w / np.linalg.norm(taste.w) / np.linalg.norm(w))
        strongest.append(np.sign(taste.w[dims[0]]) == np.sign(w[dims[0]]))
        pairs = rng.random((500, 2, sd.D))
        d = pairs[:, 0] - pairs[:, 1]
        agree.append(np.mean((d @ taste.w > 0) == (d @ w > 0)))
    assert np.mean(cosines[10]) > 0.7
    assert np.mean(strongest) >= 0.95
    assert np.mean(agree) > 0.75                               # on pairs it never saw; 0.5 is a coin flip


def test_a_tie_counts_as_half_a_win_and_the_sentence_waits_for_evidence():
    diff = np.zeros((4, sd.D))
    diff[:, sd.KEYS.index("cut_rate")] = 0.8
    assert np.allclose(sd.Taste(diff, np.full(4, 0.5)).w, 0)    # "Can't decide" moves nothing on its own
    sure = sd.Taste(diff, np.ones(4))
    assert sure.values()[sd.KEYS.index("cut_rate")] > 0.65
    assert sd.sentence(sure) == "Mira prefers fast cuts in the loud parts."
    assert "Pick between two edits" in sd.sentence(sd.Taste(np.zeros((0, sd.D)), np.zeros(0)))
    assert sd.sentence(sd.Taste(diff[:2], np.ones(2))).startswith("2 choices so far.")


def test_variants_are_different_points_and_explore_spreads_them():
    diff = np.random.default_rng(3).uniform(-1, 1, (12, sd.D))
    taste = sd.Taste(diff, (diff[:, 0] > 0).astype(float))

    def spread(explore):
        out = []
        for s in range(30):
            v = sd.propose(taste, np.random.default_rng(s), explore)
            assert len(v) == 3 and all(np.all((x >= 0) & (x <= 1)) for x in v)
            gaps = [np.linalg.norm(v[i] - v[j]) for i, j in ((0, 1), (0, 2), (1, 2))]
            assert min(gaps) > 0.2
            out.append(np.mean(gaps))
        return np.mean(out)
    assert spread(1.0) > spread(0.0)


# ----------------------------------------------------------------- the planner
def footage(cid, *, rank=0.5, crowd=0.4, dur=6.0, energy=None, start=0.0):
    clip = studio.StudioClip(id=cid, path=f"{cid}.mp4", start_s=start, duration_s=dur, zone="Front-Left", source="upload",
                             quality=0.8, energy=energy or [0.5] * int(dur), cut=(0.0, dur), has_audio=False)
    return ep.Footage(clip=clip, crowd=crowd, rank=rank)


@pytest.fixture()
def no_track(monkeypatch):
    monkeypatch.setattr(ep, "track_for", lambda song: None)


def seconds_by_clip(plan):
    out = {}
    for s in plan.shots:
        out[s.clip.id] = out.get(s.clip.id, 0) + s.dur
    return out


def test_the_planner_prefers_clips_with_a_higher_review_score(no_track):
    clips = [footage(f"c{i:02}", rank=0.2 + 0.05 * i) for i in range(14)]          # same clip, different scores
    used = seconds_by_clip(ep.plan("Paper Comets", {**MIDDLE, "length": 0.0}, clips))
    assert set(used) <= {f"c{i:02}" for i in range(6, 14)}                          # only the best-ranked 8
    assert used.get("c13", 0) > 0 and sum(used.get(f"c{i}", 0) for i in (11, 12, 13)) >= 0.5 * sum(used.values())
    flipped = [footage(f"c{i:02}", rank=0.85 - 0.05 * i) for i in range(14)]
    assert "c00" in seconds_by_clip(ep.plan("Paper Comets", {**MIDDLE, "length": 0.0}, flipped))


def test_the_plan_follows_the_style_and_measures_what_it_made(no_track):
    clips = [footage("stage1", crowd=0.2), footage("stage2", crowd=0.25), footage("crowd1", crowd=0.6),
             footage("crowd2", crowd=0.65)]
    fast = ep.plan("Paper Comets", {**MIDDLE, "cut_rate": 1, "shot_length": 0, "crowd": 1}, clips)
    slow = ep.plan("Paper Comets", {**MIDDLE, "cut_rate": 0, "shot_length": 1, "crowd": 0}, clips)
    assert len(fast.shots) > 2 * len(slow.shots)
    assert fast.realized["cut_rate"] > slow.realized["cut_rate"] + 0.5
    assert fast.realized["crowd"] > slow.realized["crowd"] + 0.3
    assert set(fast.realized) == set(sd.KEYS) and all(0 <= v <= 1 for v in fast.realized.values())
    for p in (fast, slow):
        assert all(0 <= s.start and s.start + s.dur <= s.clip.duration_s + 0.06 for s in p.shots)
        assert p.length <= ep.LENGTH_S[1] + 0.1 and all(s.frames >= 1 for s in p.shots)
        assert all(a.clip is not b.clip for a, b in zip(p.shots, p.shots[1:]))     # never the same clip twice in a row
    long = ep.plan("Paper Comets", {**MIDDLE, "length": 1}, clips)
    short = ep.plan("Paper Comets", {**MIDDLE, "length": 0}, clips)
    assert long.length > short.length + 8
    with pytest.raises(studio.RenderError):
        ep.plan("Paper Comets", MIDDLE, [])


def test_cuts_land_on_the_beat_when_asked(no_track, monkeypatch):
    beat = np.zeros(20 * ep.ENV_HZ)
    beat[::12] = 1.0                                                                # a hit every 0.6 s
    monkeypatch.setattr(ep, "make_bed", lambda song, f, length: ([], "clips", beat[:int(length * ep.ENV_HZ)]))
    clips = [footage(f"c{i}", dur=10) for i in range(4)]
    on = ep.plan("Paper Comets", {**MIDDLE, "sync": 1.0}, clips).realized["sync"]
    off = ep.plan("Paper Comets", {**MIDDLE, "sync": 0.0}, clips).realized["sync"]
    assert on > 0.8 and on > off + 0.3


# ---------------------------------------------------------------- the database
def test_old_style_choices_allow_ties_after_the_migration(tmp_path):
    path = tmp_path / "v6.db"
    db.init_db(path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("DROP TABLE style_choices")
    conn.execute(f"CREATE TABLE style_choices ({db._STYLE_CHOICES_COLUMNS.replace(', ' + repr('tie'), '')})")
    conn.close()
    now = db.now_iso()
    for e in ("e1", "e2"):
        db.insert("edits", {"id": e, "batch_id": "b", "variant": 0, "created_at": now, "updated_at": now}, db_path=path)
    row = {"artist": "Mira Vale", "edit_a_id": "e1", "edit_b_id": "e2", "created_at": now}
    db.insert("style_choices", {**row, "winner": "a"}, db_path=path)
    with pytest.raises(sqlite3.IntegrityError):
        db.insert("style_choices", {**row, "winner": "tie"}, db_path=path)
    db.init_db(path)
    db.init_db(path)                                                                # idempotent
    assert [r["winner"] for r in db.query_all("SELECT winner FROM style_choices", db_path=path)] == ["a"]
    db.insert("style_choices", {**row, "winner": "tie"}, db_path=path)


# --------------------------------------------------------------------- the API
SONG = "Paper Comets"                                                               # no track: the clips' own sound


@pytest.fixture(scope="module")
def studio_client(tmp_path_factory, synth):
    """A show with three artist clips of one song and one private clip, uploaded through the real pipeline."""
    from app import fanlink
    from app.main import app
    mp = pytest.MonkeyPatch()
    mp.setattr(fanlink, "PBKDF2_ITERATIONS", 1_000)
    tmp = tmp_path_factory.mktemp("style-clips")
    with isolated_data(tmp_path_factory.mktemp("style-data")), TestClient(app) as client:
        waiting, private = [], None
        for i, (zone, consent) in enumerate((("Front-Left", "artist_license"), ("Stands", "artist_license"),
                                             ("Back-Right", "artist_use"), ("Front-Right", "private"))):
            code = f"AG-STYLE-{i}"
            db.insert("tickets", {"code": code, "kind": "issued", "created_at": db.now_iso()})
            res = client.post("/api/fanlink/register", json={"ticket_code": code, "password": "concert-pass-1",
                                                             "birth_year": 1990, "zone": zone})
            headers = {"Authorization": f"Bearer {res.json()['token']}"}
            client.put("/api/me/passport", json={"consent_level": consent}, headers=headers)
            filmed = (config.show_start() + timedelta(seconds=450 + 20 * i)).isoformat()
            path = tmp / f"{i}.mp4"
            synth.make_clip(path, duration=6, width=180, height=320, fps=24, sponsor="Quilla Water", seed=30 + i,
                            filmed_at=filmed)
            clip = seed.api_upload(client, headers, path, filename=path.name, filmed_at=filmed, zone=zone, source="upload")
            waiting.append((headers, clip["id"]))
            private = clip["id"] if consent == "private" else private
        done = seed.api_wait(client, waiting, timeout_s=120)
        assert all(c["status"] == "available" for c in done.values())
        client.private_clip = private
        yield client
        sd._jobs.join()
    mp.undo()


@needs_ffmpeg
def test_variants_pairs_and_choices_through_the_api(studio_client):
    client = studio_client
    assert client.get("/api/studio/pair").json()["pair"] is None
    assert client.post("/api/studio/variants", json={"song": "Glass Tide"}).status_code == 409    # no clips
    batch = client.post("/api/studio/variants", json={"song": SONG, "explore": 1.0})
    assert batch.status_code == 202 and len(batch.json()["edits"]) == 3
    sd._jobs.join()
    edits = [e for e in client.get("/api/studio/edits").json() if e["batch_id"] == batch.json()["batch_id"]]
    assert [e["status"] for e in edits] == ["ready"] * 3, [e["error"] for e in edits]
    styles = [np.array([e["style"]["realized"][k] for k in sd.KEYS]) for e in edits]
    assert min(np.linalg.norm(a - b) for i, a in enumerate(styles) for b in styles[i + 1:]) > 0.15
    for e in edits:
        prov = e["provenance"]
        assert studio_client.private_clip not in json.dumps(prov)                                # Clip Passport
        assert prov["fan_credits"].startswith("None") and "AG-STYLE" not in json.dumps(e)         # no fan details
        assert e["ai_label"] == "AI-generated - Afterglow"
    out = config.settings.data_dir / f"renders/{edits[0]['id']}.mp4"
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height,duration:format_tags=comment", "-of", "json",
         str(out)], capture_output=True, text=True, check=True).stdout)
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    audio = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert (video["width"], video["height"]) == (720, 1280)
    assert abs(float(video["duration"]) - edits[0]["duration_s"]) < 0.1
    assert abs(float(video["duration"]) - float(audio["duration"])) < 0.15                        # cuts stay on the music
    assert "AI-generated - Afterglow" in probe["format"]["tags"]["comment"]

    pair = client.get("/api/studio/pair").json()["pair"]
    assert pair["a"]["id"] != pair["b"]["id"] and pair == client.get("/api/studio/pair").json()["pair"]
    one = client.post("/api/studio/choices", json={"a": pair["a"]["id"], "b": pair["b"]["id"], "winner": "a"}).json()
    assert one["n_choices"] == 1 and all(d["previous"] == 0.5 for d in one["dims"])
    again = client.post("/api/studio/choices", json={"a": pair["b"]["id"], "b": pair["a"]["id"], "winner": "a"})
    assert again.status_code == 409
    for winner in ("tie", "b"):
        pair = client.get("/api/studio/pair").json()["pair"]
        dna = client.post("/api/studio/choices", json={"a": pair["a"]["id"], "b": pair["b"]["id"], "winner": winner}).json()
    assert dna["n_choices"] == 3 and len(dna["dims"]) == 8
    assert client.get("/api/studio/pair").json()["pair"] is None                                  # all three pairs seen
    prepared = client.post("/api/studio/prepare").json()
    assert prepared["already_ready"] == [SONG] and not prepared["queued"]
    fresh = client.post("/api/studio/style/reset").json()
    assert fresh["n_choices"] == 0 and fresh["ready"] == 3 and all(d["value"] == 0.5 for d in fresh["dims"])
    assert client.get("/api/studio/pair").json()["pair"]


@needs_ffmpeg
def test_the_written_plan_is_simulated_without_claude_and_by_claude_with_it(studio_client, monkeypatch):
    client = studio_client
    mock = client.post("/api/studio/plan", json={"song": SONG}).json()
    assert mock["simulated"] and mock["label"] == "Simulated" and SONG in mock["text"]

    seen = []

    def use(handler):
        fake = anthropic.Anthropic(api_key="test", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
        monkeypatch.setattr(moment_scan, "make_client", lambda timeout_s: fake)

    def answer(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": "The edit opens on the stage."}],
            "usage": {"input_tokens": 10, "output_tokens": 8}})

    monkeypatch.setattr(config, "settings", __import__("dataclasses").replace(config.settings, scan_mode="claude"))
    use(answer)
    real = client.post("/api/studio/plan", json={"song": SONG}).json()
    assert real["text"] == "The edit opens on the stage." and real["label"] == "Written by Claude" and not real["simulated"]
    sent = json.dumps(seen[0])
    assert "AG-STYLE" not in sent and "clip_id" not in sent and "fan_id" not in sent              # numbers about the cut only

    use(lambda request: httpx2.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "down"}}))
    fallback = client.post("/api/studio/plan", json={"song": SONG}).json()
    assert fallback["simulated"] and fallback["label"] == "Simulated" and "500" in fallback["reason"]


def test_planner_uses_only_passport_approved_clips_and_the_artists_own_calls(studio_client):
    clip_review.reset()
    clips = {f.clip.id: f.rank for f in ep.gather(SONG)}
    assert len(clips) == 3 and studio_client.private_clip not in clips
    disliked, liked = sorted(clips)[:2]
    clip_review.record(disliked, "nope")
    clip_review.record(liked, "like")
    ranks = {f.clip.id: f.rank for f in ep.gather(SONG)}
    assert ranks[liked] == max(ranks.values()) and ranks[disliked] == min(ranks.values())
    clip_review.reset()
