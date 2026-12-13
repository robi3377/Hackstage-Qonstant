import time

import pytest
from fastapi.testclient import TestClient

from app import db, fanlink
from app.main import app
from conftest import new_ticket


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _register(client, code, **overrides):
    body = {"ticket_code": code, "password": "concert-pass-1", "birth_year": 1995, "zone": "Stands"}
    body.update(overrides)
    return client.post("/api/fanlink/register", json=body)


def test_demo_tickets_are_seeded_and_can_sign_up(client):
    for code in ("AG-DEMO-0001", "AG-DEMO-0002"):
        assert db.get("tickets", "code", code)["kind"] == "demo"
    assert fanlink.seed_demo_tickets() == 0   # idempotent
    res = _register(client, "ag-demo-0001")   # codes are case-insensitive
    assert res.status_code == 201, res.text
    assert res.json()["fan"]["ticket_code"] == "AG-DEMO-0001"


def test_register_login_and_me(client):
    code = new_ticket()
    res = _register(client, code, zone="Back-Right")
    assert res.status_code == 201
    session = res.json()
    fan = session["fan"]
    assert session["token_type"] == "bearer" and session["token"]
    assert fan["ticket_code"] == code and fan["zone"] == "Back-Right"
    assert fan["age_group"] == "adult" and fan["age_group_label"] == "18+"
    assert fan["passport"]["accepted"] is False
    assert fan["clip_count"] == 0

    me = client.get("/api/me", headers={"Authorization": f"Bearer {session['token']}"})
    assert me.status_code == 200 and me.json()["fan_id"] == fan["fan_id"]

    login = client.post("/api/fanlink/login", json={"ticket_code": f"  {code.lower()} ", "password": "concert-pass-1"})
    assert login.status_code == 200
    me2 = client.get("/api/me", headers={"Authorization": f"Bearer {login.json()['token']}"})
    assert me2.json()["last_login_at"] is not None


def test_wrong_password_and_unknown_ticket_get_the_same_answer(client):
    code = new_ticket()
    _register(client, code)
    wrong = client.post("/api/fanlink/login", json={"ticket_code": code, "password": "not-my-password"})
    unknown = client.post("/api/fanlink/login", json={"ticket_code": "AG-NOPE-0000", "password": "whatever-1"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"]


def test_one_ticket_is_one_account(client):
    code = new_ticket()
    assert _register(client, code, password="first-password").status_code == 201
    second = _register(client, code, password="second-password", zone="Front-Right")
    assert second.status_code == 409
    assert "One ticket = one account" in second.json()["detail"]
    assert db.query_one("SELECT COUNT(*) AS n FROM fans WHERE ticket_code = ?", (code,))["n"] == 1
    # The first account is untouched.
    assert client.post("/api/fanlink/login", json={"ticket_code": code, "password": "first-password"}).status_code == 200
    assert client.post("/api/fanlink/login", json={"ticket_code": code, "password": "second-password"}).status_code == 401
    assert db.get("tickets", "code", code)["zone"] == "Stands"


def test_register_validation(client):
    assert _register(client, "AG-NOT-A-TICKET").status_code == 404
    assert _register(client, new_ticket(), password="short").status_code == 422
    assert _register(client, new_ticket(), zone="Backstage").status_code == 422
    assert _register(client, new_ticket(), birth_year=2030).status_code == 422
    assert _register(client, new_ticket("simulated")).status_code == 403


def test_under_16_needs_a_parent_to_sign_up(client):
    code = new_ticket()
    res = _register(client, code, birth_year=2012)
    assert res.status_code == 400 and "parent" in res.json()["detail"]
    res = _register(client, code, birth_year=2012, parent_confirmed=True)
    assert res.status_code == 201
    fan = res.json()["fan"]
    assert fan["age_group"] == "under16" and fan["parent_consent"] is True
    assert fan["parent_consent_simulated"] is True
    assert fan["passport"]["allowed_levels"] == ["private", "artist_use"]


def test_parent_confirmation_is_ignored_for_16_and_over(client):
    fan = _register(client, new_ticket(), birth_year=2008, parent_confirmed=True).json()["fan"]
    assert fan["age_group"] == "16to17" and fan["parent_consent"] is False


def test_password_is_hashed_with_pbkdf2(client, monkeypatch):
    code = new_ticket()
    _register(client, code, password="concert-pass-1")
    stored = db.get("fans", "ticket_code", code)["password_hash"]
    assert stored.startswith("pbkdf2_sha256$") and "concert-pass-1" not in stored
    assert fanlink.verify_password("concert-pass-1", stored)
    assert not fanlink.verify_password("concert-pass-2", stored)
    assert not fanlink.verify_password("anything", None)
    assert not fanlink.verify_password("anything", "garbage")
    assert fanlink.hash_password("same") != fanlink.hash_password("same")   # random salt per hash

    monkeypatch.undo()   # back to the real strength (the suite lowers it for speed)
    real = fanlink.hash_password("concert-pass-1")
    assert real.startswith("pbkdf2_sha256$600000$")
    assert fanlink.verify_password("concert-pass-1", real)


def test_session_tokens_are_signed_and_expire(client):
    code = new_ticket()
    session = _register(client, code).json()
    token = session["token"]
    payload, signature = token.split(".")
    tampered = payload[:-2] + ("AA" if payload[-2:] != "AA" else "BB") + "." + signature
    assert client.get("/api/me", headers={"Authorization": f"Bearer {tampered}"}).status_code == 401
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me", headers={"Authorization": f"Basic {token}"}).status_code == 401

    expired, _ = fanlink.issue_token(session["fan"]["fan_id"], code, now=time.time() - 10, ttl_s=5)
    res = client.get("/api/me", headers={"Authorization": f"Bearer {expired}"})
    assert res.status_code == 401 and "expired" in res.json()["detail"]
    assert fanlink.read_token(token)["tkt"] == code


def test_choose_passport_level(client, make_fan):
    adult = make_fan(client, consent=None)
    res = client.put("/api/me/passport", json={"consent_level": "artist_license"}, headers=adult["headers"])
    assert res.status_code == 200
    p = res.json()["passport"]
    assert p["accepted"] is True and p["consent_level"] == "artist_license"
    assert p["consent_label"] == "Artist may license" and p["accepted_at"]
    assert client.put("/api/me/passport", json={"consent_level": "sell-it-all"},
                      headers=adult["headers"]).status_code == 422

    minor = make_fan(client, birth_year=2009, consent=None)
    res = client.put("/api/me/passport", json={"consent_level": "artist_license"}, headers=minor["headers"])
    assert res.status_code == 422 and "under 18" in res.json()["detail"]
    assert client.put("/api/me/passport", json={"consent_level": "artist_use"},
                      headers=minor["headers"]).status_code == 200
