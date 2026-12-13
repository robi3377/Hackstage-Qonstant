"""Leaderboard: who is shown, how, and to whom. A name appears only for a fan who chose it and is 16 or over."""

import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db, fanlink, leaderboard, seed
from app.main import app
from conftest import isolated_data, seeded_copy

HANDLE = re.compile(r"^Fan \d{4,6}$")


@pytest.fixture()
def client(tmp_path):
    with isolated_data(tmp_path), TestClient(app) as c:
        yield c


def points(fan: dict, amount: int) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    db.insert("points", {"fan_id": fan["fan"]["fan_id"], "amount": amount, "reason": "test", "created_at": now.isoformat(),
                         "expires_at": (now + timedelta(days=90)).isoformat()})


def choose(client, fan, visibility, name=None):
    body = {"visibility": visibility} | ({"display_name": name} if name is not None else {})
    return client.patch("/api/me/leaderboard", json=body, headers=fan["headers"])


def board(client, fan=None) -> dict:
    return client.get("/api/leaderboard", headers=fan["headers"] if fan else {}).json()


# ------------------------------------------------------------------ visibility
def test_a_fan_is_anonymous_until_they_choose(client, make_fan):
    fan = make_fan(client)
    points(fan, 40)
    me = client.get("/api/me", headers=fan["headers"]).json()["leaderboard"]
    assert me["visibility"] == "anonymous" and me["display_name"] is None and me["public_allowed"]
    [row] = board(client)["rows"]
    assert row == {"rank": 1, "name": me["handle"], "points": 40, "clips": 0, "simulated": False, "you": False}
    assert HANDLE.match(row["name"])


def test_hidden_fans_are_not_on_the_list_but_see_their_own_rank(client, make_fan):
    first, hidden, last = (make_fan(client) for _ in range(3))
    for fan, n in ((first, 100), (hidden, 70), (last, 50)):
        points(fan, n)
    assert choose(client, hidden, "hidden").status_code == 200

    for viewer in (None, first, last):
        seen = board(client, viewer)
        assert [r["points"] for r in seen["rows"]] == [100, 50] and seen["total"] == 2
        assert [r["rank"] for r in seen["rows"]] == [1, 2]                  # no gap that shows somebody is missing
        assert 70 not in [r["points"] for r in seen["rows"]]               # (a handle like "Fan 8708" may hold "70")
    assert board(client)["me"] is None and board(client, last)["me"]["only_you_see_this"] is False

    own = board(client, hidden)
    assert own["me"]["rank"] == 2 and own["me"]["points"] == 70 and own["me"]["only_you_see_this"] is True
    assert not any(r["you"] for r in own["rows"])


def test_anonymous_and_hidden_fans_leak_no_name(client, make_fan):
    fan, other = make_fan(client), make_fan(client)
    points(fan, 80), points(other, 20)
    assert choose(client, fan, "public", "Zebedee").json()["leaderboard"]["display_name"] == "Zebedee"
    assert board(client, other)["rows"][0]["name"] == "Zebedee"
    for setting in ("anonymous", "hidden"):
        choose(client, fan, "public", "Zebedee")
        assert choose(client, fan, setting, "Zebedee").json()["leaderboard"]["display_name"] is None
        for viewer in (None, other, fan):
            assert "Zebedee" not in client.get("/api/leaderboard", headers=viewer["headers"] if viewer else {}).text
        assert db.get("fans", "id", fan["fan"]["fan_id"])["display_name"] is None         # deleted, not only not shown
    # Even a name left in the database by something else is not shown.
    db.update("fans", "id", fan["fan"]["fan_id"], {"leaderboard_visibility": "anonymous", "display_name": "Zebedee"})
    assert "Zebedee" not in client.get("/api/leaderboard", headers=fan["headers"]).text


def test_the_response_has_no_ticket_email_age_or_fan_number(client, make_fan):
    fans = [make_fan(client, birth_year=y, parent_confirmed=y > 2010, consent="artist_use") for y in (1990, 2009, 2013)]
    for i, fan in enumerate(fans):
        points(fan, 100 - i)
    res = client.get("/api/leaderboard", headers=fans[0]["headers"])
    assert set(res.json()) == {"rows", "total", "me"}
    assert {k for r in res.json()["rows"] for k in r} == {"rank", "name", "points", "clips", "simulated", "you"}
    for secret in ("ticket", "AG-", "@", "birth", "age", "fan_id", "under16", "zone"):
        assert secret not in res.text, secret


def test_under_16_cannot_be_public(client, make_fan):
    child, teen = make_fan(client, birth_year=2013, parent_confirmed=True, consent="artist_use"), \
        make_fan(client, birth_year=2009, consent="artist_use")
    points(child, 90), points(teen, 60)
    assert client.get("/api/me", headers=child["headers"]).json()["leaderboard"]["public_allowed"] is False
    res = choose(client, child, "public", "Robin")
    assert res.status_code == 422 and "under 16" in res.json()["detail"]
    row = db.get("fans", "id", child["fan"]["fan_id"])
    assert row["leaderboard_visibility"] == "anonymous" and row["display_name"] is None
    assert choose(client, child, "hidden").status_code == choose(client, teen, "public", "Robin").status_code == 200
    # A public under-16 in the database (a bug elsewhere) still shows as a handle.
    db.update("fans", "id", child["fan"]["fan_id"], {"leaderboard_visibility": "public", "display_name": "Kiddo"})
    rows = board(client)["rows"]
    assert HANDLE.match(rows[0]["name"]) and rows[1]["name"] == "Robin"


# ----------------------------------------------------------------------- names
@pytest.mark.parametrize("name, ok", [
    ("Al", "Al"), ("  Nova   K ", "Nova K"), ("Zoë O'Neil-2", "Zoë O'Neil-2"), ("x" * 20, "x" * 20),
    ("", None), ("A", None), ("x" * 21, None), ("me@example.com", None), ("AG-DEMO-0001", None), ("ag demo 0001", None),
    ("Fan 4821", None), ("fan-17", None), ("0722 123 456", None), ("12", None), ("<b>hi</b>", None),
    ("a‮b", None), ("hi\U0001F600", None),
])
def test_display_names(name, ok):
    if ok is None:
        with pytest.raises(ValueError):
            leaderboard.clean_name(name, "AG-TEST-00FF")
    else:
        assert leaderboard.clean_name(name, "AG-TEST-00FF") == ok


def test_the_own_ticket_code_is_never_a_name(client, make_fan):
    fan = make_fan(client)
    for name in (fan["ticket"], fan["ticket"].replace("-", " ").lower(), None):
        assert choose(client, fan, "public", name).status_code == 422
    assert choose(client, fan, "loud").status_code == 422
    assert client.patch("/api/me/leaderboard", json={"visibility": "hidden"}).status_code == 401


def test_the_database_refuses_bad_values(client, make_fan):
    fan_id = make_fan(client)["fan"]["fan_id"]
    for values in ({"leaderboard_visibility": "loud"}, {"display_name": "A"}, {"display_name": "x" * 21}):
        with pytest.raises(sqlite3.IntegrityError):
            db.update("fans", "id", fan_id, values)


# --------------------------------------------------------------------- handles
def test_handles_are_stable_unique_and_not_made_from_the_ticket(client, make_fan, monkeypatch):
    fans = [make_fan(client) for _ in range(4)]
    before = fanlink.handles()
    db.update("fans", "id", fans[0]["fan"]["fan_id"], {"age_group": "16to17"})
    make_fan(client)
    after = fanlink.handles()
    assert all(after[k] == v for k, v in before.items())
    assert len(set(after.values())) == len(after) and all(HANDLE.match(h) for h in after.values())
    fanlink._secret_cache.clear()                                        # a restart reads the same key again
    assert fanlink.handles() == after
    monkeypatch.setattr(fanlink, "_stored_secret", lambda name: b"another server")
    assert fanlink.handles() != after                                    # it takes the server's key to compute one


def test_two_fans_never_share_a_handle(client):
    now = db.now_iso()
    with db.transaction() as conn:
        for i in range(1500):                                            # 9000 numbers: many first choices collide
            db.insert("tickets", {"code": f"AG-MANY-{i}", "kind": "issued", "created_at": now}, conn=conn)
            db.insert("fans", {"ticket_code": f"AG-MANY-{i}", "age_group": "adult", "created_at": now}, conn=conn)
    handles = fanlink.handles()
    assert len(set(handles.values())) == len(handles) == 1500


# --------------------------------------------------------------------- ranking
def test_top_20_and_the_own_row_below_it(client, make_fan):
    fans = [make_fan(client) for _ in range(23)]
    for i, fan in enumerate(fans[:22]):
        points(fan, 300 - 10 * i)
    seen = board(client, fans[21])
    assert len(seen["rows"]) == 20 and seen["total"] == 22 and not any(r["you"] for r in seen["rows"])
    assert seen["me"]["rank"] == 22 and seen["me"]["you"] is True
    assert [r["you"] for r in board(client, fans[2])["rows"]].index(True) == 2
    nothing_yet = board(client, fans[22])["me"]
    assert nothing_yet["rank"] is None and nothing_yet["points"] == 0


def test_equal_points_share_a_rank(client, make_fan):
    for n in (50, 70, 50, 30):
        points(make_fan(client), n)
    assert [(r["rank"], r["points"]) for r in board(client)["rows"]] == [(1, 70), (2, 50), (2, 50), (4, 30)]


# ------------------------------------------------------------- simulated fans
def test_simulated_fans_use_all_three_settings_and_are_labeled(tmp_path, seeded_template):
    with seeded_copy(seeded_template, tmp_path):
        fans = db.query_all("SELECT * FROM fans WHERE is_simulated = 1")
        kinds = {k: [f for f in fans if f["leaderboard_visibility"] == k] for k in db.LEADERBOARD_VISIBILITY}
        assert len(fans) == 30 and all(len(v) >= 5 for v in kinds.values())
        assert all(f["display_name"] and f["age_group"] != "under16" for f in kinds["public"])
        assert not any(f["display_name"] for f in kinds["anonymous"] + kinds["hidden"])
        shown = leaderboard.board()
        assert len(shown.rows) == 20 and all(r.simulated for r in shown.rows)
        assert {HANDLE.match(r.name) is None for r in shown.rows} == {True, False}

        # A database from before the leaderboard: everybody is anonymous until the next start.
        db.execute("UPDATE fans SET leaderboard_visibility = 'anonymous', display_name = NULL")
        assert seed.ensure_leaderboard_choices() == 15 and seed.ensure_leaderboard_choices() == 0
        assert leaderboard.board() == shown


def test_an_older_database_gets_the_columns_and_keeps_its_fans(tmp_path):
    path = tmp_path / "v9.db"
    db.init_db(path)
    now = db.now_iso()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("ALTER TABLE fans DROP COLUMN leaderboard_visibility")
    conn.execute("ALTER TABLE fans DROP COLUMN display_name")
    conn.execute("INSERT INTO tickets (code, kind, created_at) VALUES ('AG-OLD-1', 'issued', ?)", (now,))
    conn.execute("INSERT INTO fans (ticket_code, age_group, created_at) VALUES ('AG-OLD-1', 'adult', ?)", (now,))
    conn.close()
    for _ in range(2):                                                   # idempotent
        db.init_db(path)
    fan = db.get("fans", "ticket_code", "AG-OLD-1", db_path=path)
    assert fan["leaderboard_visibility"] == "anonymous" and fan["display_name"] is None
