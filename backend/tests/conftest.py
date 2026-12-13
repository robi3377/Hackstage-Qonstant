"""Shared test setup.

Tests never touch the real data/ folder: AFTERGLOW_DATA_DIR points to a temp
directory before the app is imported, and Moment Scan is forced to mock mode. The synthetic test clips the
tests upload stay visible to the artist and in recaps (AFTERGLOW_HIDE_TEST_CLIPS=0), except in test_test_clips.py.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import secrets
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="afterglow-test-")
os.environ["AFTERGLOW_DATA_DIR"] = _TEST_DATA_DIR
os.environ["AFTERGLOW_SCAN_MODE"] = "mock"
os.environ["AFTERGLOW_HIDE_TEST_CLIPS"] = "0"      # tests film with make_synthetic_clip; test_test_clips.py turns it on

ROOT_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT_DIR / "scripts"


def load_script(name: str):
    """Import a file from scripts/ as a module (scripts/ is not a package)."""
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def synth():
    return load_script("make_synthetic_clip")


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_data_dir():
    yield
    shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _init_test_db():
    from app import config, db, fanlink
    config.ensure_dirs()
    db.init_db()
    fanlink.seed_demo_tickets()


@contextmanager
def isolated_data(path: Path):
    """Point the app at its own data folder (a fresh or copied database) for a block of tests."""
    from app import config, db, fanlink
    mp = pytest.MonkeyPatch()
    mp.setattr(config, "settings", dataclasses.replace(config.settings, data_dir=Path(path)))
    try:
        config.ensure_dirs()
        db.init_db()
        fanlink.seed_demo_tickets()
        yield Path(path)
    finally:
        mp.undo()


@pytest.fixture(scope="session")
def seeded_template(tmp_path_factory):
    """A data folder holding the demo seed's show without videos: the 30 simulated fans, the virtual clips
    (every zone films every section except seed.BLIND_CELLS), the gap challenges and the sponsored ones."""
    path = tmp_path_factory.mktemp("seeded-template")
    with isolated_data(path):
        from app import challenges, seed
        profiles = seed.ensure_simulated_fans()
        seed.ensure_virtual_clips(profiles, log=lambda *_: None)
        challenges.sync()
        seed.ensure_sponsored_challenges(log=lambda *_: None)
    return path


@contextmanager
def seeded_copy(template: Path, dest: Path):
    """A private copy of the seeded template, so a module can change it freely."""
    shutil.copy(template / "afterglow.db", dest / "afterglow.db")
    with isolated_data(dest) as path:
        yield path


@pytest.fixture(autouse=True)
def _fast_password_hashing(monkeypatch):
    """600k PBKDF2 rounds per hash would make the suite slow; the stored hash records its rounds."""
    from app import fanlink
    monkeypatch.setattr(fanlink, "PBKDF2_ITERATIONS", 1_000)


def new_ticket(kind: str = "issued") -> str:
    """A fresh ticket, so every test can sign up without clashing (one ticket = one account)."""
    from app import db
    code = f"AG-TEST-{secrets.token_hex(4).upper()}"
    db.insert("tickets", {"code": code, "kind": kind, "created_at": db.now_iso()})
    return code


@pytest.fixture()
def make_fan():
    """Sign up a fan on a fresh ticket; optionally accept the Clip Passport."""
    def _make(client, *, birth_year=1990, zone="Front-Left", consent="artist_license",
              parent_confirmed=False, password="concert-pass-1"):
        code = new_ticket()
        res = client.post("/api/fanlink/register", json={
            "ticket_code": code, "password": password, "birth_year": birth_year,
            "zone": zone, "parent_confirmed": parent_confirmed})
        assert res.status_code == 201, res.text
        body = res.json()
        headers = {"Authorization": f"Bearer {body['token']}"}
        if consent:
            put = client.put("/api/me/passport", json={"consent_level": consent}, headers=headers)
            assert put.status_code == 200, put.text
        return {"ticket": code, "password": password, "token": body["token"], "headers": headers,
                "fan": body["fan"]}
    return _make
