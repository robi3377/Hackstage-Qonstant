import dataclasses

import pytest
from fastapi.testclient import TestClient

from app import config, db, media, uploads
from app.main import app
from conftest import load_script

smoke = load_script("smoke_flow")
STEPS = ["health", "ticket", "gap", "signup", "challenge", "clip", "upload", "complete", "analysis", "pulse",
         "brand", "venue", "reward", "studio", "board", "recap"]


@pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
def test_the_whole_loop_in_process(tmp_path, monkeypatch):
    # As on the real server: the smoke clip is a synthetic test clip, hidden unless the flow asks for it.
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, hide_test_clips=True))
    lines = []
    with TestClient(app) as client:
        result = smoke.run(smoke.InProcessApi(client, app), out=lines.append, work_dir=tmp_path)
    steps = {name: (status, detail) for name, status, detail in result["steps"]}
    assert result["ok"], "\n".join(lines)
    assert list(steps) == STEPS
    assert all(status == "OK" for name, (status, _) in steps.items() if name != "brand"), "\n".join(lines)
    assert steps["brand"][0] in ("OK", "SKIP")
    assert lines[-1].startswith("Smoke flow:") and "0 FAIL" in lines[-1]

    ctx = result["ctx"]
    assert ctx["resumed_from"] > 0                       # the dropped chunk's bytes were kept, not resent
    assert "password" not in ctx and all("password" not in line.lower() for line in lines)
    upload = db.get("uploads", "id", ctx["upload_id"])
    assert upload["status"] == "complete" and upload["received_bytes"] == upload["total_bytes"]
    assert db.get("edits", "id", ctx["edit_id"])["status"] == "ready"
    assert "hidden from the artist as a test clip" in steps["studio"][1]
    clip = uploads.get_clip(ctx["clip_id"])               # one line says everything the clip earned
    assert clip.source == "synthetic_test"
    assert len(clip.challenges) == 1 and clip.earned.endswith(", challenge completed")
    assert clip.earned.startswith(f"+{clip.points.amount + clip.challenges[0].points}: ")


class _DownApi:
    where = "nowhere"

    def request(self, *args, **kwargs):
        raise smoke.StepFailed("cannot reach nowhere: connection refused")


def test_a_failed_step_skips_the_rest():
    lines = []
    result = smoke.run(_DownApi(), out=lines.append)
    assert not result["ok"]
    assert [s[1] for s in result["steps"]] == ["FAIL"] + ["SKIP"] * (len(STEPS) - 1)
    assert lines[0].startswith("FAIL  health") and "connection refused" in lines[0]
    assert "1 FAIL" in lines[-1]
