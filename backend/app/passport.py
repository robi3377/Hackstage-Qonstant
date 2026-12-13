"""Clip Passport: what a fan's clip may be used for, and why.

Three things decide it:
- the consent level the fan chose: private / artist may use / artist may license;
- age rules: under 16 needs a parent's confirmation (a simulated check in this
  demo) and under 18 is never licensable;
- music rights: only songs from the artist's label catalog are licensable. The
  song comes from the filming time vs the setlist (see config.song_at).

`evaluate()` is a pure function that returns every use with a yes/no and a
plain-words reason. `save_for_clip()` stores the result in the `passports`
table. `GET /api/passport/rules` serves the same wording to the fan page.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter
from pydantic import BaseModel

from . import config, db

CONSENT_LEVELS = ("private", "artist_use", "artist_license")
AGE_GROUPS = ("under16", "16to17", "adult")
USES = ("personal_highlight", "anonymous_stats", "artist_edits", "licensing")

AGE_GROUP_LABELS = {"under16": "Under 16", "16to17": "16-17", "adult": "18+"}

CONSENT_LEVEL_INFO = {
    "private": {
        "label": "Private",
        "summary": "Only you see your clips.",
        "details": [
            "Your clips go into your personal highlight and earn you points.",
            "They count only in anonymous show totals (groups of at least 5 clips). "
            "Nobody else sees the video.",
            "The artist cannot use them.",
        ],
    },
    "artist_use": {
        "label": "Artist may use",
        "summary": "Mira Vale's team may use your clips in official edits.",
        "details": [
            "Everything in Private, plus the artist may put your clips in their edits.",
            "Posts never show your name or your ticket.",
            "Nobody can sell or license your clips.",
        ],
    },
    "artist_license": {
        "label": "Artist may license",
        "summary": "The artist's label may also license your clips to partners.",
        "details": [
            "Everything in Artist may use, plus the label may license your clips "
            "(for example to a sponsor).",
            "Only for fans aged 18 or over.",
            "Only for clips of songs in the label's catalog.",
        ],
        "min_age_group": "adult",
    },
}

USE_LABELS = {
    "personal_highlight": "Your personal highlight",
    "anonymous_stats": "Anonymous show totals",
    "artist_edits": "Artist edits",
    "licensing": "Licensing",
}

MUSIC_RIGHTS = ("label_catalog", "not_in_catalog", "unknown")


# ---------------------------------------------------------------------------
# Age
# ---------------------------------------------------------------------------
def youngest_age_on_show_day(birth_year: int) -> int:
    """The youngest age a fan born in `birth_year` can be on show day.

    Only the birth year is asked, so we count conservatively: someone born in
    2010 counts as 15 on 2026-12-10, even if they may already have turned 16.
    """
    return config.show_start().year - birth_year - 1


def age_group_for_birth_year(birth_year: int) -> str:
    age = youngest_age_on_show_day(birth_year)
    if age < config.PARENT_CONSENT_BELOW_AGE:
        return "under16"
    if age < config.LICENSE_MIN_AGE:
        return "16to17"
    return "adult"


def allowed_consent_levels(age_group: str) -> list[str]:
    """Consent levels a fan in `age_group` may choose (minors cannot pick licensing)."""
    if age_group == "adult":
        return list(CONSENT_LEVELS)
    return ["private", "artist_use"]


def consent_level_error(consent_level: str, age_group: str) -> str | None:
    """Why this fan cannot choose `consent_level`, or None if they can."""
    if consent_level not in CONSENT_LEVELS:
        return f"Unknown consent level {consent_level!r}. Choose one of: {', '.join(CONSENT_LEVELS)}."
    if consent_level not in allowed_consent_levels(age_group):
        return "Clips by fans under 18 are never licensed. Choose 'Private' or 'Artist may use'."
    return None


# ---------------------------------------------------------------------------
# Music rights
# ---------------------------------------------------------------------------
def music_rights_for(song: str | None) -> str:
    """'label_catalog' if `song` is a setlist song from the label catalog."""
    if not song:
        return "unknown"
    entry = next((s for s in config.SETLIST if s["title"] == song), None)
    return "label_catalog" if entry and entry["label_catalog"] else "not_in_catalog"


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------
class UseDecision(BaseModel):
    allowed: bool
    label: str
    reason: str


class PassportDecision(BaseModel):
    consent_level: str
    consent_label: str
    age_group: str
    age_group_label: str
    parent_consent: bool
    parent_consent_simulated: bool = True
    song: str | None
    music_rights: str
    uses: dict[str, UseDecision]
    licensable: bool
    summary: str
    checked_after_scan: bool = False
    notes: list[str] = []


def _use(name: str, allowed: bool, reason: str) -> UseDecision:
    return UseDecision(allowed=allowed, label=USE_LABELS[name], reason=reason)


def evaluate(*, consent_level: str, age_group: str, parent_consent: bool, song: str | None) -> PassportDecision:
    """Decide what one clip may be used for, with a reason for every use."""
    if consent_level not in CONSENT_LEVELS:
        raise ValueError(f"unknown consent level: {consent_level!r}")
    if age_group not in AGE_GROUPS:
        raise ValueError(f"unknown age group: {age_group!r}")
    rights = music_rights_for(song)
    uses: dict[str, UseDecision] = {}

    if age_group == "under16" and not parent_consent:
        held = ("Under 16 and no parent or guardian has confirmed yet (simulated check), "
                "so the clip is held and not used for anything.")
        uses = {name: _use(name, False, held) for name in USES}
    else:
        uses["personal_highlight"] = _use(
            "personal_highlight", True, "Your own clips always go into your personal highlight. Only you see it.")
        uses["anonymous_stats"] = _use(
            "anonymous_stats", True,
            f"Counted only in anonymous show totals (groups of at least {config.K_ANONYMITY} clips). "
            "The video itself is not shared.")

        if consent_level == "private":
            uses["artist_edits"] = _use("artist_edits", False, "You chose Private.")
        else:
            reason = "You allowed the artist to use it. Posts never show your name or your ticket."
            if age_group == "under16":
                reason += " A parent or guardian confirmed (simulated check)."
            uses["artist_edits"] = _use("artist_edits", True, reason)

        blockers = []
        if consent_level != "artist_license":
            blockers.append("You did not choose 'Artist may license'.")
        if age_group != "adult":
            blockers.append("Clips by fans under 18 are never licensed.")
        if rights == "unknown":
            blockers.append("No setlist song was playing when it was filmed, so the music rights are unknown.")
        elif rights == "not_in_catalog":
            blockers.append(f"'{song}' is not in the label catalog.")
        if blockers:
            uses["licensing"] = _use("licensing", False, " ".join(blockers))
        else:
            uses["licensing"] = _use(
                "licensing", True, f"You allowed licensing, you are 18+, and '{song}' is in the label catalog.")

    allowed = [USE_LABELS[n].lower() for n in USES if uses[n].allowed]
    summary = ("Used for: " + ", ".join(allowed) + ".") if allowed else "Not used for anything yet."
    if not uses["licensing"].allowed and allowed:
        summary += " Not licensable: " + uses["licensing"].reason
    return PassportDecision(
        consent_level=consent_level,
        consent_label=CONSENT_LEVEL_INFO[consent_level]["label"],
        age_group=age_group,
        age_group_label=AGE_GROUP_LABELS[age_group],
        parent_consent=bool(parent_consent),
        song=song,
        music_rights=rights,
        uses=uses,
        licensable=uses["licensing"].allowed,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def save_for_clip(conn: sqlite3.Connection, *, clip_id: str, fan_id: int | None,
                  decision: PassportDecision) -> None:
    """Store (or replace) a clip's passport. The consent_* columns hold the effective
    decision; the fan's own choice is in consent_level; uses_json has every reason."""
    now = db.now_iso()
    conn.execute(
        """
        INSERT INTO passports (clip_id, fan_id, consent_processing, consent_artist_use,
            consent_sponsor_reporting, consent_at, age_group, parent_consent, song, music_rights,
            licensable, decision_reason, consent_level, uses_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(clip_id) DO UPDATE SET
            consent_processing = excluded.consent_processing,
            consent_artist_use = excluded.consent_artist_use,
            consent_sponsor_reporting = excluded.consent_sponsor_reporting,
            consent_at = excluded.consent_at, age_group = excluded.age_group,
            parent_consent = excluded.parent_consent, song = excluded.song,
            music_rights = excluded.music_rights, licensable = excluded.licensable,
            decision_reason = excluded.decision_reason, consent_level = excluded.consent_level,
            uses_json = excluded.uses_json, updated_at = excluded.updated_at
        """,
        (clip_id, fan_id, int(decision.uses["personal_highlight"].allowed),
         int(decision.uses["artist_edits"].allowed), int(decision.uses["anonymous_stats"].allowed),
         now, decision.age_group, int(decision.parent_consent), decision.song, decision.music_rights,
         int(decision.licensable), decision.summary, decision.consent_level,
         decision.model_dump_json(), now, now),
    )


def decision_from_json(text: str | None) -> PassportDecision | None:
    return PassportDecision.model_validate_json(text) if text else None


FACES_NOTE = ("Faces are visible in the foreground: they are blurred before the artist uses this clip "
              "(Privacy Guard). Nobody is identified.")


def recheck_after_scan(clip: dict, *, song: str | None, foreground_faces: bool) -> PassportDecision:
    """Evaluate a clip's passport again once Moment Scan is done, and store it.

    Same rules as at upload (the fan's consent level, age group and parent
    confirmation as recorded for this clip; music rights from the song), plus
    notes about what the scan found.
    """
    row = db.get("passports", "clip_id", clip["id"])
    fan = db.get("fans", "id", clip["fan_id"]) if clip.get("fan_id") is not None else None
    if row:
        consent, age_group, parent = row["consent_level"], row["age_group"], bool(row["parent_consent"])
    else:
        consent = "private"
        age_group = fan["age_group"] if fan else "adult"
        parent = bool(fan["parent_consent"]) if fan else False
    decision = evaluate(consent_level=consent, age_group=age_group, parent_consent=parent, song=song)
    decision.checked_after_scan = True
    if foreground_faces and decision.uses["artist_edits"].allowed:
        decision.notes.append(FACES_NOTE)
    with db.transaction() as conn:
        save_for_clip(conn, clip_id=clip["id"], fan_id=clip.get("fan_id"), decision=decision)
    return decision


# ---------------------------------------------------------------------------
# Who stays out: asked again for every edit, not only when its clips were picked
# ---------------------------------------------------------------------------
def _not_allowed(clip_ids: list[str], column: str) -> list[str]:
    allowed = {r["clip_id"] for r in db.query_all(
        f"SELECT clip_id FROM passports WHERE {column} = 1 AND clip_id IN ({','.join('?' * len(clip_ids))})", tuple(clip_ids))}
    return [c for c in dict.fromkeys(clip_ids) if c not in allowed]


def without_consent(clip_ids: list[str]) -> list[str]:
    """Clips that may not be in an edit (no passport counts as no consent)."""
    return _not_allowed(clip_ids, "consent_artist_use")


def not_for_own_recap(clip_ids: list[str]) -> list[str]:
    """Clips that may not even be in their own fan's recap: held, because no parent has confirmed (under 16)."""
    return _not_allowed(clip_ids, "consent_processing")


def not_licensable(clip_ids: list[str]) -> list[str]:
    """Clips that may be in an edit but not in one that is licensed, for example from fans under 18."""
    return _not_allowed(clip_ids, "licensable")


def left_out_by_song() -> dict[str | None, dict]:
    """{song: {"count", "simulated"}}: available clips kept out of edits and of Clip Review for lack of consent
    (the fan chose Private, or is under 16 and no parent has confirmed)."""
    rows = db.query_all("SELECT c.song, COUNT(*) AS count, SUM(c.source = 'simulated') AS simulated FROM clips c "
                        "LEFT JOIN passports p ON p.clip_id = c.id WHERE c.status = 'available' "
                        "AND COALESCE(p.consent_artist_use, 0) = 0 GROUP BY c.song")
    return {r["song"]: {"count": r["count"], "simulated": r["simulated"]} for r in rows}


def left_out() -> dict:
    """The same, for the whole show."""
    rows = left_out_by_song().values()
    return {"count": sum(r["count"] for r in rows), "simulated": sum(r["simulated"] for r in rows)}


# ---------------------------------------------------------------------------
# API: the rules in plain words, for the Passport screen
# ---------------------------------------------------------------------------
router = APIRouter(tags=["passport"])


class ConsentLevelOut(BaseModel):
    id: str
    label: str
    summary: str
    details: list[str]
    adults_only: bool


class PassportRulesOut(BaseModel):
    levels: list[ConsentLevelOut]
    rules: list[str]
    parent_check_simulated: bool


@router.get("/api/passport/rules", response_model=PassportRulesOut)
def passport_rules() -> PassportRulesOut:
    songs = ", ".join(s["title"] for s in config.SETLIST if s["label_catalog"])
    return PassportRulesOut(
        levels=[ConsentLevelOut(id=k, label=v["label"], summary=v["summary"], details=v["details"],
                                adults_only=v.get("min_age_group") == "adult")
                for k, v in CONSENT_LEVEL_INFO.items()],
        rules=[
            "Artist posts never show your name or your ticket. You get points and a personal "
            "highlight instead.",
            "Under 16: a parent or guardian must confirm before your clips are used "
            "(simulated check in this demo).",
            "Under 18: your clips are never licensed, whatever you choose.",
            f"Only songs from the label's catalog can be licensed. Tonight that is: {songs}. "
            "The song is worked out from when you filmed, compared with the setlist.",
            "Your choice applies to the clips you upload from now on. You can change it any time.",
        ],
        parent_check_simulated=True,
    )
