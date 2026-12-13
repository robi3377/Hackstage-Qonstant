"""Leaderboard: the fans with the most points at this show, each shown the way they chose.

- public: with a display name they typed. Never for fans under 16.
- anonymous (the default): as a handle like "Fan 4821" (fanlink.handles()).
- hidden: not on the list at all. The fan still sees their own rank, and nobody else does.

The list is ranked by points earned, so spending points on a reward changes nothing here. Ranks count the fans on the
list only: a hidden fan leaves no gap that would show there is one. Fans without points are not ranked.

A display name exists only while a fan is public. Changing to anonymous or hidden deletes it.

- GET   /api/leaderboard      the top 20, and the caller's own row when they are signed in
- PATCH /api/me/leaderboard   {"visibility", "display_name"?}
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import db, fanlink

TOP = 20
NAME_MIN, NAME_MAX = 2, 20
_LIKE_A_TICKET = re.compile(r"^AG[\s_-]", re.I)
_LIKE_A_HANDLE = re.compile(r"^fan[\s._-]*\d+$", re.I)


# ---------------------------------------------------------------------------
# The name a fan may show
# ---------------------------------------------------------------------------
def clean_name(raw: str | None, ticket_code: str) -> str:
    """The display name, tidied. Raises ValueError with a sentence for the fan when it cannot be used."""
    name = " ".join(unicodedata.normalize("NFC", raw or "").split())
    if not name:
        raise ValueError("Choose a name to be public, for example a nickname.")
    if "@" in name:
        raise ValueError("Use a nickname, not an email address.")
    squeezed = re.sub(r"[\W_]", "", name).upper()
    if _LIKE_A_TICKET.match(name) or re.sub(r"\W", "", ticket_code).upper() in squeezed:
        raise ValueError("Use a nickname, not your ticket code.")
    if not NAME_MIN <= len(name) <= NAME_MAX:
        raise ValueError(f"Use {NAME_MIN} to {NAME_MAX} characters.")
    if not all(c.isalnum() or c in " .'’_-" or unicodedata.category(c).startswith("M") for c in name):
        raise ValueError("Use letters, numbers, spaces, dots, hyphens and apostrophes only.")
    if sum(c.isdigit() for c in name) >= 7:
        raise ValueError("Use a nickname, not a phone number.")
    if not any(c.isalpha() for c in name):
        raise ValueError("Use at least one letter.")
    if _LIKE_A_HANDLE.match(name):
        raise ValueError("That looks like another fan's handle. Choose a different name.")
    return name


def shown_as(fan: dict, handle: str) -> str:
    """The only place that decides between a name and a handle. An under-16 fan is never shown by name."""
    public = fan["leaderboard_visibility"] == "public" and fan["display_name"] and fanlink.may_be_public(fan["age_group"])
    return fan["display_name"] if public else handle


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------
class RowOut(BaseModel):
    rank: int | None = Field(description="Fans with the same points share a rank. Null: no points yet.")
    name: str = Field(description="The display name of a public fan, or a handle.")
    points: int = Field(description="Points earned at this show.")
    clips: int = Field(description="Clips that were analyzed and are available.")
    simulated: bool
    you: bool = False


class MineOut(RowOut):
    visibility: str
    only_you_see_this: bool = Field(description="True while the fan is hidden.")


class LeaderboardOut(BaseModel):
    rows: list[RowOut]
    total: int = Field(description="Fans on the list, hidden ones not counted.")
    me: MineOut | None = Field(description="The caller's own row, also when it is not in the top 20. Null without a token.")


def _fans() -> list[dict]:
    return db.query_all(
        "SELECT f.id, f.age_group, f.is_simulated, f.leaderboard_visibility, f.display_name, "
        "(SELECT COALESCE(SUM(p.amount), 0) FROM points p WHERE p.fan_id = f.id) AS points, "
        "(SELECT COUNT(*) FROM clips c WHERE c.fan_id = f.id AND c.status = 'available') AS clips FROM fans f")


def board(me_id: int | None = None) -> LeaderboardOut:
    fans, handles = _fans(), fanlink.handles()
    listed = sorted((f for f in fans if f["leaderboard_visibility"] != "hidden" and f["points"] > 0),
                    key=lambda f: (-f["points"], handles[f["id"]]))

    def row(f: dict) -> dict:
        ahead = sum(1 for other in listed if other["points"] > f["points"])
        return {"rank": ahead + 1 if f["points"] > 0 else None, "name": shown_as(f, handles[f["id"]]),
                "points": f["points"], "clips": f["clips"], "simulated": bool(f["is_simulated"]), "you": f["id"] == me_id}

    mine = next((f for f in fans if f["id"] == me_id), None)
    return LeaderboardOut(
        rows=[RowOut(**row(f)) for f in listed[:TOP]], total=len(listed),
        me=MineOut(**row(mine), visibility=mine["leaderboard_visibility"],
                   only_you_see_this=mine["leaderboard_visibility"] == "hidden") if mine else None)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class VisibilityIn(BaseModel):
    visibility: Literal["public", "anonymous", "hidden"]
    display_name: str | None = Field(default=None, max_length=200, description="Needed for public, 2-20 characters. "
                                                                                "Ignored otherwise.")


router = APIRouter(tags=["leaderboard"])


@router.get("/api/leaderboard", response_model=LeaderboardOut)
def get_leaderboard(fan: dict | None = Depends(fanlink.optional_fan)) -> LeaderboardOut:
    """The top 20, plus the caller's own row. No tickets, no ages, and no name of a fan who is not public."""
    return board(fan["id"] if fan else None)


@router.patch("/api/me/leaderboard", response_model=fanlink.MeOut)
def set_visibility(body: VisibilityIn, fan: dict = Depends(fanlink.current_fan)) -> fanlink.MeOut:
    name = None
    if body.visibility == "public":
        if not fanlink.may_be_public(fan["age_group"]):
            raise HTTPException(422, "Fans under 16 cannot be public. Choose Anonymous or Hidden.")
        try:
            name = clean_name(body.display_name if body.display_name is not None else fan["display_name"],
                              fan["ticket_code"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    db.update("fans", "id", fan["id"], {"leaderboard_visibility": body.visibility, "display_name": name})
    return fanlink.me_out(fanlink._load_fan(fan["id"]))
