import asyncio
import hashlib
import json
import os
import shutil
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import config, db, uploads
from app.main import app

MB = 1024 * 1024
FFMPEG_MISSING = shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None
needs_ffmpeg = pytest.mark.skipif(FFMPEG_MISSING, reason="ffmpeg/ffprobe not installed")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def fan(client, make_fan):
    return make_fan(client)   # adult, Clip Passport: "Artist may license"


def create(client, headers, size, **extra):
    body = {"filename": "concert.mp4", "total_bytes": size, "mime_type": "video/mp4", **extra}
    res = client.post("/api/uploads", json=body, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()


def put(client, headers, upload_id, offset, data):
    return client.put(f"/api/uploads/{upload_id}", params={"offset": offset}, content=data,
                      headers={**headers, "Content-Type": "application/octet-stream"})


def received(client, headers, upload_id):
    res = client.get(f"/api/uploads/{upload_id}", headers=headers)
    assert res.status_code == 200
    return res.json()["received_bytes"]


def resume_to_end(client, headers, upload_id, data, chunk_size):
    """What the phone does after reconnecting: ask where to resume, then send the rest."""
    pos = received(client, headers, upload_id)
    while pos < len(data):
        res = put(client, headers, upload_id, pos, data[pos:pos + chunk_size])
        assert res.status_code == 200, res.text
        pos = res.json()["received_bytes"]
    return pos


async def raw_put(upload_id, offset, token, pieces, *, declared_length, disconnect=True,
                  gates=None, arrived=None):
    """Call the ASGI app directly so a body can stop half way, like a phone losing signal.

    pieces: body parts sent one by one; after the last one the client disconnects
    (disconnect=True) or ends the body normally. gates[i]: wait for this event before
    sending piece i; arrived[i]: set when the server asks for piece i.
    """
    gates, arrived = gates or {}, arrived or {}
    path = f"/api/uploads/{upload_id}"
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT",
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": f"offset={offset}".encode(),
        "headers": [(b"host", b"testserver"), (b"authorization", f"Bearer {token}".encode()),
                    (b"content-type", b"application/octet-stream"),
                    (b"content-length", str(declared_length).encode())],
        "client": ("testclient", 50000), "server": ("testserver", 80),
    }
    step = {"i": 0}

    async def receive():
        i = step["i"]
        step["i"] += 1
        if i < len(pieces):
            if i in arrived:
                arrived[i].set()
            if i in gates:
                await gates[i].wait()
            last = i == len(pieces) - 1
            return {"type": "http.request", "body": pieces[i], "more_body": disconnect or not last}
        return {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(body)


# ---------------------------------------------------------------------------
def test_upload_needs_login_and_an_accepted_passport(client, make_fan):
    assert client.post("/api/uploads", json={"filename": "a.mp4", "total_bytes": 10}).status_code == 401
    no_passport = make_fan(client, consent=None)
    res = client.post("/api/uploads", json={"filename": "a.mp4", "total_bytes": 10},
                      headers=no_passport["headers"])
    assert res.status_code == 409 and "Clip Passport" in res.json()["detail"]


def test_create_upload_validation(client, fan):
    h = fan["headers"]
    res = client.post("/api/uploads", json={"filename": "notes.txt", "total_bytes": 10, "mime_type": "text/plain"},
                      headers=h)
    assert res.status_code == 415
    res = client.post("/api/uploads", json={"filename": "big.mp4", "total_bytes": config.UPLOAD_MAX_BYTES + 1},
                      headers=h)
    assert res.status_code == 413
    res = client.post("/api/uploads", json={"filename": "a.mp4", "total_bytes": 10, "zone": "Backstage"}, headers=h)
    assert res.status_code == 422
    res = client.post("/api/uploads", json={"filename": "a.mp4", "total_bytes": 10,
                                            "filmed_at": "2026-12-10T20:05:00"}, headers=h)   # no time zone
    assert res.status_code == 422
    up = create(client, h, 10, filename="C:\\fakepath\\clip.MOV", mime_type="video/quicktime")
    assert up["filename"] == "clip.MOV" and up["chunk_size"] == 2 * MB and up["received_bytes"] == 0
    assert db.get("uploads", "id", up["id"])["zone"] == "Front-Left"   # the ticket's zone


def test_interrupted_chunk_resumes_from_the_last_received_byte(client, fan):
    """5 MB in 2 MB chunks; the signal drops 700 KB into the second chunk."""
    h = fan["headers"]
    data = os.urandom(5 * MB + 123)
    up = create(client, h, len(data))
    uid = up["id"]

    first = put(client, h, uid, 0, data[:2 * MB])
    assert first.status_code == 200
    assert first.json() == {"received_bytes": 2 * MB, "total_bytes": len(data), "chunk_bytes": 2 * MB,
                            "complete": False}

    # Second chunk: three pieces arrive (700 KB), then the connection is gone.
    cut = 700 * 1024
    pieces = [data[2 * MB:2 * MB + 300_000], data[2 * MB + 300_000:2 * MB + 600_000],
              data[2 * MB + 600_000:2 * MB + cut]]
    asyncio.run(raw_put(uid, 2 * MB, fan["token"], pieces, declared_length=2 * MB))
    assert received(client, h, uid) == 2 * MB + cut          # not rolled back to the chunk start

    # Re-sending from the chunk start is refused, with the exact resume point.
    stale = put(client, h, uid, 2 * MB, data[2 * MB:4 * MB])
    assert stale.status_code == 409
    assert stale.json()["received_bytes"] == 2 * MB + cut

    assert resume_to_end(client, h, uid, data, 2 * MB) == len(data)
    assert uploads._part_path(uid).read_bytes() == data      # byte-for-byte identical

    chunks = db.query_all("SELECT byte_offset, size FROM upload_chunks WHERE upload_id = ? ORDER BY byte_offset",
                          (uid,))
    assert chunks[0] == {"byte_offset": 0, "size": 2 * MB}
    assert chunks[1] == {"byte_offset": 2 * MB, "size": cut}
    assert sum(c["size"] for c in chunks) == len(data)

    # Random bytes are not a video: ffprobe rejects them and the upload is marked failed.
    if not FFMPEG_MISSING:
        res = client.post(f"/api/uploads/{uid}/complete", headers=h)
        assert res.status_code == 422 and res.json()["detail"] == ("This file is not a playable video. Pick another "
                                                                   "file, or film the clip again.")   # no ffprobe output
        assert db.get("uploads", "id", uid)["status"] == "failed"
        assert not uploads._part_path(uid).exists()


def test_chunk_size_and_offset_rules(client, fan):
    h = fan["headers"]
    up = create(client, h, 3 * MB)
    too_big = put(client, h, up["id"], 0, b"x" * (2 * MB + 1))
    assert too_big.status_code == 413 and too_big.json()["received_bytes"] == 0
    gap = put(client, h, up["id"], 100, b"x" * 10)
    assert gap.status_code == 409 and gap.json()["received_bytes"] == 0
    early = client.post(f"/api/uploads/{up['id']}/complete", headers=h)
    assert early.status_code == 409 and early.json()["received_bytes"] == 0


def test_a_new_request_takes_over_from_one_hanging_on_a_dead_connection(client, fan):
    """After a signal drop the old request can hang; the retry must win and the old one must not write."""
    h = fan["headers"]
    data = os.urandom(150_000)
    uid = create(client, h, len(data))["id"]

    async def scenario():
        release, waiting = asyncio.Event(), asyncio.Event()
        old = asyncio.create_task(raw_put(
            uid, 0, fan["token"], [data[:50_000], data[50_000:]], declared_length=len(data),
            disconnect=False, gates={1: release}, arrived={1: waiting}))
        await waiting.wait()              # the old request has 50 KB buffered and is stuck
        new = await raw_put(uid, 0, fan["token"], [data], declared_length=len(data), disconnect=False)
        release.set()                     # the old connection finally delivers more bytes
        return new, await old

    (new_status, new_body), (old_status, old_body) = asyncio.run(scenario())
    assert new_status == 200 and new_body["received_bytes"] == len(data)
    assert old_status == 409 and old_body["received_bytes"] == len(data)
    assert received(client, h, uid) == len(data)
    assert uploads._part_path(uid).read_bytes() == data


def test_uploads_are_private_to_their_owner(client, fan, make_fan):
    uid = create(client, fan["headers"], 100)["id"]
    other = make_fan(client)["headers"]
    assert client.get(f"/api/uploads/{uid}", headers=other).status_code == 404
    assert put(client, other, uid, 0, b"x" * 100).status_code == 404
    assert client.post(f"/api/uploads/{uid}/complete", headers=other).status_code == 404
    assert client.delete(f"/api/uploads/{uid}", headers=other).status_code == 404


def test_cancel_upload(client, fan):
    h = fan["headers"]
    uid = create(client, h, 100)["id"]
    put(client, h, uid, 0, b"x" * 40)
    res = client.delete(f"/api/uploads/{uid}", headers=h)
    assert res.status_code == 200 and res.json()["status"] == "cancelled"
    assert not uploads._part_path(uid).exists()
    assert put(client, h, uid, 40, b"x" * 60).status_code == 409


# --- Real video files ---------------------------------------------------------
@pytest.fixture(scope="module")
def video(synth, tmp_path_factory):
    """2 s synthetic clip whose metadata says it was filmed at 20:05 (5 min in: Glass Tide)."""
    path = tmp_path_factory.mktemp("upload") / "glass-tide.mp4"
    synth.make_clip(path, duration=2.0, width=180, height=320, fps=15, seed=2,
                    filmed_at="2026-12-10T20:05:00+02:00")
    return path.read_bytes()


@pytest.fixture(scope="module")
def video_no_metadata(synth, tmp_path_factory):
    path = tmp_path_factory.mktemp("upload") / "plain.mp4"
    synth.make_clip(path, duration=2.0, width=180, height=320, fps=15, seed=3)
    return path.read_bytes()


@needs_ffmpeg
def test_video_upload_with_a_drop_becomes_a_clip(client, fan, video, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_CHUNK_BYTES", 16 * 1024)   # several chunks for a small clip
    h = fan["headers"]
    up = create(client, h, len(video))
    uid = up["id"]
    assert up["chunk_size"] == 16 * 1024

    put(client, h, uid, 0, video[:16 * 1024])
    asyncio.run(raw_put(uid, 16 * 1024, fan["token"], [video[16 * 1024:16 * 1024 + 5000]],
                        declared_length=16 * 1024))
    assert received(client, h, uid) == 16 * 1024 + 5000
    resume_to_end(client, h, uid, video, 16 * 1024)

    res = client.post(f"/api/uploads/{uid}/complete", headers=h)
    assert res.status_code == 200, res.text
    clip = res.json()
    assert clip["status"] == "uploaded"
    assert clip["sha256"] == hashlib.sha256(video).hexdigest()
    assert (clip["width"], clip["height"]) == (180, 320)
    assert abs(clip["duration_s"] - 2.0) < 0.3
    assert clip["filmed_at_source"] == "file_metadata" and clip["filmed_at_simulated"] is False
    assert clip["filmed_at"].startswith("2026-12-10T20:05:00")
    assert clip["show_offset_s"] == 300 and clip["song"] == "Glass Tide"
    assert clip["zone"] == "Front-Left"
    p = clip["passport"]
    assert p["licensable"] is True and p["music_rights"] == "label_catalog"
    assert p["consent_level"] == "artist_license"

    stored = db.get("clips", "id", clip["id"])
    assert (config.settings.data_dir / stored["file_path"]).read_bytes() == video
    assert not uploads._part_path(uid).exists()
    assert db.get("passports", "clip_id", clip["id"])["licensable"] == 1

    again = client.post(f"/api/uploads/{uid}/complete", headers=h)        # retry after a lost response
    assert again.status_code == 200 and again.json()["id"] == clip["id"]
    assert put(client, h, uid, len(video), b"x").status_code == 409
    assert client.get(f"/api/uploads/{uid}", headers=h).json()["clip_id"] == clip["id"]

    mine = client.get("/api/me/clips", headers=h).json()
    assert [c["id"] for c in mine] == [clip["id"]] and mine[0]["filename"] == "concert.mp4"
    assert client.get("/api/me", headers=h).json()["clip_count"] == 1


def _upload_whole(client, headers, data, **extra):
    uid = create(client, headers, len(data), **extra)["id"]
    resume_to_end(client, headers, uid, data, 2 * MB)
    res = client.post(f"/api/uploads/{uid}/complete", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


@needs_ffmpeg
def test_filming_time_sources(client, make_fan, video, video_no_metadata):
    adult = make_fan(client)["headers"]
    sim = _upload_whole(client, adult, video, filmed_at="2026-12-10T20:16:00+02:00",
                        filmed_at_source="simulated")
    assert sim["filmed_at_simulated"] is True and sim["song"] == "Afterglow"   # beats the file's own time

    device = _upload_whole(client, adult, video_no_metadata, filmed_at="2026-12-10T20:03:32+02:00",
                           filmed_at_source="device_clock")
    assert device["filmed_at_source"] == "device_clock"
    end = datetime.fromisoformat("2026-12-10T20:03:32+02:00")      # the phone's file time = end of recording
    start = datetime.fromisoformat(device["filmed_at"])
    assert abs((end - start).total_seconds() - device["duration_s"]) < 0.01
    assert device["song"] == "Glass Tide"                          # midpoint ~211 s

    fallback = _upload_whole(client, adult, video_no_metadata)
    assert fallback["filmed_at_source"] == "upload_time"


@needs_ffmpeg
def test_minor_clip_is_never_licensable(client, make_fan, video):
    teen = make_fan(client, birth_year=2009, consent="artist_use")["headers"]
    clip = _upload_whole(client, teen, video)
    p = clip["passport"]
    assert p["age_group"] == "16to17" and p["licensable"] is False
    assert p["uses"]["artist_edits"]["allowed"] is True
    res = client.post("/api/uploads", json={"filename": "a.mp4", "total_bytes": 10,
                                            "consent_level": "artist_license"}, headers=teen)
    assert res.status_code == 422
