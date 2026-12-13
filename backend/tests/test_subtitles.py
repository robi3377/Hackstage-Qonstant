"""Subtitles: the .srt files of the setlist, and moving their lines onto an edit's timeline."""

import subprocess

import pytest

from app import config, edit_planner, media, studio, subtitles
from app.subtitles import Line, Stretch


def test_every_setlist_song_has_lines_in_step_with_its_sections():
    for song in config.SETLIST:
        lines = subtitles.lines(song["title"])
        assert len(lines) >= 12, song["title"]
        sections = [s for s in config.song_sections() if s["song"] == song["title"]]
        for a, b in zip(lines, lines[1:]):
            assert a.start < a.end <= b.start
        for line in lines:
            assert 0 < len(line.text) <= 42                              # readable on a phone, at most two rows
            at = next(s for s in sections if s["start_s"] <= line.start + song["start_s"] < s["end_s"])
            assert at["kind"] in ("verse", "chorus", "bridge"), (song["title"], line)
            assert line.end + song["start_s"] <= at["end_s"]


def test_lines_move_to_where_they_are_heard(monkeypatch):
    monkeypatch.setattr(subtitles, "lines", lambda song: [Line(10, 14, "one"), Line(15, 19, "two"), Line(50, 55, "three")])
    got = subtitles.for_edit("x", [Stretch(0, 12, 6), Stretch(6, 49, 4)])
    assert got == [Line(0, 2, "one"), Line(3, 6, "two"), Line(7, 10, "three")]
    assert subtitles.for_edit("x", [Stretch(0, 13.6, 1.2)]) == []          # 0.4 s of a line cannot be read


def test_a_written_file_reads_back(tmp_path):
    lines = [Line(0.5, 2.25, "Low orbit love, don't let me land"), Line(3661.001, 3662.0, "Hold me up")]
    assert subtitles.parse(subtitles.write(lines, tmp_path / "a.srt").read_text(encoding="utf-8")) == lines


def test_the_planner_knows_which_part_of_the_song_is_heard():
    clip = studio.StudioClip(id="c", path="c.mp4", start_s=700.0, duration_s=8, zone=None, source="upload", quality=1,
                             energy=[0.5] * 8, cut=(0, 8), has_audio=True)
    from_clips = edit_planner.Plan("Low Orbit Love", {}, [], [("c.mp4", 1.0, 5.0)], "clips", {}, [clip])
    assert from_clips.heard() == [Stretch(0.0, 51.0, 5.0)] and from_clips.clip_ids == ["c"]
    from_track = edit_planner.Plan("Afterglow", {}, [], [("Afterglow.mp3", 62.0, 15.0)], "track", {})
    assert from_track.heard() == [Stretch(0.0, 62.0, 15.0)]


@pytest.mark.skipif(not media.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
def test_burning_in_uses_our_font_also_from_an_awkward_folder(tmp_path):
    folder = tmp_path / "Mira's demo, part [1]"
    folder.mkdir()
    srt = subtitles.write([Line(0, 2, "Round and round")], folder / "edit.srt")
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-v", "verbose", "-f", "lavfi", "-i", "color=c=navy:s=720x1280:d=1",
                           "-filter_complex", f"[0:v]{subtitles.burn_filter(srt)}[v]", "-map", "[v]", "-frames:v", "2",
                           "-f", "null", "-"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr[-400:]
    assert "-> SchibstedGrotesk-SemiBold" in proc.stderr
