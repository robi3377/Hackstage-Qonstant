#!/usr/bin/env python3
"""Draw the Afterglow app icons (PWA manifest, Apple touch icon) as PNG files.

A flat coral disc (the one accent color) setting into horizontal bands, on the
warm near-black app background: no gradient, no glow (see "## Design" in
CLAUDE.md). Drawn with NumPy and written with zlib (no image library needed).
The disc stays inside the central 80% so the same image also works as a
maskable icon.

    python scripts/make_icons.py          -> frontend/icons/*.png
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT_DIR / "frontend" / "icons"
SIZES = {"icon-192.png": 192, "icon-512.png": 512, "apple-touch-icon.png": 180}

BG = np.array([20, 17, 18], dtype=float)          # --bg #141112
ACCENT = np.array([255, 107, 87], dtype=float)    # --accent #ff6b57


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - edge0) / (edge1 - edge0), 0.0, 1.0)
    return t * t * (3 - 2 * t)


def draw(size: int) -> np.ndarray:
    """RGB uint8 image of the icon at `size` x `size`."""
    px = 1.0 / size
    y, x = np.mgrid[0:size, 0:size].astype(float)
    x, y = (x + 0.5) / size, (y + 0.5) / size
    r = 0.30
    cx, cy = 0.5, 0.47
    d = np.hypot(x - cx, y - cy)

    disc = 1.0 - _smoothstep(r - px, r + px, d)       # anti-aliased edge only
    # Horizontal gaps in the lower half, getting thicker towards the bottom.
    rel = (y - cy) / r
    band_pos = (rel * 5.0) % 1.0
    gap_width = np.clip((rel - 0.05) * 0.45, 0, 0.42)
    in_gap = (rel > 0.05) & (band_pos < gap_width)
    disc = disc * np.where(in_gap, 0.0, 1.0)

    img = BG + (ACCENT - BG) * disc[..., None]
    return np.clip(img + 0.5, 0, 255).astype(np.uint8)


def write_png(path: Path, rgb: np.ndarray) -> None:
    h, w, _ = rgb.shape
    raw = b"".join(b"\x00" + rgb[row].tobytes() for row in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    path.write_bytes(png)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, size in SIZES.items():
        write_png(OUT_DIR / name, draw(size))
        print(f"{OUT_DIR / name} ({size}x{size})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
