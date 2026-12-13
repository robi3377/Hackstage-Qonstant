import pytest
from fastapi.testclient import TestClient

from app import db, passport
from app.main import app

CATALOG_SONG = "Glass Tide"


def decide(level, age_group, parent=False, song=CATALOG_SONG):
    return passport.evaluate(consent_level=level, age_group=age_group, parent_consent=parent, song=song)


def allowed(decision):
    return {name for name, use in decision.uses.items() if use.allowed}


# --- Age from birth year (show day 2026-12-10, counted conservatively) -------
@pytest.mark.parametrize("birth_year, group", [
    (2026, "under16"),
    (2011, "under16"),
    (2010, "under16"),   # turns 16 in 2026, but may still be 15 on show day
    (2009, "16to17"),
    (2008, "16to17"),    # may still be 17 on show day
    (2007, "adult"),
    (1960, "adult"),
])
def test_age_group_from_birth_year(birth_year, group):
    assert passport.age_group_for_birth_year(birth_year) == group


# --- Under 16 ----------------------------------------------------------------
@pytest.mark.parametrize("level", passport.CONSENT_LEVELS)
def test_under_16_without_parent_is_held(level):
    d = decide(level, "under16", parent=False)
    assert allowed(d) == set()
    assert d.licensable is False
    assert all("parent" in use.reason for use in d.uses.values())
    assert d.parent_consent_simulated is True


def test_under_16_with_parent_private():
    d = decide("private", "under16", parent=True)
    assert allowed(d) == {"personal_highlight", "anonymous_stats"}
    assert "under 18" in d.uses["licensing"].reason


def test_under_16_with_parent_artist_use():
    d = decide("artist_use", "under16", parent=True)
    assert allowed(d) == {"personal_highlight", "anonymous_stats", "artist_edits"}
    assert "parent" in d.uses["artist_edits"].reason
    assert d.licensable is False


def test_under_16_is_never_licensed_even_if_asked():
    d = decide("artist_license", "under16", parent=True)
    assert d.licensable is False and "under 18" in d.uses["licensing"].reason


# --- 16 and 17 -----------------------------------------------------------------
def test_16_to_17_artist_use_without_parent():
    d = decide("artist_use", "16to17", parent=False)
    assert allowed(d) == {"personal_highlight", "anonymous_stats", "artist_edits"}


def test_16_to_17_is_never_licensed():
    d = decide("artist_license", "16to17")
    assert d.licensable is False
    assert "under 18" in d.uses["licensing"].reason
    assert "Not licensable" in d.summary


# --- Adults ------------------------------------------------------------------
def test_adult_license_with_catalog_song_is_licensable():
    d = decide("artist_license", "adult")
    assert allowed(d) == set(passport.USES)
    assert d.licensable is True and d.music_rights == "label_catalog"


def test_adult_private():
    d = decide("private", "adult")
    assert allowed(d) == {"personal_highlight", "anonymous_stats"}
    assert d.uses["artist_edits"].reason == "You chose Private."


def test_adult_artist_use_is_not_licensable():
    d = decide("artist_use", "adult")
    assert "artist_edits" in allowed(d) and d.licensable is False
    assert "did not choose" in d.uses["licensing"].reason


# --- Music rights --------------------------------------------------------------
def test_unknown_song_is_not_licensable():
    d = decide("artist_license", "adult", song=None)
    assert d.music_rights == "unknown" and d.licensable is False
    assert "music rights are unknown" in d.uses["licensing"].reason
    assert "artist_edits" in allowed(d)


def test_song_outside_the_label_catalog_is_not_licensable():
    d = decide("artist_license", "adult", song="Somebody Else's Hit")
    assert d.music_rights == "not_in_catalog" and d.licensable is False
    assert "not in the label catalog" in d.uses["licensing"].reason


def test_every_setlist_song_is_licensable_for_adults():
    for song in ("Neon Ferry", "Glass Tide", "Paper Comets", "Low Orbit Love", "Afterglow"):
        assert decide("artist_license", "adult", song=song).licensable is True


def test_all_reasons_are_listed_together():
    d = decide("artist_use", "16to17", song=None)
    reason = d.uses["licensing"].reason
    assert "did not choose" in reason and "under 18" in reason and "unknown" in reason


# --- Choosing a level ----------------------------------------------------------
def test_minors_cannot_choose_licensing():
    assert passport.consent_level_error("artist_license", "adult") is None
    assert passport.consent_level_error("artist_license", "16to17")
    assert passport.consent_level_error("artist_license", "under16")
    assert passport.consent_level_error("artist_use", "under16") is None
    assert passport.consent_level_error("everything", "adult")


def test_evaluate_rejects_bad_input():
    with pytest.raises(ValueError):
        decide("everything", "adult")
    with pytest.raises(ValueError):
        decide("private", "toddler")


# --- Storage and API -----------------------------------------------------------
def test_save_for_clip_roundtrip(tmp_path):
    path = tmp_path / "p.db"
    db.init_db(path)
    now = db.now_iso()
    d = decide("artist_license", "adult")
    with db.transaction(path) as conn:
        db.insert("tickets", {"code": "AG-T-1", "kind": "issued", "created_at": now}, conn=conn)
        fan_id = db.insert("fans", {"ticket_code": "AG-T-1", "age_group": "adult", "created_at": now}, conn=conn)
        db.insert("clips", {"id": "c1", "fan_id": fan_id, "source": "upload", "file_path": "x.mp4",
                            "created_at": now, "updated_at": now}, conn=conn)
        passport.save_for_clip(conn, clip_id="c1", fan_id=fan_id, decision=d)
    with db.transaction(path) as conn:   # saving again replaces it
        passport.save_for_clip(conn, clip_id="c1", fan_id=fan_id, decision=decide("private", "adult"))
    row = db.get("passports", "clip_id", "c1", db_path=path)
    assert row["consent_level"] == "private" and row["licensable"] == 0 and row["consent_artist_use"] == 0
    assert row["consent_processing"] == 1 and row["music_rights"] == "label_catalog"
    assert passport.decision_from_json(row["uses_json"]).uses["artist_edits"].allowed is False


def test_rules_endpoint_explains_the_passport():
    with TestClient(app) as client:
        res = client.get("/api/passport/rules")
    assert res.status_code == 200
    body = res.json()
    assert [lvl["id"] for lvl in body["levels"]] == ["private", "artist_use", "artist_license"]
    assert [lvl["adults_only"] for lvl in body["levels"]] == [False, False, True]
    assert body["parent_check_simulated"] is True
    assert any("never show your name" in rule for rule in body["rules"])
