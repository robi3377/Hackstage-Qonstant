from fastapi.testclient import TestClient

from app import config
from app.main import app


def test_health_endpoint():
    with TestClient(app) as client:
        res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["app"] == "Afterglow"
    assert body["scan_mode"] == "mock"
    assert body["model"] == config.settings.model
    assert 1 <= body["max_frames"] <= 12
    assert isinstance(body["anthropic_key_present"], bool)
    assert body["db"]["ok"] is True
    assert body["db"]["tables"] >= 12


def test_health_never_exposes_the_api_key(monkeypatch):
    fake_key = "sk-ant-test-should-never-appear"
    monkeypatch.setattr(config, "settings", config.load_settings({"ANTHROPIC_API_KEY": fake_key,
                                                                  "AFTERGLOW_DATA_DIR": str(config.settings.data_dir)}))
    with TestClient(app) as client:
        res = client.get("/api/health")
    assert res.json()["anthropic_key_present"] is True
    assert fake_key not in res.text
    assert fake_key not in repr(config.settings)


def test_show_endpoint_returns_fictional_show():
    with TestClient(app) as client:
        res = client.get("/api/show")
    assert res.status_code == 200
    show = res.json()
    assert show["name"] == "Mira Vale - Afterglow Night (demo)"
    assert show["artist"] == "Mira Vale"
    assert show["simulated"] is True
    assert show["zones"] == ["Front-Left", "Front-Right", "Back-Left", "Back-Right", "Stands"]
    assert [s["title"] for s in show["setlist"]] == [
        "Neon Ferry", "Glass Tide", "Paper Comets", "Low Orbit Love", "Afterglow"]
    assert {s["name"]: s["color"] for s in show["sponsors"]} == {
        "Zentrix Energy": "#ff5a1f", "Lunora Mobile": "#6c5cff", "Quilla Water": "#00b3a4"}


def test_docs_and_frontend_are_served():
    with TestClient(app) as client:
        docs = client.get("/docs")
        openapi = client.get("/openapi.json")
        page = client.get("/app/")
        root = client.get("/", follow_redirects=False)
    assert docs.status_code == 200 and "swagger" in docs.text.lower()
    assert "/api/health" in openapi.json()["paths"]
    assert page.status_code == 200 and "Afterglow" in page.text
    assert root.status_code in (302, 307) and root.headers["location"] == "/app/"
