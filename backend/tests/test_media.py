import math
import shutil
import subprocess

import numpy as np
import pytest

from app import media

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


@pytest.fixture(scope="module")
def clip(synth, tmp_path_factory):
    """6 s vertical synthetic clip with a Lunora Mobile banner and a generated tone."""
    path = tmp_path_factory.mktemp("media") / "lunora.mp4"
    info = synth.make_clip(path, duration=6.0, width=360, height=640, fps=24, sponsor="Lunora Mobile", seed=5)
    return path, info


@needs_ffmpeg
def test_extract_signals_and_frames(clip, tmp_path):
    path, info = clip
    m = media.extract(path, tmp_path / "frames", max_frames=12)

    assert abs(m.duration_s - 6.0) < 0.2
    assert (m.width, m.height) == (360, 640)
    assert m.has_audio is True
    # One value per second for every signal.
    assert m.seconds == math.ceil(m.duration_s - 1e-6) == 6
    for arr in (m.loudness_db, m.clipping, m.motion, m.shake, m.sharpness, m.energy):
        assert isinstance(arr, np.ndarray) and arr.shape == (6,)
        assert np.all(np.isfinite(arr))
    # The tone gets louder over the clip (crescendo in the generator).
    assert -40 < m.loudness_db[0] < m.loudness_db[-1] < -3
    assert np.all(m.clipping < 0.01)
    assert np.all((m.motion > 0) & (m.motion < 1))          # lights and the shape move
    assert np.all(m.shake > 0)                              # simulated hand-held shake
    assert np.all(m.sharpness > 50)
    assert np.all((m.energy >= 0) & (m.energy <= 1))

    # About one frame per second for a short clip, evenly spaced, as real JPEG files.
    assert [f.t_s for f in m.frames] == pytest.approx([0.5, 1.5, 2.5, 3.5, 4.5, 5.5], abs=0.05)
    for f in m.frames:
        data = f.path.read_bytes()
        assert data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"
        assert b"Exif" not in data and b"Lavc" not in data   # no metadata in what may be sent to Claude
        assert max(f.width, f.height) <= media.JPEG_LONG_SIDE
    assert m.thumbs.ndim == 4 and m.thumbs.shape[-1] == 3 and len(m.thumbs) == len(m.thumb_times) >= 10


@needs_ffmpeg
def test_frame_count_follows_max_frames(clip, tmp_path):
    path, _ = clip
    m = media.extract(path, tmp_path / "f3", max_frames=3)
    assert [f.t_s for f in m.frames] == pytest.approx([1.0, 3.0, 5.0], abs=0.05)
    assert len(list((tmp_path / "f3").glob("*.jpg"))) == 3


def test_frame_times():
    assert media.frame_times(2.0, 12) == [0.5, 1.5]
    assert media.frame_times(60.0, 12) == [2.5 + 5 * k for k in range(12)]
    assert media.frame_times(0.4, 12) == [0.2]
    assert len(media.frame_times(600, 12)) == 12


def test_audio_per_second():
    rate = 1000
    t = np.arange(3 * rate) / rate
    samples = np.concatenate([np.zeros(rate), 0.1 * np.sin(2 * np.pi * 50 * t[:rate]), np.ones(rate)])
    loud, clip = media.audio_per_second(samples, 3, rate)
    assert loud[0] == media.SILENCE_DB
    assert loud[1] == pytest.approx(20 * math.log10(0.1 / math.sqrt(2)), abs=0.1)   # -23 dBFS
    assert loud[2] == pytest.approx(0.0) and clip[2] == 1.0 and clip[1] == 0.0


@needs_ffmpeg
def test_clip_without_sound(tmp_path):
    path = tmp_path / "silent.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:duration=2",
                    "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True)
    m = media.extract(path, tmp_path / "frames")
    assert m.has_audio is False
    assert np.all(m.loudness_db == media.SILENCE_DB)
    assert (m.width, m.height) == (320, 240) and len(m.frames) == 2


@needs_ffmpeg
def test_not_a_video(tmp_path):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video at all" * 100)
    with pytest.raises(media.MediaError):
        media.extract(bad, tmp_path / "frames")


def test_missing_ffmpeg_is_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(media.MediaError, match="not installed"):
        media.extract(tmp_path / "x.mp4", tmp_path / "frames")
