"""Media signals for Moment Scan, measured locally with ffmpeg/ffprobe and NumPy.

`extract(path, frames_dir)` returns, for one clip:
- duration, display size (phone rotation applied) and whether it has sound;
- up to AFTERGLOW_MAX_FRAMES evenly spaced JPEG frames with their timestamps
  (no metadata in the JPEGs: no GPS, no camera info);
- per second: audio loudness (RMS, dBFS), share of clipped samples, motion
  (mean absolute difference between consecutive frames), camera shake (global
  shift between frames, found by phase correlation) and sharpness (variance of
  the Laplacian);
- small color thumbnails (2 per second) that the offline mock uses to look for
  the sponsors' colors.

Only pixels and numbers: no face detection or recognition happens here.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
from functools import lru_cache
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import config

PROBE_TIMEOUT_S = 60
DECODE_TIMEOUT_S = 180
FRAME_TIMEOUT_S = 30

ANALYSIS_LONG_SIDE = 320      # px, for motion / shake / sharpness
ANALYSIS_FPS = 8.0            # frames per second analyzed (fewer for long clips)
MAX_ANALYSIS_FRAMES = 1200
THUMB_FPS = 2.0               # color thumbnails per second, for the mock's sponsor search
MAX_THUMBS = 240
JPEG_LONG_SIDE = 768          # px, frames sent to Claude (smaller ones are not upscaled)
AUDIO_RATE = 16000
SILENCE_DB = -100.0
MOTION_REF = 0.06             # mean frame difference treated as "a lot of motion"


class MediaError(RuntimeError):
    """ffmpeg/ffprobe is missing or could not read the clip."""


@dataclass
class Frame:
    index: int
    t_s: float
    path: Path
    width: int
    height: int


@dataclass
class MediaSignals:
    duration_s: float
    width: int
    height: int
    has_audio: bool
    frames: list[Frame]
    loudness_db: np.ndarray        # per second, dBFS
    clipping: np.ndarray           # per second, share of samples at full scale
    motion: np.ndarray             # per second, 0-1
    shake: np.ndarray              # per second, share of the frame the image moves per second
    sharpness: np.ndarray          # per second, variance of the Laplacian
    thumbs: np.ndarray = field(repr=False)          # (K, h, w, 3) uint8
    thumb_times: np.ndarray = field(repr=False)     # (K,) seconds

    @property
    def seconds(self) -> int:
        return len(self.loudness_db)

    @property
    def loudness(self) -> np.ndarray:
        """Loudness mapped to 0-1: -60 dBFS (or quieter) = 0, -6 dBFS (or louder) = 1."""
        return np.clip((self.loudness_db + 60.0) / 54.0, 0.0, 1.0)

    @property
    def motion_norm(self) -> np.ndarray:
        return np.clip(self.motion / MOTION_REF, 0.0, 1.0)

    @property
    def energy(self) -> np.ndarray:
        """Per-second energy, 0-1: mostly sound, partly movement on screen."""
        if not self.has_audio:
            return self.motion_norm
        return np.clip(0.6 * self.loudness + 0.4 * self.motion_norm, 0.0, 1.0)


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


# ---------------------------------------------------------------------------
# Visible labels burned into videos (ingest and Artist Studio)
# ---------------------------------------------------------------------------
FONT_CANDIDATES = (
    "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf",
)


def find_font() -> str | None:
    """A TrueType font for ffmpeg's drawtext: AFTERGLOW_FONT, else our own Schibsted Grotesk, else a system font."""
    override = os.environ.get("AFTERGLOW_FONT")
    if override and Path(override).is_file():
        return override
    return next((str(f) for f in (config.FONTS_DIR / "SchibstedGrotesk-SemiBold.ttf", *FONT_CANDIDATES) if Path(f).is_file()), None)


def filter_path(path: Path | str) -> str:
    """A path inside a single-quoted ffmpeg filter option."""
    return str(path).replace("\\", "/").replace(":", "\\:").replace("'", "'\\\\\\''")


def drawtext(text: str, *, size: int, x: str, y: str, font: str | None, box: bool = True) -> str:
    """A drawtext filter for plain text (characters that need escaping are dropped)."""
    safe = re.sub(r"[^A-Za-z0-9 .,&+!?()·-]", "", text).strip() or "Afterglow"
    font_opt = f"fontfile='{filter_path(font)}':" if font else ""
    box_opt = f":box=1:boxcolor=black@0.5:boxborderw={max(4, size // 2)}" if box else ""
    return (f"drawtext={font_opt}text='{safe}':fontcolor=white@0.95:fontsize={size}:x={x}:y={y}"
            f":expansion=none{box_opt}")


@lru_cache(maxsize=1)
def _encoders() -> str:
    return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True,
                          check=False).stdout


def video_encoder() -> list[str]:
    """ffmpeg arguments for H.264 if this ffmpeg has libx264, else MPEG-4 Part 2."""
    if re.search(r"\blibx264\b", _encoders()):
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]
    return ["-c:v", "mpeg4", "-q:v", "4"]


def _even(value: float) -> int:
    n = int(round(value))
    return max(2, n - (n % 2))


def _fit(width: int, height: int, long_side: int, upscale: bool = False) -> tuple[int, int]:
    """Even dimensions with the long side at `long_side` (never larger than the source unless upscale)."""
    long_now = max(width, height)
    target = long_side if upscale else min(long_side, long_now)
    scale = target / long_now
    return _even(width * scale), _even(height * scale)


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------
def probe(path: Path) -> dict:
    """Duration, display size (rotation applied) and whether there is an audio stream."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration:stream=codec_type,width,height:stream_tags=rotate:stream_side_data=rotation",
           "-of", "json", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S, check=False)
    except FileNotFoundError as exc:
        raise MediaError("ffprobe is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError("ffprobe timed out") from exc
    if proc.returncode != 0:
        raise MediaError(f"ffprobe could not read the clip: {(proc.stderr or '').strip()[-200:]}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video or not video.get("width") or not video.get("height"):
        raise MediaError("the clip has no video stream")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    if duration <= 0:
        raise MediaError("the clip has no duration")
    width, height = int(video["width"]), int(video["height"])
    rotation = (video.get("tags") or {}).get("rotate")
    for side in video.get("side_data_list") or []:
        rotation = side.get("rotation", rotation)
    try:
        if abs(int(float(rotation or 0))) % 180 == 90:
            width, height = height, width      # portrait phone video stored as landscape + rotation
    except ValueError:
        pass
    return {"duration_s": duration, "width": width, "height": height,
            "has_audio": any(s.get("codec_type") == "audio" for s in streams)}


def _format_tag(path: Path, key: str) -> str:
    proc = subprocess.run(["ffprobe", "-v", "error", "-show_entries", f"format_tags={key}", "-of", "json", str(path)],
                          capture_output=True, text=True, encoding="utf-8", timeout=PROBE_TIMEOUT_S, check=False)
    tags = (json.loads(proc.stdout or "{}").get("format") or {}).get("tags") or {}
    return next((v for k, v in tags.items() if k.lower() == key), "")


def comment(path: Path) -> str:
    """The comment in a file's metadata ("" if there is none)."""
    return _format_tag(path, "comment")


def title(path: Path) -> str:
    """The title in a file's metadata ("" if there is none)."""
    return _format_tag(path, "title")


# ---------------------------------------------------------------------------
# Audio: per-second loudness
# ---------------------------------------------------------------------------
def _decode_audio(path: Path) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-vn",
           "-ac", "1", "-ar", str(AUDIO_RATE), "-f", "f32le", "pipe:1"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("decoding the audio timed out") from exc
    if proc.returncode != 0:
        raise MediaError(f"ffmpeg could not decode the audio: {proc.stderr.decode(errors='replace').strip()[-200:]}")
    usable = len(proc.stdout) - len(proc.stdout) % 4
    return np.frombuffer(proc.stdout[:usable], dtype="<f4").astype(np.float64)


def audio_per_second(samples: np.ndarray, seconds: int, rate: int = AUDIO_RATE) -> tuple[np.ndarray, np.ndarray]:
    """(loudness dBFS, share of clipped samples) for each second."""
    loud = np.full(seconds, SILENCE_DB)
    clip = np.zeros(seconds)
    for s in range(seconds):
        seg = samples[s * rate:(s + 1) * rate]
        if seg.size == 0:
            continue
        rms = math.sqrt(float(np.mean(seg * seg)))
        loud[s] = max(SILENCE_DB, 20.0 * math.log10(rms)) if rms > 0 else SILENCE_DB
        clip[s] = float(np.mean(np.abs(seg) >= 0.99))
    return loud, clip


# ---------------------------------------------------------------------------
# Video: motion, shake, sharpness, thumbnails (one decode pass at low resolution)
# ---------------------------------------------------------------------------
def _phase_shift(a: np.ndarray, b: np.ndarray, window: np.ndarray) -> float:
    """How far the image moved between two gray frames (pixels), by phase correlation."""
    fa = np.fft.rfft2(a * window)
    fb = np.fft.rfft2(b * window)
    cross = fa * np.conj(fb)
    cross /= np.abs(cross) + 1e-9
    corr = np.fft.irfft2(cross, s=a.shape)
    dy, dx = np.unravel_index(int(np.argmax(corr)), corr.shape)
    h, w = a.shape
    dy = dy - h if dy > h // 2 else dy
    dx = dx - w if dx > w // 2 else dx
    return math.hypot(dx, dy)


def _laplacian_var(gray: np.ndarray) -> float:
    lap = (4 * gray[1:-1, 1:-1] - gray[:-2, 1:-1] - gray[2:, 1:-1] - gray[1:-1, :-2] - gray[1:-1, 2:])
    return float(lap.var())


def _per_second(times: list[float], values: list[float], seconds: int) -> np.ndarray:
    out = np.zeros(seconds)
    if not values:
        return out
    t = np.asarray(times)
    v = np.asarray(values)
    idx = np.minimum(t.astype(int), seconds - 1)
    sums = np.bincount(idx, weights=v, minlength=seconds)
    counts = np.bincount(idx, minlength=seconds)
    filled = counts > 0
    out[filled] = sums[filled] / counts[filled]
    last = float(v[0])
    for s in range(seconds):          # a second without a sample takes the previous value
        if filled[s]:
            last = out[s]
        else:
            out[s] = last
    return out


def _analyze_video(path: Path, info: dict, seconds: int) -> dict:
    duration = info["duration_s"]
    w, h = _fit(info["width"], info["height"], ANALYSIS_LONG_SIDE, upscale=True)
    fps = min(ANALYSIS_FPS, MAX_ANALYSIS_FRAMES / duration)
    thumb_every = max(1, round(fps / THUMB_FPS))
    if duration * fps / thumb_every > MAX_THUMBS:
        thumb_every = max(1, math.ceil(duration * fps / MAX_THUMBS))
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:v:0", "-an",
           "-vf", f"fps={fps:.4f},scale={w}:{h}:flags=area,format=rgb24", "-f", "rawvideo", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    killer = threading.Timer(DECODE_TIMEOUT_S, proc.kill)
    killer.start()
    frame_bytes = w * h * 3
    window = np.outer(np.hanning(h), np.hanning(w)).astype(np.float32)
    luma = np.array([0.299, 0.587, 0.114], dtype=np.float32)
    prev = None
    times, motion, shake, sharp = [], [], [], []
    thumbs, thumb_times = [], []
    i = 0
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            rgb = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
            gray = rgb.astype(np.float32) @ luma
            t = i / fps
            sharp.append(_laplacian_var(gray))
            if prev is not None:
                times.append(t)
                motion.append(float(np.mean(np.abs(gray - prev))) / 255.0)
                shake.append(_phase_shift(prev, gray, window) / max(w, h) * fps)
            if i % thumb_every == 0:
                thumbs.append(rgb[::2, ::2].copy())
                thumb_times.append(t)
            prev = gray
            i += 1
        stderr = proc.stderr.read().decode(errors="replace")
        proc.wait()
    finally:
        killer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if i == 0:
        raise MediaError(f"ffmpeg returned no video frames: {stderr.strip()[-200:]}")
    sharp_times = [k / fps for k in range(len(sharp))]
    return {
        "motion": _per_second(times, motion, seconds),
        "shake": _per_second(times, shake, seconds),
        "sharpness": _per_second(sharp_times, sharp, seconds),
        "thumbs": np.stack(thumbs) if thumbs else np.zeros((0, h // 2, w // 2, 3), dtype=np.uint8),
        "thumb_times": np.asarray(thumb_times, dtype=float),
    }


# ---------------------------------------------------------------------------
# JPEG frames for Claude
# ---------------------------------------------------------------------------
def frame_times(duration_s: float, max_frames: int) -> list[float]:
    """Evenly spaced timestamps (middle of equal slices); about one per second for short clips."""
    n = max(1, min(max_frames, math.ceil(duration_s)))
    return [round((k + 0.5) * duration_s / n, 3) for k in range(n)]


def _grab_frame(path: Path, t: float, out: Path, size: tuple[int, int]) -> bool:
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", f"{t:.3f}", "-i", str(path),
           "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={size[0]}:{size[1]}:flags=bicubic",
           "-q:v", "4", "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:v", "+bitexact", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=FRAME_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0 and out.is_file() and out.stat().st_size > 0


def extract_frames(path: Path, info: dict, frames_dir: Path, max_frames: int) -> list[Frame]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    size = _fit(info["width"], info["height"], JPEG_LONG_SIDE)
    frames: list[Frame] = []
    for t in frame_times(info["duration_s"], max_frames):
        out = frames_dir / f"frame_{len(frames):02d}.jpg"
        # The last frames of a clip can be missing near the very end: step back a little.
        for attempt_t in (t, max(0.0, t - 0.5), 0.0):
            if _grab_frame(path, attempt_t, out, size):
                frames.append(Frame(index=len(frames), t_s=round(attempt_t, 3), path=out,
                                    width=size[0], height=size[1]))
                break
    if not frames:
        raise MediaError("could not extract any frame from the clip")
    return frames


# ---------------------------------------------------------------------------
def extract(path: Path | str, frames_dir: Path | str, *, max_frames: int | None = None) -> MediaSignals:
    """Measure everything Moment Scan needs from one clip."""
    if not ffmpeg_available():
        raise MediaError("ffmpeg/ffprobe is not installed")
    path = Path(path)
    max_frames = max(1, min(max_frames or config.settings.max_frames, config.MAX_FRAMES_LIMIT))
    info = probe(path)
    seconds = max(1, math.ceil(info["duration_s"] - 1e-6))
    video = _analyze_video(path, info, seconds)
    if info["has_audio"]:
        loud, clip = audio_per_second(_decode_audio(path), seconds)
    else:
        loud, clip = np.full(seconds, SILENCE_DB), np.zeros(seconds)
    frames = extract_frames(path, info, Path(frames_dir), max_frames)
    return MediaSignals(
        duration_s=round(info["duration_s"], 3), width=info["width"], height=info["height"],
        has_audio=info["has_audio"], frames=frames, loudness_db=loud, clipping=clip,
        motion=video["motion"], shake=video["shake"], sharpness=video["sharpness"],
        thumbs=video["thumbs"], thumb_times=video["thumb_times"],
    )
