import base64
import dataclasses
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import config, db, media, moment_scan, pipeline
from app.main import app
from app.schemas import MomentScanAnalysis, MomentScanRecord

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2", reason="anthropic>=2 (with httpx2) is required: pip install -r requirements.txt")

CTX = moment_scan.ScanContext(duration_s=6.0, song="Paper Comets", song_confidence="high",
                              filmed_at_source="file_metadata", clip_start_show_s=500.0,
                              songs_in_clip=("Paper Comets",), in_label_catalog=True)

GOOD_ANALYSIS = {
    "key_moments": [{"t_s": 2.0, "kind": "build_up", "label": "Lights sweep in", "energy": 0.6},
                    {"t_s": 4.5, "kind": "peak", "label": "Chorus lights burst", "energy": 0.9}],
    "sponsors": [{"sponsor": "Zentrix Energy", "area_pct": 4.5, "position": "center",
                  "time_ranges": [{"start_s": 0.0, "end_s": 6.0}]}],
    "faces": {"foreground_faces": False},
    "quality": {"stability": 0.8, "sharpness": 0.85, "sound": 0.7, "overall": 0.79, "notes": "Steady and sharp."},
    "cut_suggestion": {"start_s": 1.5, "end_s": 5.5, "reason": "Build-up into the peak."},
    "summary": "Stage lights build into a bright peak with a sponsor banner in view.",
}


@pytest.fixture(scope="module")
def zentrix_clip(synth, tmp_path_factory):
    path = tmp_path_factory.mktemp("scan") / "zentrix.mp4"
    synth.make_clip(path, duration=6.0, width=360, height=640, fps=24, sponsor="Zentrix Energy", seed=1)
    return path


@pytest.fixture(scope="module")
def zentrix_media(zentrix_clip, tmp_path_factory):
    return media.extract(zentrix_clip, tmp_path_factory.mktemp("frames"))


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Mock mode
# ---------------------------------------------------------------------------
@needs_ffmpeg
def test_mock_scan_fills_and_validates_the_schema(zentrix_clip, tmp_path):
    record = moment_scan.scan_file(zentrix_clip, "mock-test-" + _sha(zentrix_clip), CTX,
                                   frames_dir=tmp_path / "frames", mode="mock")
    # The stored JSON validates against the record schema, and its analysis part against the analyzer schema.
    data = json.loads(record.to_json())
    again = MomentScanRecord.model_validate(data)
    MomentScanAnalysis.model_validate(data)
    assert again.to_json() == record.to_json()

    meta = data["_meta"]
    assert meta["mode"] == "mock" and meta["simulated"] is True and meta["label"] == "Simulated analysis"
    assert meta["ai_generated"] is True and meta["ai_label"] == "AI-generated - Afterglow"
    assert meta["model"] is None and meta["attempts"] == 0 and meta["cached"] is False
    assert meta["frames_analyzed"] == 6 and meta["analysis_ms"] > 0

    assert data["likely_song"]["title"] == "Paper Comets"
    assert data["likely_song"]["source"] == "filming_time_vs_setlist"
    assert data["likely_song"]["confidence"] == "high" and data["likely_song"]["in_label_catalog"] is True

    duration = data["duration_s"]
    assert 1 <= len(data["key_moments"]) <= 8
    assert all(0 <= k["t_s"] <= duration and 0 <= k["energy"] <= 1 for k in data["key_moments"])
    assert [k["t_s"] for k in data["key_moments"]] == sorted(k["t_s"] for k in data["key_moments"])
    assert 0 <= data["cut_suggestion"]["start_s"] < data["cut_suggestion"]["end_s"] <= duration
    for key in ("stability", "sharpness", "sound", "overall"):
        assert 0 <= data["quality"][key] <= 1
    assert data["faces"] == {"foreground_faces": False}
    assert "Paper Comets" in data["summary"] and len(data["summary"]) <= 200
    assert len(data["signals"]["energy"]) == data["signals"]["seconds"] == 6

    # The banner's brand color is found, and only that sponsor.
    assert [s["sponsor"] for s in data["sponsors"]] == ["Zentrix Energy"]
    sighting = data["sponsors"][0]
    assert 1 < sighting["area_pct"] < 10 and sighting["size"] in ("medium", "large")
    assert sighting["time_ranges"][0]["start_s"] == 0 and sighting["time_ranges"][-1]["end_s"] >= 5.5


@needs_ffmpeg
def test_mock_is_deterministic_and_finds_each_sponsor(synth, zentrix_media, tmp_path):
    first = moment_scan.analyze_mock(zentrix_media, CTX)
    assert moment_scan.analyze_mock(zentrix_media, CTX) == first
    for sponsor in ("Lunora Mobile", "Quilla Water"):
        path = tmp_path / f"{sponsor}.mp4"
        synth.make_clip(path, duration=3.0, width=270, height=480, fps=15, sponsor=sponsor, seed=2)
        found = moment_scan.analyze_mock(media.extract(path, tmp_path / sponsor), CTX)
        assert [s.sponsor for s in found.sponsors] == [sponsor]


@needs_ffmpeg
def test_scan_is_cached_by_file_hash(zentrix_clip, tmp_path, monkeypatch):
    sha = "cache-test-" + _sha(zentrix_clip)
    first = moment_scan.scan_file(zentrix_clip, sha, CTX, frames_dir=tmp_path / "a", mode="mock")
    monkeypatch.setattr(media, "extract", lambda *a, **k: pytest.fail("a cached clip must not be analyzed again"))
    second = moment_scan.scan_file(zentrix_clip, sha, CTX, frames_dir=tmp_path / "b", mode="mock")
    assert second.meta.cached is True and first.meta.cached is False
    assert second.key_moments == first.key_moments and second.signals == first.signals
    row = db.query_one("SELECT hits FROM scan_cache WHERE sha256 = ?", (sha,))
    assert row["hits"] == 1


# ---------------------------------------------------------------------------
# Claude mode, with a fake API behind the SDK's real HTTP layer
# ---------------------------------------------------------------------------
class FakeClaude:
    """Answers Messages API requests from a script and keeps every request it received."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer) and not isinstance(answer, httpx2.Response):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


def message(analysis=None, *, stop_reason="end_turn", text=None, model="claude-opus-5-5"):
    body_text = text if text is not None else json.dumps(analysis or GOOD_ANALYSIS)
    return httpx2.Response(200, json={
        "id": "msg_test", "type": "message", "role": "assistant", "model": model,
        "content": [{"type": "text", "text": body_text}] if body_text else [],
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 1200, "output_tokens": 300},
    })


def error(status, kind="api_error"):
    return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": "test"}})


@pytest.fixture()
def claude_mode(monkeypatch):
    """Switch to claude mode with a fake API. Returns a function that installs the fake."""
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, scan_mode="claude", anthropic_api_key="sk-ant-test-not-a-real-key"))
    monkeypatch.setattr(moment_scan, "RETRY_BACKOFF_S", (0.0, 0.0))

    def install(fake: FakeClaude) -> FakeClaude:
        client = anthropic.Anthropic(api_key="sk-ant-test-not-a-real-key", max_retries=0,
                                     http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(fake)))
        monkeypatch.setattr(moment_scan, "make_client", lambda timeout_s: client.with_options(timeout=timeout_s))
        return fake
    return install


def _finish_leftover_clips():
    """Clips other test modules left queued are analyzed now (mock), so they don't reach the fake API."""
    pipeline.stop()
    for row in db.query_all("SELECT id FROM clips WHERE status != 'available' AND status != 'failed'"):
        db.execute("UPDATE clips SET status = 'uploaded' WHERE id = ?", (row["id"],))
        pipeline.process_clip(row["id"])


def _walk_keys(node, skip=("schema",)):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            if k not in skip:
                yield from _walk_keys(v, skip)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_keys(v, skip)


ALLOWED_REQUEST_KEYS = {"model", "max_tokens", "system", "messages", "output_config", "format", "type", "schema",
                        "effort", "fallbacks", "role", "content", "text", "source", "media_type", "data"}


@needs_ffmpeg
def test_claude_payload_contains_no_personal_data(claude_mode, make_fan, zentrix_clip):
    """Upload a clip as a fan, let the background worker scan it in claude mode, inspect the HTTP request."""
    _finish_leftover_clips()
    fake = claude_mode(FakeClaude(message()))
    with TestClient(app) as client:
        fan = make_fan(client, zone="Front-Right")
        data = zentrix_clip.read_bytes()
        res = client.post("/api/uploads", headers=fan["headers"], json={
            "filename": "Jane Doe - row 3 at Mira Vale.mp4", "total_bytes": len(data), "mime_type": "video/mp4",
            "filmed_at": "2026-12-10T20:08:20+02:00", "filmed_at_source": "simulated"})
        upload_id = res.json()["id"]
        client.put(f"/api/uploads/{upload_id}", params={"offset": 0}, content=data,
                   headers={**fan["headers"], "Content-Type": "application/octet-stream"})
        clip = client.post(f"/api/uploads/{upload_id}/complete", headers=fan["headers"]).json()
        clip = _wait_until_done(client, fan["headers"], clip["id"])

    assert clip["status"] == "available"
    assert clip["scan_mode"] == "claude" and clip["scan_label"] == "AI analysis"
    meta = clip["scan"]["_meta"]
    assert meta["mode"] == "claude" and meta["simulated"] is False and meta["model"] == "claude-opus-5-5"
    assert meta["attempts"] == 1 and meta["ai_generated"] is True
    assert clip["scan"]["summary"] == GOOD_ANALYSIS["summary"]

    assert len(fake.requests) == 1
    request = fake.requests[0]
    body = fake.bodies()[0]
    raw = request.content.decode()

    # Nothing that identifies the fan, the ticket, the clip or the upload.
    personal = [fan["ticket"], fan["password"], "Jane Doe", "row 3", upload_id, clip["id"], clip["sha256"],
                clip["filmed_at"], "20:08:20", "Front-Right", "fan_id", "ticket", "zone", "filename",
                "sha256", "upload"]
    for value in personal:
        assert value not in raw, f"{value!r} must not be sent to Claude"
    for name, value in request.headers.items():
        assert fan["ticket"] not in value and clip["id"] not in value and upload_id not in value
    assert request.url.path == "/v1/messages" and "Jane" not in str(request.url)

    # Only the expected request fields, and only text + JPEG images in the message.
    assert set(_walk_keys(body)) <= ALLOWED_REQUEST_KEYS
    assert body["model"] == config.DEFAULT_MODEL and body["system"] == moment_scan.SYSTEM_PROMPT
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["effort"] == config.settings.scan_effort
    assert body["fallbacks"] == "default" and moment_scan.FALLBACK_BETA in request.headers["anthropic-beta"]
    [user] = body["messages"]
    assert user["role"] == "user"
    blocks = user["content"]
    assert {b["type"] for b in blocks} == {"text", "image"}
    images = [b for b in blocks if b["type"] == "image"]
    assert len(images) == meta["frames_analyzed"] <= config.MAX_FRAMES_LIMIT
    for img in images:
        jpeg = base64.b64decode(img["source"]["data"])
        assert img["source"]["media_type"] == "image/jpeg" and jpeg[:2] == b"\xff\xd8"
        assert b"Exif" not in jpeg and b"GPS" not in jpeg
    text = "\n".join(b["text"] for b in blocks if b["type"] == "text")
    assert "Paper Comets" in text and "Zentrix Energy" in text and "loudness_dbfs" in text   # show facts + numbers


def _wait_until_done(client, headers, clip_id, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        clip = client.get(f"/api/clips/{clip_id}", headers=headers).json()
        if clip["status"] in ("available", "failed"):
            return clip
        time.sleep(0.2)
    pytest.fail(f"clip {clip_id} still {clip['status']} after {timeout} s")


def _scan(clip_path, tmp_path, *, suffix):
    return moment_scan.scan_file(clip_path, f"{suffix}-{_sha(clip_path)}", CTX, frames_dir=tmp_path / suffix)


@needs_ffmpeg
@pytest.mark.parametrize("failure, reason, attempts", [
    (error(500), "API error 500", 3),
    (error(529, "overloaded_error"), "API error 529", 3),
    (error(429, "rate_limit_error"), "rate limited (429)", 3),
    (httpx2.ConnectError("network is down"), "could not reach the Claude API", 3),
    (httpx2.ReadTimeout("too slow"), "timed out", 3),
    (error(401, "authentication_error"), "API key rejected (401)", 1),
    (message(stop_reason="refusal", text=""), "Claude declined to analyze this clip", 1),
    (message(text='{"summary": "missing everything else"}'), "did not match the schema", 3),
    (message(stop_reason="max_tokens", text='{"key_mom'), "cut off", 3),
])
def test_failed_claude_call_falls_back_to_the_mock(claude_mode, zentrix_clip, tmp_path, failure, reason, attempts):
    fake = claude_mode(FakeClaude(failure))
    record = _scan(zentrix_clip, tmp_path, suffix=f"fail{len(reason)}{attempts}")
    meta = record.meta
    assert meta.mode == "mock_fallback" and meta.simulated is True and meta.label == "Simulated analysis"
    assert reason in meta.fallback_reason
    assert meta.attempts == attempts == len(fake.requests)          # 1 try + 2 retries for retryable errors
    assert [s.sponsor for s in record.sponsors] == ["Zentrix Energy"]   # the mock filled the same schema
    MomentScanRecord.model_validate_json(record.to_json())
    # A fallback is not cached: the next scan of this file tries Claude again.
    assert not db.query_one("SELECT 1 FROM scan_cache WHERE key = ?",
                            (moment_scan.cache_key(f"fail{len(reason)}{attempts}-{_sha(zentrix_clip)}", "claude", CTX),))


@needs_ffmpeg
def test_retry_succeeds_after_a_bad_answer(claude_mode, zentrix_clip, tmp_path):
    fake = claude_mode(FakeClaude(error(503), message(text="not json"), message()))
    record = _scan(zentrix_clip, tmp_path, suffix="retry-ok")
    assert record.meta.mode == "claude" and record.meta.attempts == 3 and len(fake.requests) == 3
    assert record.meta.fallback_reason is None
    again = _scan(zentrix_clip, tmp_path, suffix="retry-ok")              # cached: no new request
    assert again.meta.cached is True and again.meta.mode == "claude" and len(fake.requests) == 3


@needs_ffmpeg
def test_billed_tokens_are_kept_for_every_answer(claude_mode, zentrix_clip, tmp_path):
    # The fake bills 1200 in / 300 out per answer. A 503 has no answer and bills nothing; a bad answer is billed.
    claude_mode(FakeClaude(error(503), message(text="not json"), message()))
    record = _scan(zentrix_clip, tmp_path, suffix="tokens-ok")
    assert record.meta.mode == "claude" and (record.meta.input_tokens, record.meta.output_tokens) == (2400, 600)
    claude_mode(FakeClaude(message(stop_reason="max_tokens", text='{"key_mom')))
    record = _scan(zentrix_clip, tmp_path, suffix="tokens-cut")
    assert record.meta.mode == "mock_fallback" and (record.meta.input_tokens, record.meta.output_tokens) == (3600, 900)
    assert moment_scan.cost_usd("claude-opus-5-5", 2400, 600) == pytest.approx((2400 * 4 + 600 * 20) / 1e6)
    assert moment_scan.cost_usd("a-model-without-a-price", 2400, 600) is None


@needs_ffmpeg
def test_retries_without_the_fallback_beta_if_it_is_rejected(claude_mode, zentrix_clip, tmp_path):
    fake = claude_mode(FakeClaude(error(400, "invalid_request_error"), message()))
    record = _scan(zentrix_clip, tmp_path, suffix="no-beta")
    assert record.meta.mode == "claude" and record.meta.attempts == 2
    first, second = fake.bodies()
    assert first["fallbacks"] == "default" and "fallbacks" not in second


@needs_ffmpeg
def test_time_budget_stops_retries(claude_mode, zentrix_clip, tmp_path, monkeypatch):
    """Slow failures: once less than MIN_ATTEMPT_S of the budget is left, no new attempt starts."""
    monkeypatch.setattr(config, "SCAN_BUDGET_S", 8.0)
    fake = claude_mode(FakeClaude(lambda: (time.sleep(2.0), error(500))[1]))
    started = time.monotonic()
    record = _scan(zentrix_clip, tmp_path, suffix="budget")
    assert record.meta.mode == "mock_fallback"
    assert "API error 500" in record.meta.fallback_reason and "time budget of 8 s used up" in record.meta.fallback_reason
    assert record.meta.attempts == len(fake.requests) == 2          # 0-2 s, 2-4 s; then only 4 s were left
    assert time.monotonic() - started < 8


@needs_ffmpeg
def test_claude_answer_is_fitted_to_the_clip(claude_mode, zentrix_clip, tmp_path):
    sloppy = json.loads(json.dumps(GOOD_ANALYSIS))
    sloppy["key_moments"] = [{"t_s": 99, "kind": "peak", "label": "Late", "energy": 1.4},
                             {"t_s": 1, "kind": "calm", "label": "Early", "energy": 0.1}]
    sloppy["cut_suggestion"] = {"start_s": 4, "end_s": 40, "reason": "x"}
    claude_mode(FakeClaude(message(sloppy)))
    record = _scan(zentrix_clip, tmp_path, suffix="fit")
    assert record.meta.mode == "claude"
    assert [(k.t_s, k.energy) for k in record.key_moments] == [(1.0, 0.1), (record.duration_s, 1.0)]
    assert record.cut_suggestion.end_s == record.duration_s
