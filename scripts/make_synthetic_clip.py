#!/usr/bin/env python3
"""Generate a short vertical synthetic "concert" clip with ffmpeg.

The clip contains: colored stage lights sweeping over a dark stage, a moving
shape, a crowd silhouette, a colored sponsor banner with the sponsor's name,
a slight hand-held camera shake, the visible "AI-generated - Afterglow" label,
and a generated pulsing tone as audio. Nothing in it is real: no people,
faces, music or brands. The label is also written to the file's metadata.

Used by the tests and the seed. Import `make_clip()` or run it from the CLI:

    python scripts/make_synthetic_clip.py --out data/synthetic/test.mp4 \
        --duration 6 --sponsor "Lunora Mobile" --seed 3
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

AI_LABEL = "AI-generated - Afterglow"
ROOT_DIR = Path(__file__).resolve().parents[1]

# Keep in sync with backend/app/config.py (fictional sponsors).
SPONSOR_COLORS = {
    "Zentrix Energy": "#ff5a1f",
    "Lunora Mobile": "#6c5cff",
    "Quilla Water": "#00b3a4",
}

LIGHT_COLORS = [
    (255, 40, 180),   # magenta
    (40, 200, 255),   # cyan
    (255, 170, 40),   # amber
    (150, 80, 255),   # violet
    (60, 255, 140),   # green
    (255, 80, 60),    # red
]

FONT_CANDIDATES = [
    # Windows
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arial.ttf",
    # Linux
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


class SyntheticClipError(RuntimeError):
    """ffmpeg is missing or failed to produce the clip."""


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def find_font() -> str | None:
    override = os.environ.get("AFTERGLOW_FONT")
    if override and Path(override).is_file():
        return override
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


@lru_cache(maxsize=1)
def _video_encoder() -> str:
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, check=False
    ).stdout
    return "libx264" if re.search(r"\blibx264\b", out) else "mpeg4"


def _even(value: float) -> int:
    n = int(round(value))
    return max(2, n - (n % 2))


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = color.strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ValueError(f"color must look like #rrggbb, got {color!r}")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _safe_text(text: str) -> str:
    """Keep characters that need no escaping inside a quoted drawtext value."""
    cleaned = re.sub(r"[^A-Za-z0-9 .,&+!?-]", "", text).strip()
    return cleaned or "Sponsor"


def _filter_path(path: str) -> str:
    """Escape a file path for use inside a quoted filter option value."""
    return path.replace("\\", "/").replace(":", "\\:")


def _utc_creation_time(filmed_at: str) -> str:
    moment = datetime.fromisoformat(filmed_at)
    if moment.tzinfo is None:
        raise ValueError("filmed_at must include a timezone offset, e.g. 2026-12-10T20:05:00+02:00")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def _f(x: float) -> str:
    return f"{x:.4f}"


def build_filtergraph(*, duration: float, width: int, height: int, fps: int, sponsor: str,
                      sponsor_color: str, seed: int, tone_hz: float, bpm: float,
                      font: str | None, with_text: bool) -> tuple[str, dict]:
    """Return (filter_complex string, layout info) for one synthetic clip."""
    rng = random.Random(seed)
    W, H = _even(width), _even(height)
    margin = _even(max(8, W * 0.04))                 # extra canvas for camera shake
    CW, CH = W + 2 * margin, H + 2 * margin          # canvas before the crop
    LW, LH = _even(max(16, CW / 8)), _even(max(16, CH / 8))  # low-res light layer

    # --- Stage lights (low-res geq, scaled up: lights are smooth anyway) ----
    colors = rng.sample(LIGHT_COLORS, 3)
    base = (18, 10, 36)
    spots = []
    for i in range(3):
        a = 0.2 + 0.3 * i + rng.uniform(-0.05, 0.05)
        b = rng.uniform(0.15, 0.3)
        s = rng.uniform(0.6, 1.6)
        p = rng.uniform(0, 2 * math.pi)
        f = rng.uniform(2.0, 5.0)
        q = rng.uniform(0, 2 * math.pi)
        spots.append(
            f"exp(-pow(X-W*({_f(a)}+{_f(b)}*sin(T*{_f(s)}+{_f(p)})),2)"
            f"/(2*pow(W*(0.04+0.22*Y/H),2)))*(0.65+0.35*sin(T*{_f(f)}+{_f(q)}))"
        )
    sway = rng.uniform(1.5, 3.0)
    crowd = (
        f"if(gt(Y,H*(0.83+0.03*abs(sin(X/W*{_f(math.pi * 18)}))+0.012*sin(T*{_f(sway)}+X/W*6))),0.10,1)"
    )
    channel_exprs = []
    for c in range(3):
        mix = "+".join(f"{colors[i][c]}*ld({i})" for i in range(3))
        channel_exprs.append(
            f"st(0,{spots[0]});st(1,{spots[1]});st(2,{spots[2]});st(3,{crowd});"
            f"clip(({base[c]}+{mix})*ld(3),0,255)"
        )
    lights = (
        f"nullsrc=s={LW}x{LH}:r={fps}:d={_f(duration)},"
        f"geq=r='{channel_exprs[0]}':g='{channel_exprs[1]}':b='{channel_exprs[2]}',"
        f"scale={CW}:{CH}:flags=bicubic,format=yuv420p[bg]"
    )

    # --- Moving shape ------------------------------------------------------
    S = _even(W * 0.12)
    shape = (
        f"color=c=white:s={S}x{S}:r={fps}:d={_f(duration)},format=rgba,"
        f"geq=r=255:g=236:b=200:a='255*lte(hypot(X-W/2,Y-H/2),W/2-1)'[shape]"
    )
    ox = (f"(main_w-overlay_w)/2+main_w*{_f(rng.uniform(0.22, 0.32))}"
          f"*sin(t*{_f(rng.uniform(1.2, 2.4))}+{_f(rng.uniform(0, 6.28))})")
    oy = (f"main_h*{_f(rng.uniform(0.30, 0.40))}+main_h*{_f(rng.uniform(0.04, 0.08))}"
          f"*cos(t*{_f(rng.uniform(1.5, 3.0))}+{_f(rng.uniform(0, 6.28))})")

    # --- Sponsor banner ----------------------------------------------------
    bw = _even(CW * rng.uniform(0.55, 0.75))
    bh = _even(bw * 0.18)
    bx = _even((CW - bw) / 2 + CW * rng.uniform(-0.08, 0.08))
    by = _even(CH * rng.uniform(0.58, 0.66))
    hex_color = sponsor_color.lstrip("#").lower()
    text = _safe_text(sponsor)
    font_opt = f"fontfile='{_filter_path(font)}':" if font else ""
    fs = max(10, int(min(bh * 0.5, 0.9 * bw / (0.6 * max(len(text), 1)))))

    # --- Hand-held camera shake (crop moves inside the margin) ------------
    jx = (f"{margin}*(1+0.6*sin(t*{_f(rng.uniform(0.6, 1.2))}+{_f(rng.uniform(0, 6.28))})"
          f"+0.25*sin(t*{_f(rng.uniform(6, 9))}))")
    jy = (f"{margin}*(1+0.6*sin(t*{_f(rng.uniform(0.6, 1.2))}+{_f(rng.uniform(0, 6.28))})"
          f"+0.25*sin(t*{_f(rng.uniform(6, 9))}))")

    chain = [
        f"[bg][shape]overlay=x='{ox}':y='{oy}':shortest=1",
        f"drawbox=x={bx}:y={by}:w={bw}:h={bh}:color=0x{hex_color}@1.0:t=fill",
    ]
    if with_text:
        chain.append(
            f"drawtext={font_opt}text='{text}':fontcolor=white:fontsize={fs}:"
            f"x={bx}+({bw}-text_w)/2:y={by}+({bh}-text_h)/2:expansion=none"
        )
    chain.append(f"crop=w={W}:h={H}:x='{jx}':y='{jy}'")
    if with_text:
        label_fs = max(10, int(H * 0.022))
        chain.append(
            f"drawtext={font_opt}text='{AI_LABEL}':fontcolor=white@0.92:fontsize={label_fs}:"
            f"box=1:boxcolor=black@0.5:boxborderw={max(4, label_fs // 2)}:"
            f"x={int(W * 0.04)}:y={int(H * 0.03)}:expansion=none"
        )
    chain.append("format=yuv420p[v]")

    # --- Audio: generated tone with a beat envelope and a slow crescendo ---
    audio_expr = (
        f"(0.30*sin(2*PI*{_f(tone_hz)}*t)+0.12*sin(2*PI*{_f(tone_hz * 1.5)}*t)"
        f"+0.06*sin(2*PI*{_f(tone_hz * 2)}*t))"
        f"*(0.25+0.75*pow(abs(sin(PI*t*{_f(bpm)}/60)),3))"
        f"*(0.55+0.45*t/{_f(duration)})"
    )
    audio = f"aevalsrc=exprs='{audio_expr}':s=44100:d={_f(duration)}[a]"

    graph = ";".join([lights, shape, ",".join(chain), audio])
    layout = {
        # Banner box in output coordinates when the camera is centered.
        "banner": {"x": bx - margin, "y": by - margin, "w": bw, "h": bh},
        "light_colors": [list(c) for c in colors],
    }
    return graph, layout


def make_clip(out_path: str | Path, *, duration: float = 6.0, width: int = 720, height: int = 1280,
              fps: int = 30, sponsor: str = "Zentrix Energy", sponsor_color: str | None = None,
              seed: int = 0, tone_hz: float | None = None, bpm: float | None = None,
              filmed_at: str | None = None, timeout: float = 180.0) -> dict:
    """Render a synthetic vertical clip to `out_path` and return a description of it."""
    if not ffmpeg_available():
        raise SyntheticClipError("ffmpeg/ffprobe not found on PATH")
    if duration <= 0 or duration > 120:
        raise ValueError("duration must be between 0 and 120 seconds")
    if width < 64 or height < 64:
        raise ValueError("width and height must be at least 64 pixels")

    color = sponsor_color or SPONSOR_COLORS.get(sponsor, "#ff5a1f")
    _hex_to_rgb(color)  # validate
    rng = random.Random(seed * 7919 + 17)
    tone_hz = tone_hz or rng.choice([196.0, 220.0, 246.94, 261.63, 293.66])
    bpm = bpm or rng.choice([96, 104, 112, 120, 128])

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    font = find_font()
    encoder = _video_encoder()

    metadata = {
        "title": "Afterglow synthetic test clip",
        "comment": (f"{AI_LABEL}; synthetic clip generated with ffmpeg "
                    f"(no real people, music or brands); banner: {sponsor}; seed={seed}"),
    }
    if filmed_at:
        metadata["creation_time"] = _utc_creation_time(filmed_at)

    def run(with_text: bool) -> tuple[subprocess.CompletedProcess, dict]:
        graph, layout = build_filtergraph(
            duration=duration, width=width, height=height, fps=fps, sponsor=sponsor,
            sponsor_color=color, seed=seed, tone_hz=tone_hz, bpm=bpm, font=font, with_text=with_text,
        )
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
               "-t", _f(duration), "-r", str(fps), "-c:v", encoder]
        cmd += ["-preset", "veryfast", "-crf", "26"] if encoder == "libx264" else ["-q:v", "5"]
        cmd += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"]
        for key, value in metadata.items():
            cmd += ["-metadata", f"{key}={value}"]
        cmd.append(str(out))
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False), layout

    proc, layout = run(with_text=True)
    text_rendered = proc.returncode == 0
    if proc.returncode != 0:
        # Most likely no usable font for drawtext: retry without text.
        first_error = proc.stderr.strip()
        proc, layout = run(with_text=False)
        if proc.returncode != 0:
            raise SyntheticClipError(f"ffmpeg failed: {proc.stderr.strip() or first_error}")
        print(f"warning: rendered without text (drawtext failed: {first_error[:300]})", file=sys.stderr)

    return {
        "path": str(out),
        "duration_s": duration,
        "width": _even(width),
        "height": _even(height),
        "fps": fps,
        "sponsor": sponsor,
        "sponsor_color": color,
        "seed": seed,
        "tone_hz": tone_hz,
        "bpm": bpm,
        "filmed_at": filmed_at,
        "encoder": encoder,
        "text_rendered": text_rendered,
        "label": AI_LABEL,
        **layout,
    }


def probe(path: str | Path) -> dict:
    """Basic ffprobe facts about a video file."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration:format_tags=title,comment,creation_time:stream=codec_type,width,height",
           "-of", "json", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SyntheticClipError(f"ffprobe failed: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    fmt = data.get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    return {
        "duration_s": float(fmt.get("duration", 0.0)),
        "width": video.get("width"),
        "height": video.get("height"),
        "has_video": bool(video),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "tags": tags,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a vertical synthetic concert clip with ffmpeg.")
    parser.add_argument("--out", help="output .mp4 path (default: data/synthetic/clip-seed<N>.mp4)")
    parser.add_argument("--duration", type=float, default=6.0, help="seconds (default 6)")
    parser.add_argument("--width", type=int, default=720)
    parser.add_argument("--height", type=int, default=1280)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--sponsor", default="Zentrix Energy", help="name shown on the banner")
    parser.add_argument("--color", help="banner color #rrggbb (default: the sponsor's color)")
    parser.add_argument("--seed", type=int, default=0, help="varies lights, motion, banner and tone")
    parser.add_argument("--tone", type=float, help="tone frequency in Hz")
    parser.add_argument("--bpm", type=float, help="beat pulses per minute in the audio")
    parser.add_argument("--filmed-at", help="ISO time with offset, stored as creation_time")
    parser.add_argument("--json", action="store_true", help="print the clip description as JSON")
    args = parser.parse_args(argv)

    out = args.out or str(ROOT_DIR / "data" / "synthetic" / f"clip-seed{args.seed}.mp4")
    try:
        info = make_clip(out, duration=args.duration, width=args.width, height=args.height, fps=args.fps,
                         sponsor=args.sponsor, sponsor_color=args.color, seed=args.seed,
                         tone_hz=args.tone, bpm=args.bpm, filmed_at=args.filmed_at)
    except (SyntheticClipError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(f"{info['path']}  ({info['width']}x{info['height']}, {info['duration_s']}s, "
              f"banner: {info['sponsor']}, text: {'yes' if info['text_rendered'] else 'no'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
