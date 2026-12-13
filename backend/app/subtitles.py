"""Subtitles: the invented lyrics of each setlist song (assets/subtitles/*.srt), moved onto an edit's timeline.

The .srt files count from the start of the song. An edit plays one or more stretches of it, so each line is cut to
the part that is heard and moved to where it is heard. ffmpeg's subtitles filter burns the result in: Schibsted
Grotesk, white with a thin dark outline, no box.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import config, media

MIN_LINE_S = 0.6            # a shorter remainder of a line cannot be read: leave it out
FONT_NAME = "Schibsted Grotesk SemiBold"
# libass measures .srt styles on a 288-unit-high screen: these are pixels on a 1280 px high edit.
_UNIT = 288 / 1280
FONT_PX, OUTLINE_PX, BOTTOM_PX, SIDE_PX = 54, 3, 300, 70

_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{3})")


@dataclass(frozen=True)
class Line:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class Stretch:
    """`seconds` of the song from `song_s` on, heard at `edit_s` in the edit."""
    edit_s: float
    song_s: float
    seconds: float


def path_for(song: str) -> Path:
    return config.SUBTITLES_DIR / f"{song.lower().replace(' ', '-')}.srt"


def parse(text: str) -> list[Line]:
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "").strip()):
        rows = block.split("\n")
        at = next((i for i, row in enumerate(rows) if _TIME.search(row)), None)
        if at is None:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(x) for x in _TIME.search(rows[at]).groups())
        out.append(Line(h1 * 3600 + m1 * 60 + s1 + ms1 / 1000, h2 * 3600 + m2 * 60 + s2 + ms2 / 1000,
                        "\n".join(rows[at + 1:]).strip()))
    return out


def lines(song: str) -> list[Line]:
    path = path_for(song)
    return parse(path.read_text(encoding="utf-8")) if path.is_file() else []


def for_edit(song: str, stretches: list[Stretch]) -> list[Line]:
    """The lines heard in the edit, on the edit's own timeline."""
    out = []
    for p in stretches:
        for line in lines(song):
            a, b = max(line.start, p.song_s), min(line.end, p.song_s + p.seconds)
            if b - a >= MIN_LINE_S:
                out.append(Line(a - p.song_s + p.edit_s, b - p.song_s + p.edit_s, line.text))
    return sorted(out, key=lambda x: x.start)


def _clock(t: float) -> str:
    ms = round(t * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def write(items: list[Line], path: Path) -> Path:
    path.write_text("\n".join(f"{i}\n{_clock(x.start)} --> {_clock(x.end)}\n{x.text}\n" for i, x in enumerate(items, 1)),
                    encoding="utf-8", newline="\n")
    return path


def burn_filter(srt: Path) -> str:
    """The ffmpeg filter that draws an .srt file on a vertical edit."""
    style = (f"Fontname={FONT_NAME},FontSize={FONT_PX * _UNIT:.2f},PrimaryColour=&H00FFFFFF,OutlineColour=&H00121114,"
             f"BorderStyle=1,Outline={OUTLINE_PX * _UNIT:.2f},Shadow=0,Alignment=2,MarginV={BOTTOM_PX * _UNIT:.0f},"
             f"MarginL={SIDE_PX * _UNIT:.0f},MarginR={SIDE_PX * _UNIT:.0f}")
    return (f"subtitles=filename='{media.filter_path(srt)}':fontsdir='{media.filter_path(config.FONTS_DIR)}'"
            f":force_style='{style}'")
