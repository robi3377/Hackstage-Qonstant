"""Live Crowd: simulated people as dots, and the people per location now."""

import inspect

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import config, live_crowd, venue_plan
from app.main import app


@pytest.fixture()
def crowd():
    return live_crowd.Crowd(1000.0)


def test_everyone_is_counted_once_and_where_they_stand(crowd):
    for now in (1000.0, 1007.3, 1060.0):
        crowd.at(now)
        assert sum(crowd.counts()) == live_crowd.PEOPLE
        for k, zone in enumerate(config.ZONES):
            inside = venue_plan.inside(crowd.venue.zones[zone], crowd.pos[:, 0], crowd.pos[:, 1])
            assert inside.sum() == crowd.counts()[k], zone


def test_people_walk_at_walking_speed_and_never_through_a_wall_or_the_stage(crowd):
    crowd.at(1000.0)
    stage, moved = crowd.venue.stage["polygon"], np.zeros(crowd.n)
    for step in range(1, 601):                                     # five minutes, half a second at a time
        before = crowd.pos.copy()
        crowd.at(1000.0 + step / 2)
        x, y = crowd.pos[:, 0], crowd.pos[:, 1]
        far = np.hypot(*(crowd.pos - before).T)
        moved += far
        assert far.max() <= live_crowd.WALK_MPS[1] * 0.5 + 1e-6
        assert ((x > 0) & (x < crowd.venue.width_m) & (y > 0) & (y < crowd.venue.depth_m)).all()
        assert not venue_plan.inside(stage, x, y).any()
        crossed = (before[:, 1] - 23) * (y - 23) < 0               # the front of the stands, x 3-37
        assert not (crossed & (x > 3) & (x < 37)).any()
    assert (moved > 0.2).mean() > 0.75                             # alive, not a still picture


def test_the_encore_fills_the_front_and_the_calm_song_the_stands():
    def shares(show_second):
        c = live_crowd.Crowd(0.0, show_second=show_second).at(60.0)
        return dict(zip(live_crowd.LOCATIONS, c.counts()))
    calm, encore = shares(500.0), shares(1000.0)                    # Paper Comets, Afterglow
    assert encore["Front-Left"] + encore["Front-Right"] > calm["Front-Left"] + calm["Front-Right"]
    assert encore["Stands"] < calm["Stands"]


def test_the_change_compares_with_a_minute_ago_also_after_a_break(crowd):
    crowd.at(1000.0)
    then = crowd.counts()
    crowd.at(1060.0)
    assert crowd.changes() == [a - b for a, b in zip(crowd.counts(), then)]
    crowd.at(9000.0)                                               # nobody watched for two hours
    assert crowd.now == pytest.approx(9000.0)
    assert crowd.show_second(9000.0) == pytest.approx(8000.0 % config.SHOW["duration_s"])
    assert sum(crowd.changes()) == 0                               # people moved around, nobody appeared


def test_the_api_gives_one_labeled_dot_per_person(monkeypatch):
    monkeypatch.setattr(live_crowd, "_crowd", None)
    with TestClient(app) as client:
        plan, live = client.get("/api/crowd/plan").json(), client.get("/api/crowd/live").json()
    assert [z["name"] for z in plan["zones"]] == config.ZONES and plan["walkways"] == live["locations"][-1]["name"]
    assert live["simulated"] is True and live["people"] == len(live["dots"]) == live_crowd.PEOPLE
    per_place = np.bincount([d[2] for d in live["dots"]], minlength=len(live["locations"]))
    assert per_place.tolist() == [place["people"] for place in live["locations"]]
    assert all(isinstance(place["change_1m"], int) for place in live["locations"])


def test_no_real_person_can_be_in_it():
    """The module never opens the database: no ticket, fan, clip or phone can end up as a dot."""
    source = inspect.getsource(live_crowd)
    assert "from . import config, venue_plan" in source and "import db" not in source and "sqlite" not in source
