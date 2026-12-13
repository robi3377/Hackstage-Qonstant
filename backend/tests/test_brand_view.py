import pytest
from fastapi.testclient import TestClient

from app import brand_view, config, show_pulse
from app.main import app
from app.show_pulse import PulseClip


def sighting(sponsor, area, position, start, end):
    return {"sponsor": sponsor, "area_pct": area, "position": position,
            "time_ranges": [{"start_s": start, "end_s": end}]}


def clip(cid, zone, start, seconds, sponsors=(), energy=0.5, fan=1):
    return PulseClip(id=cid, fan_id=fan, zone=zone, song=None, start_s=start, duration_s=seconds,
                     source="simulated", energy=tuple([energy] * seconds), sponsors=tuple(sponsors))


def test_exposure_is_seconds_times_size_position_and_peak():
    clips = [clip("a", "Front-Left", 300.0, 10, [sighting("Zentrix Energy", 10.0, "center", 0, 4)], energy=0.5)]
    out = brand_view.compute(clips)
    z = next(s for s in out["sponsors"] if s["sponsor"] == "Zentrix Energy")
    # 4 s x large (1.5) x center (1.0) x (1 + show energy 0.5)
    assert z["seconds"] == 4.0 and z["exposure"] == pytest.approx(4 * 1.5 * 1.0 * 1.5)
    assert z["clips"] == 1 and z["best_song"] == "Glass Tide" and z["share"] == 1.0
    assert {r["song"]: r["seconds"] for r in z["by_song"]}["Glass Tide"] == 4.0
    assert z["by_size"] == {"large": 4.0} and z["by_position"] == {"center": 4.0}
    others = [s for s in out["sponsors"] if s["sponsor"] != "Zentrix Energy"]
    assert all(s["exposure"] == 0 and s["best_song"] is None for s in others)
    assert out["adjusted_for_coverage"] is True
    assert "Raw exposure" in out["note"] and "Adjusted exposure" in out["note"]       # both are explained


def test_partial_seconds_small_logos_and_corners_weigh_less():
    clips = [clip("a", "Stands", 100.0, 6, [sighting("Quilla Water", 1.0, "top-right", 0.5, 2.0)], energy=0.0)]
    q = next(s for s in brand_view.compute(clips)["sponsors"] if s["sponsor"] == "Quilla Water")
    assert q["seconds"] == 1.5
    assert q["exposure"] == pytest.approx(1.5 * 0.5 * 0.6 * 1.0, abs=0.06)   # small x corner x (1 + 0)


def test_the_two_formulas():
    assert brand_view.raw_exposure(4, "large", "center", 0.5) == pytest.approx(9.0)
    assert brand_view.raw_exposure(2, "small", "top-left", 0.0) == pytest.approx(0.6)
    assert brand_view.raw_exposure(1, "medium", "top-center", 1.0) == pytest.approx(1.6)      # a peak counts double
    assert brand_view.adjusted_exposure(9.0, 3) == pytest.approx(3.0)
    assert brand_view.adjusted_exposure(9.0, 0) == 0.0


def test_a_crowded_spot_is_not_worth_more_than_a_quiet_one():
    """The same logo, filmed by 50 fans from Front-Left and by 2 from Stands, at the same moment."""
    logo = [sighting("Zentrix Energy", 4.0, "center", 0, 5)]
    clips = [clip(f"f{i}", "Front-Left", 300.0, 5, logo, fan=i) for i in range(50)]
    clips += [clip(f"s{i}", "Stands", 300.0, 5, logo, fan=100 + i) for i in range(2)]
    z = next(s for s in brand_view.compute(clips)["sponsors"] if s["id"] == "zentrix")
    one = 5 * 1.0 * 1.0 * 1.5
    assert z["exposure"] == pytest.approx(52 * one, abs=0.1)         # raw: every clip adds up
    assert z["adjusted"] == pytest.approx(2 * one, abs=0.1)          # adjusted: one average clip per zone


def test_clips_without_the_logo_dilute_the_adjusted_number_only():
    logo = [sighting("Quilla Water", 4.0, "center", 0, 4)]
    with_logo = [clip("a", "Stands", 300.0, 4, logo)]
    without = [clip(f"b{i}", "Stands", 302.0, 4, fan=i) for i in range(3)]
    other_zone = [clip("c", "Front-Left", 300.0, 4, fan=9)]
    other_moment = [clip("d", "Stands", 700.0, 4, fan=9)]
    q = next(s for s in brand_view.compute(with_logo + without + other_zone + other_moment)["sponsors"] if s["id"] == "quilla")
    raw = 4 * 1.5
    assert q["exposure"] == pytest.approx(raw)
    assert q["adjusted"] == pytest.approx(raw / 4, abs=0.06)         # 4 clips from Stands in that moment


def test_exposure_across_two_moments_is_divided_by_each_moments_clips():
    chorus, verse2 = (next(s for s in config.song_sections() if (s["song"], s["section"]) == ("Glass Tide", n))
                      for n in ("chorus 1", "verse 2"))
    start = chorus["end_s"] - 3
    long = clip("a", "Stands", start, 6, [sighting("Lunora Mobile", 4.0, "center", 0, 6)], energy=0.0)
    extra = clip("b", "Stands", verse2["start_s"] + 10, 4, energy=0.0, fan=2)
    out = next(s for s in brand_view.compute([long, extra])["sponsors"] if s["id"] == "lunora")
    assert out["exposure"] == pytest.approx(6.0)
    assert out["adjusted"] == pytest.approx(3 / 1 + 3 / 2)           # chorus 1 has 1 clip, verse 2 has 2


def test_song_zone_and_timeline_add_up_to_the_totals():
    clips = [clip(f"{z}{i}", z, 60.0 * i + 10 * zi, 8, [sighting("Zentrix Energy", 3.0, "top-left", 1, 7)], fan=10 * zi + i)
             for zi, z in enumerate(config.ZONES) for i in range(6)]
    z = next(s for s in brand_view.compute(clips)["sponsors"] if s["id"] == "zentrix")
    for field in ("seconds", "exposure", "adjusted"):
        assert sum(r[field] for r in z["by_song"]) == pytest.approx(z[field], abs=0.5)
        assert sum(r[field] for r in z["by_zone"]) == pytest.approx(z[field], abs=0.5)
    assert sum(z["timeline"]) == pytest.approx(z["adjusted"], abs=0.5)
    assert len(z["timeline"]) == config.SHOW["duration_s"] / brand_view.TIMELINE_BIN_S


def test_zones_with_fewer_than_k_clips_are_hidden_and_merged():
    k = config.K_ANONYMITY
    logo = [sighting("Lunora Mobile", 4.0, "top-center", 0, 5)]
    many = [clip(f"m{i}", "Front-Right", 400.0 + i * 10, 5, logo, fan=i) for i in range(k)]
    few = [clip(f"f{i}", "Back-Left", 450.0 + i * 10, 5, logo, fan=20 + i) for i in range(2)]
    crowd = [clip(f"c{i}", "Back-Left", 700.0 + i * 10, 5, fan=20 + i) for i in range(k)]     # enough fans there
    lunora = next(s for s in brand_view.compute(many + few + crowd)["sponsors"] if s["sponsor"] == "Lunora Mobile")
    zones = {z["zone"]: z for z in lunora["by_zone"]}
    assert zones["Front-Right"]["clips"] == k and not zones["Front-Right"]["hidden"]
    assert zones["Back-Left"]["hidden"] and zones["Back-Left"]["exposure"] is None and zones["Back-Left"]["adjusted"] is None
    assert lunora["hidden_zones"]["clips"] == 2 and lunora["hidden_zones"]["seconds"] == 10.0
    assert zones["Stands"]["clips"] == 0 and not zones["Stands"]["hidden"]     # nothing to hide
    assert lunora["clips"] == k + 2


def test_zones_with_fewer_than_k_fans_are_hidden_with_a_partner_zone():
    logo = [sighting("Lunora Mobile", 4.0, "top-center", 0, 5)]
    clips = [clip(f"{z}{i}", z, 100.0 + i * 20, 5, logo, fan=100 * zi + i % n)
             for zi, (z, n) in enumerate({"Front-Left": 8, "Front-Right": 7, "Back-Left": 6, "Back-Right": 4}.items())
             for i in range(12)]
    out = next(s for s in brand_view.compute(clips)["sponsors"] if s["id"] == "lunora")
    hidden = {z["zone"] for z in out["by_zone"] if z["hidden"]}
    assert hidden == {"Back-Left", "Back-Right"}              # the partner too, or subtracting would reveal the other
    assert out["hidden_zones"]["clips"] == 24


def test_placement_suggestions_name_well_filmed_moments_without_the_logo():
    logo = [sighting("Zentrix Energy", 9.0, "center", 0, 6)]
    clips = []
    for i, sec in enumerate(config.song_sections()):
        energy = 0.9 if sec["kind"] == "chorus" else 0.2
        for zi, zone in enumerate(config.ZONES):
            missing = zone == "Stands" and sec["song"] == "Afterglow"
            clips.append(clip(f"{zone}{i}", zone, sec["start_s"] + 1, 6, () if missing else logo, energy=energy,
                              fan=100 * zi + i % 6))
    out = next(s for s in brand_view.compute(clips)["sponsors"] if s["id"] == "zentrix")["suggestions"]
    assert [(g["zone"], g["song"]) for g in out] == [("Stands", "Afterglow")]
    g = out[0]
    assert {"chorus 1", "chorus 2", "final chorus"} <= set(g["sections"])
    assert g["clips"] == len(g["sections"])                             # one clip per section in this show
    energies = {(m["song"], m["section"]): m["energy"] for m in show_pulse.compute(clips)["moments"]}
    assert g["gain"] == pytest.approx(sum(6 * 1.5 * (1 + energies[("Afterglow", x)]) for x in g["sections"]), abs=0.1)
    assert g["sentence"].startswith(f"{g['clips']} clips from Stands filmed the intense parts of Afterglow")
    assert "Zentrix" in g["sentence"] and "adjusted points" in g["sentence"]


def test_suggestions_never_count_the_clips_of_a_zone_under_k_fans(seeded_template, tmp_path):
    from conftest import seeded_copy
    with seeded_copy(seeded_template, tmp_path):
        pulse = show_pulse.compute()
        private = {z for g in pulse["zone_groups"] if g["merged"] for z in g["zones"]}
        assert "Back-Right" in private                                   # 4 simulated fans
        out = brand_view.compute()
        assert all(s["suggestions"] for s in out["sponsors"])
        for g in (g for s in out["sponsors"] for g in s["suggestions"]):
            assert (g["clips"] is None) == (g["zone"] in private)
            assert g["sentence"][0].isdigit() == (g["zone"] not in private)


def test_thumbnails_come_only_from_licensable_clips(tmp_path, monkeypatch):
    """The Clip Passport mentions sponsors only under "Artist may license"."""
    from app import db
    from conftest import isolated_data
    with isolated_data(tmp_path):
        now = db.now_iso()
        scan = {"signals": {"energy": [0.5] * 6, "loudness": [0.5] * 6}, "frames": [{"index": 0, "t_s": 1.0}, {"index": 1, "t_s": 4.0}],
                "faces": {"foreground_faces": False}, "quality": {"overall": 0.8},
                "sponsors": [sighting("Zentrix Energy", 9.0, "center", 3, 6)]}
        for cid, licensable, faces in (("ok", 1, False), ("artist-only", 0, False), ("face", 1, True)):
            record = {**scan, "faces": {"foreground_faces": faces}}
            db.insert("clips", {"id": cid, "source": "upload", "status": "available", "zone": "Stands", "show_offset_s": 300.0,
                                "duration_s": 6.0, "file_path": f"uploads/{cid}.mp4", "song": "Glass Tide", "scan_json": db.dumps(record),
                                "quality_score": 0.8, "created_at": now, "updated_at": now})
            db.insert("passports", {"clip_id": cid, "consent_sponsor_reporting": 1, "consent_artist_use": 1, "licensable": licensable,
                                    "age_group": "adult", "created_at": now, "updated_at": now})
            folder = config.settings.frames_dir / cid
            folder.mkdir(parents=True)
            for i in range(2):
                (folder / f"frame_{i:02d}.jpg").write_bytes(b"\xff\xd8frame" + bytes([i]))
        with TestClient(app) as client:
            z = client.get("/api/brand").json()["sponsors"][0]
            assert z["clips"] == 3 and [c["clip_id"] for c in z["top_clips"]] == ["ok"]
            res = client.get(z["top_clips"][0]["thumb_url"])
            assert res.status_code == 200 and res.headers["content-type"] == "image/jpeg"
            assert res.content.endswith(bytes([1]))                       # the frame while the logo is in view
            assert client.get("/api/brand/clips/artist-only/thumb?sponsor=zentrix").status_code == 404
            assert client.get("/api/brand/clips/face/thumb?sponsor=zentrix").status_code == 404
            assert client.get("/api/brand/clips/ok/thumb?sponsor=quilla").status_code == 404       # not in that clip


def test_size_is_derived_from_area_when_missing():
    assert brand_view.size_of({"area_pct": 1.0}) == "small"
    assert brand_view.size_of({"area_pct": 5.0}) == "medium"
    assert brand_view.size_of({"area_pct": 9.0, "size": "small"}) == "small"


def test_brand_endpoint():
    with TestClient(app) as client:
        res = client.get("/api/brand")
    assert res.status_code == 200, res.text
    body = res.json()
    assert [s["sponsor"] for s in body["sponsors"]] == [s["name"] for s in config.SPONSORS]
    assert body["k_anonymity"] == config.K_ANONYMITY
    assert all(len(s["by_zone"]) == len(config.ZONES) for s in body["sponsors"])
    assert [s["id"] for s in body["sponsors"]] == [s["id"] for s in config.SPONSORS]


def test_report_page_is_served_in_paper_colors():
    with TestClient(app) as client:
        html = client.get("/app/report.html?sponsor=zentrix").text
    assert 'data-theme="paper"' in html and "js/report.js" in html and "How this was measured" in html


def test_pulse_and_brand_share_the_clip_loader():
    assert brand_view.compute(show_pulse.load_clips())["clips_counted"] == len(show_pulse.load_clips())
