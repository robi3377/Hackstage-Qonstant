import shutil
import subprocess
import sys

import numpy as np
import pytest

FFMPEG_MISSING = shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None
INSTALL_HINT = {
    "win32": "choco install ffmpeg   (or: winget install Gyan.FFmpeg)",
    "darwin": "brew install ffmpeg",
}.get(sys.platform, "sudo apt install ffmpeg")

pytestmark = pytest.mark.skipif(FFMPEG_MISSING, reason=f"ffmpeg/ffprobe not installed: {INSTALL_HINT}")

W, H = 360, 640


def _frame(path, t):
    """Decode one RGB frame at time t as a numpy array."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(H, W, 3).astype(np.int16)


@pytest.fixture(scope="module")
def clip(synth, tmp_path_factory):
    out = tmp_path_factory.mktemp("synth") / "clip.mp4"
    info = synth.make_clip(out, duration=2.0, width=W, height=H, fps=15, sponsor="Quilla Water",
                           seed=5, filmed_at="2026-12-10T20:05:00+02:00")
    return info


def test_clip_is_vertical_with_video_and_audio(synth, clip):
    facts = synth.probe(clip["path"])
    assert facts["has_video"] and facts["has_audio"]
    assert (facts["width"], facts["height"]) == (W, H)
    assert facts["height"] > facts["width"]
    assert abs(facts["duration_s"] - 2.0) < 0.3


def test_clip_is_labeled_in_metadata(synth, clip):
    tags = synth.probe(clip["path"])["tags"]
    assert "AI-generated - Afterglow" in tags["comment"]
    assert tags["creation_time"].startswith("2026-12-10T18:05:00")
    assert clip["label"] == "AI-generated - Afterglow"


def test_clip_has_motion(clip):
    a, b = _frame(clip["path"], 0.2), _frame(clip["path"], 1.6)
    assert np.abs(a - b).mean() > 3.0


def test_clip_shows_the_sponsor_banner(clip):
    target = np.array([0x00, 0xB3, 0xA4])  # Quilla Water teal
    frame = _frame(clip["path"], 1.0)
    close = np.linalg.norm(frame - target, axis=2) < 45
    banner = clip["banner"]
    expected = banner["w"] * banner["h"] * 0.5
    assert close.sum() > expected


def test_cli_rejects_bad_color(synth, tmp_path):
    assert synth.main(["--out", str(tmp_path / "x.mp4"), "--duration", "1", "--color", "teal"]) == 1
