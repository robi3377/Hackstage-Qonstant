import json
import re
import struct
import zlib

from fastapi.testclient import TestClient

from app.main import app
from conftest import load_script


def test_icon_script_writes_valid_pngs(tmp_path):
    icons = load_script("make_icons")
    image = icons.draw(64)
    assert image.shape == (64, 64, 3)
    assert tuple(image[0, 0]) == (20, 17, 18)          # app background (--bg #141112) in the corner
    assert image[30, 32].mean() > 120                     # the coral disc in the middle
    path = tmp_path / "icon.png"
    icons.write_png(path, image)
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (64, 64)
    idat_len = struct.unpack(">I", data[33:37])[0]
    raw = zlib.decompress(data[41:41 + idat_len])
    assert len(raw) == 64 * (1 + 64 * 3)


def test_pwa_files_are_served_with_the_right_types():
    with TestClient(app) as client:
        manifest = client.get("/app/manifest.webmanifest")
        sw = client.get("/app/sw.js")
        page = client.get("/app/")
        icons = [client.get(f"/app/{icon['src']}") for icon in manifest.json()["icons"]]
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    body = json.loads(manifest.text)
    assert body["start_url"] == "/app/" and body["display"] == "standalone"
    assert {"192x192", "512x512"} <= {i["sizes"] for i in body["icons"]}
    assert all(r.status_code == 200 and r.headers["content-type"] == "image/png" for r in icons)
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]   # needed to register it
    assert 'rel="manifest"' in page.text
    assert 'id="file-capture" type="file" accept="video/*"' in page.text   # the OS offers camera or library


def test_every_cached_file_and_the_dashboard_are_served():
    with TestClient(app) as client:
        sw = client.get("/app/sw.js").text
        shell = re.findall(r'"([^"]+)"', re.search(r"const SHELL = \[(.*?)\];", sw, re.S).group(1))
        missing = [f for f in shell if client.get("/app/" + ("" if f == "./" else f)).status_code != 200]
        dash = client.get("/app/dashboard.html")
        page = client.get("/app/")
    assert not missing, missing                     # one missing file makes the service worker install fail
    assert "dashboard.html" in shell and "js/dashboard.js" in shell
    assert dash.status_code == 200
    for role in ("artist", "brand", "organizer"):
        assert f'id="panel-{role}"' in dash.text
    assert "chart.js" in dash.text and "Simulated" in dash.text
    for part in ('id="sim-chart"', 'id="tick-once"', 'id="feed"', 'id="sponsored-form"', 'id="matcher-tiles"'):
        assert part in dash.text, part                # stage 4: live loop, matcher, simulation, sponsors
    assert 'id="challenges"' in page.text and 'id="caps-note"' in page.text and "dashboard.html" in page.text


def test_the_fan_page_has_three_onboarding_screens_and_four_tabs_on_a_phone():
    with TestClient(app) as client:
        page = client.get("/app/").text
        sw = client.get("/app/sw.js").text
    screens = [page.index(f'id="{i}"') for i in ("view-auth", "view-passport", "view-first", "view-home")]
    assert screens == sorted(screens)
    assert re.findall(r'data-panel="(\w+)"', page) == ["film", "clips", "board", "you", "join"]
    assert 'class="laptop" id="tab-join"' in page and "qrcode.js" not in page       # the QR code is for laptops only
    for part in re.split(r'(?=id="view-(?:auth|passport|first|home)")', page)[1:4]:       # one title per screen
        assert part.count("<h1") == 1
    assert "js/fan-more.js" in page and '"js/fan-more.js"' in sw


def test_the_first_visit_has_an_opening_and_the_choice_of_a_role():
    with TestClient(app) as client:
        page, sw = client.get("/app/").text, client.get("/app/sw.js").text
        script, dash = client.get("/app/js/welcome.js").text, client.get("/app/dashboard.html").text
    assert re.findall(r'data-welcome="(\w+)"', page) == ["fan", "artist", "brand", "organizer"]
    assert re.search(r'<section id="welcome"[^>]* hidden>', page) and 'id="welcome-skip"' in page
    assert "js/welcome.js" in page and '"js/welcome.js"' in sw
    assert "END = 5000" in script and "prefers-reduced-motion" in script       # 5 seconds, and not for everyone
    assert "afterglow.welcomed" in page and "afterglow.welcomed" in dash       # remembered on every way in


def test_the_upload_button_stays_while_uploads_are_closed():
    with TestClient(app) as client:
        page, script = client.get("/app/").text, client.get("/app/js/fan.js").text
    assert 'id="upload-hero"' in page and "Upload a clip" in page
    assert "Uploads are closed for now." in script and script.count("if (!UPLOADS_OPEN)") == 3       # tap, drop, challenge
