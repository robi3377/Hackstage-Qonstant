from pathlib import Path

from app import config


def test_setlist_is_contiguous_and_covers_the_show():
    assert config.SETLIST[0]["start_s"] == 0
    for prev, nxt in zip(config.SETLIST, config.SETLIST[1:]):
        assert prev["end_s"] == nxt["start_s"]
    assert config.SETLIST[-1]["end_s"] == config.SHOW["duration_s"] == 1140
    assert all(song["label_catalog"] for song in config.SETLIST)
    assert config.SETLIST[-1]["encore"] is True


def test_song_at_uses_show_offset():
    assert config.song_at(0)["title"] == "Neon Ferry"
    assert config.song_at(209.9)["title"] == "Neon Ferry"
    assert config.song_at(210)["title"] == "Glass Tide"
    assert config.song_at(1000)["title"] == "Afterglow"
    assert config.song_at(-5) is None
    assert config.song_at(1140) is None


def test_show_offset_handles_timezones():
    assert config.show_offset_s("2026-12-10T20:05:00+02:00") == 300
    assert config.show_offset_s("2026-12-10T18:05:00+00:00") == 300


def test_tickets():
    assert config.DEMO_TICKETS == ["AG-DEMO-0001", "AG-DEMO-0002"]
    sim = config.simulated_ticket_codes()
    assert len(sim) == 30 and len(set(sim)) == 30
    assert sim[0] == "AG-SIM-0001" and sim[-1] == "AG-SIM-0030"


def test_settings_defaults_and_validation(tmp_path):
    s = config.load_settings({})
    assert s.scan_mode == "mock"
    assert s.model == "claude-opus-5-5"
    assert s.max_frames == 12
    assert s.anthropic_api_key is None and s.has_api_key is False
    assert s.data_dir == config.DEFAULT_DATA_DIR

    s = config.load_settings({"AFTERGLOW_SCAN_MODE": "CLAUDE", "AFTERGLOW_MAX_FRAMES": "40",
                              "AFTERGLOW_MODEL": "claude-sonnet-5-5", "ANTHROPIC_API_KEY": " sk-x ",
                              "AFTERGLOW_DATA_DIR": str(tmp_path)})
    assert s.scan_mode == "claude"
    assert s.max_frames == 12            # never more than 12 frames
    assert s.model == "claude-sonnet-5-5"
    assert s.anthropic_api_key == "sk-x"
    assert s.db_path == tmp_path / "afterglow.db"

    s = config.load_settings({"AFTERGLOW_SCAN_MODE": "bogus", "AFTERGLOW_MAX_FRAMES": "abc"})
    assert s.scan_mode == "mock" and s.max_frames == 12


def test_scan_effort_and_timeout_settings():
    s = config.load_settings({})
    assert s.scan_effort == "low" and s.scan_timeout_s == 35.0
    s = config.load_settings({"AFTERGLOW_SCAN_EFFORT": " High ", "AFTERGLOW_SCAN_TIMEOUT_S": "20"})
    assert s.scan_effort == "high" and s.scan_timeout_s == 20.0
    s = config.load_settings({"AFTERGLOW_SCAN_EFFORT": "extreme", "AFTERGLOW_SCAN_TIMEOUT_S": "soon"})
    assert s.scan_effort == "low" and s.scan_timeout_s == 35.0
    assert config.load_settings({"AFTERGLOW_SCAN_TIMEOUT_S": "1"}).scan_timeout_s == 5.0
    assert config.load_settings({"AFTERGLOW_SCAN_TIMEOUT_S": "999"}).scan_timeout_s == 120.0
    # Retries and the time budget keep the fan's wait within about a minute.
    assert config.SCAN_RETRIES == 2 and config.SCAN_BUDGET_S <= 55


def test_ensure_dirs_creates_data_folders(tmp_path):
    s = config.load_settings({"AFTERGLOW_DATA_DIR": str(tmp_path / "data")})
    config.ensure_dirs(s)
    for sub in ("uploads", "chunks", "frames", "renders"):
        assert (Path(s.data_dir) / sub).is_dir()
