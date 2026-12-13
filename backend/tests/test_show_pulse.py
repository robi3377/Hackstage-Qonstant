import pytest
from fastapi.testclient import TestClient

from app import config, db, show_pulse
from app.main import app
from app.show_pulse import PulseClip

SECTION_ENERGY = {"chorus": 0.8, "bridge": 0.6, "verse": 0.3, "intro": 0.25, "outro": 0.2}


def clip(cid, zone, start, energy, source="simulated", sponsors=(), fan_id=1, quality=0.8, audio=()):
    return PulseClip(id=cid, fan_id=fan_id, zone=zone, song=None, start_s=start, duration_s=len(energy),
                     source=source, energy=tuple(energy), sponsors=tuple(sponsors), quality=quality,
                     audio=tuple(audio))


def full_show(skip=(), fans_per_zone=None):
    """One 6-second clip per zone in every section (choruses intense, verses calm), fans taking turns."""
    fans_per_zone = fans_per_zone or {}
    out, turn = [], {z: 0 for z in config.ZONES}
    for sec in config.song_sections():
        for zi, zone in enumerate(config.ZONES):
            if (zone, sec["song"], sec["section"]) in skip:
                continue
            n = fans_per_zone.get(zone, 6)
            fan = 100 * (zi + 1) + turn[zone] % n
            turn[zone] += 1
            out.append(clip(f"{zone}/{sec['song']}/{sec['section']}", zone, sec["start_s"] + 3,
                            [SECTION_ENERGY[sec["kind"]]] * 6, fan_id=fan))
    return out


def test_song_sections_split_every_song_into_named_moments():
    sections = config.song_sections()
    assert len(sections) == len(config.SETLIST) * len(config.SECTION_TEMPLATE)
    for song in config.SETLIST:
        mine = [s for s in sections if s["song"] == song["title"]]
        assert mine[0]["start_s"] == song["start_s"] and mine[-1]["end_s"] == song["end_s"]
        assert all(a["end_s"] == b["start_s"] for a, b in zip(mine, mine[1:]))         # contiguous
    glass = {s["section"]: s for s in sections if s["song"] == "Glass Tide"}
    assert (glass["chorus 1"]["start_s"], glass["chorus 1"]["end_s"]) == (267, 298)
    assert glass["final chorus"]["kind"] == "chorus" and glass["verse 2"]["kind"] == "verse"
    assert config.section_at(280)["section"] == "chorus 1" and config.section_at(5000) is None


def test_energy_coverage_and_peaks_per_second():
    clips = [clip("a", "Front-Left", 10.0, [0.2, 0.4, 0.6, 0.8], audio=[0.5, 0.5, 0.5, 0.5]),
             clip("b", "Stands", 12.0, [1.0, 1.0]),
             clip("c", "Front-Right", 970.0, [0.9] * 6)]
    p = show_pulse.compute(clips)
    s = p["seconds"]
    assert len(s["energy"]) == config.SHOW["duration_s"] == len(s["clips"]) == len(s["audio"])
    assert s["energy"][10] == 0.2 and s["clips"][10] == 1
    assert s["energy"][12] == pytest.approx(0.8) and s["clips"][12] == 2      # (0.6 + 1.0) / 2
    assert s["energy"][500] is None and s["clips"][500] == 0                  # nobody filmed
    assert s["smooth"][12] is not None and s["smooth"][500] is None
    assert s["audio"][11] == pytest.approx(0.5) and s["audio"][970] is None
    assert p["totals"]["clips"] == 3 and p["totals"]["by_source"] == {"simulated": 3}
    times = [pk["t_s"] for pk in p["peaks"]]
    assert times == sorted(times) and all(b - a >= show_pulse.PEAK_SEPARATION_S for a, b in zip(times, times[1:]))
    top = max(p["peaks"], key=lambda pk: pk["energy"])
    assert top["song"] == "Afterglow" and top["zones"] == ["Front-Right"]
    assert top["label"] == "Afterglow chorus 1"                                # 970 s: the encore's first chorus


def test_clip_energy_blends_measured_signals_with_moment_scan():
    scan = {"signals": {"energy": [0.2, 0.2, 0.2, 0.2], "loudness": [0.1, 0.2, 0.3, 0.4]},
            "key_moments": [{"t_s": 0.5, "energy": 1.0, "kind": "peak"}, {"t_s": 3.5, "energy": 0.0, "kind": "calm"}]}
    energy, audio = show_pulse.clip_energy(scan)
    w, v = show_pulse.SIGNAL_WEIGHT, show_pulse.SCAN_WEIGHT
    assert energy[0] == pytest.approx(w * 0.2 + v * 1.0) and energy[3] == pytest.approx(w * 0.2)
    assert energy[1] > energy[2]                                               # interpolated between the moments
    assert audio == (0.1, 0.2, 0.3, 0.4)
    assert show_pulse.clip_energy({"signals": {"energy": [0.4, 0.6]}})[0] == (0.4, 0.6)   # no moments: the signal


def test_a_fully_filmed_show_has_no_gaps_and_the_top_half_is_high_energy():
    p = show_pulse.compute(full_show())
    assert p["gaps"] == []
    high = {m["kind"] for m in p["moments"] if m["high"]}
    assert high == {"chorus", "bridge"} and p["totals"]["high_moments"] == 20
    for m in p["moments"]:
        assert m["start_s"] <= m["focus_start_s"] < m["focus_end_s"] <= m["end_s"]
        assert m["focus_end_s"] - m["focus_start_s"] == min(show_pulse.FOCUS_S, m["end_s"] - m["start_s"])


def test_gaps_are_high_energy_moments_with_little_useful_coverage_ranked():
    blind = {("Back-Left", "Glass Tide", "chorus 1"), ("Stands", "Afterglow", "final chorus"),
             ("Front-Left", "Neon Ferry", "bridge"), ("Back-Right", "Paper Comets", "verse 1")}
    clips = full_show(skip=blind)
    a, b = next((s["start_s"], s["end_s"]) for s in config.song_sections()
                if s["song"] == "Afterglow" and s["section"] == "final chorus")
    clips.append(clip("partial", "Stands", a + 10, [0.8] * 3))                 # 3 s: not enough
    clips.append(clip("blurry", "Back-Left", 270, [0.8] * 10, quality=0.2))    # not useful
    p = show_pulse.compute(clips)
    gaps = {g["key"]: g for g in p["gaps"]}
    assert set(gaps) == {"Back-Left|Glass Tide|chorus 1", "Stands|Afterglow|final chorus",
                         "Front-Left|Neon Ferry|bridge"}                       # the calm verse is not a gap
    glass = gaps["Back-Left|Glass Tide|chorus 1"]
    assert glass["label"] == "Glass Tide chorus 1" and glass["covered_s"] == 0 and glass["deficit"] == 1.0
    assert (glass["start_s"], glass["end_s"]) == (267, 298)
    assert glass["focus_end_s"] - glass["focus_start_s"] == show_pulse.FOCUS_S
    partial = gaps["Stands|Afterglow|final chorus"]
    assert partial["covered_s"] == 3 and partial["deficit"] == 0.25
    assert partial["score"] == pytest.approx(partial["energy"] * 0.25, abs=1e-3)
    ranked = [g["key"] for g in p["gaps"]]
    assert ranked == ["Back-Left|Glass Tide|chorus 1", "Front-Left|Neon Ferry|bridge", "Stands|Afterglow|final chorus"]
    assert [g["rank"] for g in p["gaps"]] == [1, 2, 3]
    cell = next(c for c in p["coverage"] if "Back-Left" in c["zones"] and c["song"] == "Glass Tide")
    assert cell["clips"] - cell["useful_clips"] >= 1                         # the blurry clip counts, but not as coverage


def test_no_clips_means_no_energy_and_no_gaps():
    p = show_pulse.compute([])
    assert p["gaps"] == [] and p["high_energy_threshold"] is None and p["totals"]["clips"] == 0


@pytest.mark.parametrize("fans, expected", [
    ({"Front-Left": 8, "Front-Right": 7, "Back-Left": 5, "Back-Right": 4, "Stands": 5},
     ["Front-Left", "Front-Right", "Back-Left + Back-Right", "Stands"]),           # the seeded demo
    ({"Front-Left": 6, "Front-Right": 6, "Back-Left": 6, "Back-Right": 6, "Stands": 6},
     ["Front-Left", "Front-Right", "Back-Left", "Back-Right", "Stands"]),          # nobody below k
    ({"Front-Left": 9, "Front-Right": 0, "Back-Left": 3, "Back-Right": 1, "Stands": 7},
     ["Front-Left", "Front-Right", "Back-Left + Back-Right + Stands"]),             # 4 fans: one more zone joins
    ({"Front-Left": 2, "Front-Right": 1, "Back-Left": 0, "Back-Right": 0, "Stands": 1}, ["All zones"]),
    ({z: 0 for z in config.ZONES}, list(config.ZONES)),                           # nothing to protect
])
def test_zone_groups_never_show_a_zone_with_fewer_than_k_fans_alone(fans, expected):
    k = config.K_ANONYMITY
    rows = show_pulse.zone_groups(fans, k)
    assert [r["label"] for r in rows] == expected
    assert sorted(z for r in rows for z in r["zones"]) == sorted(config.ZONES)     # every zone exactly once
    for r in rows:
        n = sum(fans[z] for z in r["zones"])
        if r["suppressed"]:
            assert n < k and r["fans"] is None
        elif n:
            assert n >= k and r["fans"] == n                                       # no row with 1..k-1 fans
        if r["merged"]:
            assert len(r["zones"]) >= 2


def test_coverage_counts_useful_clips_and_merges_zones_below_k_fans():
    k = config.K_ANONYMITY
    clips = full_show(fans_per_zone={"Back-Right": k - 1, "Back-Left": k})
    p = show_pulse.compute(clips)
    labels = [g["label"] for g in p["zone_groups"]]
    assert "Back-Right" not in labels and "Back-Left + Back-Right" in labels
    rows = [c for c in p["coverage"] if c["song"] == "Glass Tide"]
    assert len(rows) == len(labels) == 4
    merged = next(c for c in rows if c["merged"])
    assert merged["zones"] == ["Back-Left", "Back-Right"] and merged["useful_clips"] == 16
    single = next(c for c in rows if c["zone"] == "Front-Left")
    assert single["useful_clips"] == 8 and single["clips"] == 8 and not single["energy_hidden"]
    assert 0 < single["covered_share"] < 1 and p["totals"]["merged_zones"] == 2


def test_cell_energy_is_hidden_below_k_fans():
    k = config.K_ANONYMITY
    few = [clip(f"f{i}", "Front-Left", 20.0 + i, [0.5] * 5, fan_id=i) for i in range(k - 1)]
    few += [clip(f"g{i}", "Front-Right", 20.0 + i, [0.5] * 5, fan_id=50 + i) for i in range(k)]
    cells = {(c["zone"], c["song"]): c for c in show_pulse.compute(few)["coverage"]}
    cell = cells[("Front-Left + Front-Right", "Neon Ferry")]           # Front-Left alone has k-1 fans
    assert cell["clips"] == 2 * k - 1 and not cell["energy_hidden"]
    same_fan = [clip(f"s{i}", "Front-Left", 20.0 + i, [0.5] * 5, fan_id=7) for i in range(2 * k)]
    cell = show_pulse.compute(same_fan)["coverage"][0]                  # many clips, one fan: hidden
    assert cell["zone"] == "All zones" and cell["energy_hidden"] and cell["mean_energy"] is None


def test_clips_outside_the_show_do_not_count():
    p = show_pulse.compute([clip("late", "Stands", 5000.0, [0.5] * 5)])
    assert p["totals"]["clips"] == 0 and p["totals"]["outside_show"] == 1
    assert sum(p["seconds"]["clips"]) == 0


def test_covered_seconds_only_counts_the_clip_zone():
    c = clip("x", "Back-Left", 100.0, [0.5] * 8)
    assert show_pulse.covered_seconds(c, "Back-Left", 100, 105) == 5
    assert show_pulse.covered_seconds(c, "Stands", 100, 105) == 0
    assert c.useful and not clip("y", "Back-Left", 100.0, [0.5], quality=0.39).useful


def test_pulse_endpoint_and_version():
    with TestClient(app) as client:
        res = client.get("/api/pulse")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["k_anonymity"] == config.K_ANONYMITY and body["useful_quality"] == show_pulse.USEFUL_QUALITY
        assert len(body["seconds"]["energy"]) == config.SHOW["duration_s"]
        assert len(body["moments"]) == len(config.song_sections())
        assert len(body["coverage"]) == len(body["zone_groups"]) * len(config.SETLIST)
        v1 = client.get("/api/pulse/version").json()["version"]
        assert client.get("/api/pulse/version").json()["version"] == v1      # nothing changed
        now = db.now_iso()
        db.insert("challenges", {"title": "version bump", "status": "draft", "created_at": now, "updated_at": now})
        assert client.get("/api/pulse/version").json()["version"] != v1
