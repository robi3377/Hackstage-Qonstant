"""Design foundation (stage 5a): the design lint, the vendored libraries, and no CDN at runtime."""

import re

from fastapi.testclient import TestClient

from app import config
from app.main import app
from conftest import load_script


def test_design_lint_finds_no_problems_in_the_frontend(capsys):
    lint = load_script("design_lint")
    assert lint.main() == 0
    assert capsys.readouterr().out.strip().startswith("0 problems")


def test_design_lint_catches_banned_patterns(tmp_path):
    lint = load_script("design_lint")
    css = tmp_path / "bad.css"
    css.write_text(".hero { background: linear-gradient(90deg, #f0f, #0ff); }\n"
                   ".tag { border-radius: 999px; box-shadow: 0 0 12px #ff6b57; }\n"
                   ".avatar { border-radius: 50%; }\n"
                   ".t { font-family: Inter, sans-serif; text-shadow: 0 1px 2px #000; }\n", encoding="utf-8")
    js = tmp_path / "bad.js"
    js.write_text('toast("Magic! \u2728");\nalert("Saved");\nconst s = "https://cdn.jsdelivr.net/npm/x";\n', encoding="utf-8")
    found = {what.split(" (")[0].split(" U+")[0] for path in (css, js) for _, what, _ in lint.lint_file(path)[0]}
    assert {"gradient", "colored box-shadow", "text-shadow", "emoji or decorative symbol", 'banned word "magic"',
            "blocking dialog", "CDN URL"} <= found
    assert any(w.startswith("fully round corners") for w in found)          # .tag, not .avatar
    assert any(w.startswith("font not in the allowed list") for w in found)
    round_lines = [ln for ln, what, _ in lint.lint_file(css)[0] if what.startswith("fully round")]
    assert round_lines == [2]


def test_pages_load_only_local_files():
    with TestClient(app) as client:
        for page in ("/app/", "/app/dashboard.html", "/app/review.html", "/app/report.html"):
            html = client.get(page).text
            refs = re.findall(r'(?:src|href)="([^"]+)"', html)
            assert not [r for r in refs if r.startswith(("http:", "https:", "//"))], page
            for ref in refs:
                if ref.endswith((".js", ".css", ".woff2", ".png", ".webmanifest")):
                    assert client.get("/app/" + ref).status_code == 200, ref
    vendored = ["vendor/chart.js/chart.umd.min.js", "vendor/lucide/lucide.min.js", "vendor/motion/motion.js",
                "vendor/qrcode-generator/qrcode.js"]
    assert all((config.FRONTEND_DIR / v).stat().st_size > 10_000 for v in vendored)
    assert len(list((config.FRONTEND_DIR / "fonts").glob("*.woff2"))) == 4


ROLES = ["fan", "artist", "brand", "organizer"]


def test_every_page_has_the_four_roles_at_the_top_each_with_its_own_color():
    with TestClient(app) as client:
        pages = {"fan": client.get("/app/").text, "artist": client.get("/app/review.html").text}
        pages["dashboard"] = client.get("/app/dashboard.html").text
        tokens = client.get("/app/css/tokens.css").text
    for name, html in pages.items():
        assert re.findall(r'data-go="(\w+)"', html) == ROLES, name
        assert html.index('class="roles"') < html.index("<main"), name
    assert 'data-role="fan"' in pages["fan"] and 'data-role="artist"' in pages["artist"]
    assert re.search(r'data-go="fan" aria-current="page"', pages["fan"])
    colors = {r: re.search(rf"--{r}: (#[0-9a-f]{{6}});", tokens).group(1) for r in ROLES}
    assert len(set(colors.values())) == 4 and colors["brand"] == "#ffffff"
    assert all(f'[data-role="{r}"] {{ --accent: var(--{r});' in tokens for r in ROLES[1:])      # the fan's is the default


def test_each_role_has_its_tools_in_tabs():
    with TestClient(app) as client:
        html = client.get("/app/dashboard.html").text
        script = client.get("/app/js/dashboard.js").text
    views = re.findall(r'role="tab" id="tab-\w+-\w+" data-view="(\w+)/(\w+)"', html)
    by_role = {r: [v for role, v in views if role == r] for r in ROLES[1:]}
    assert by_role == {"artist": ["review", "style", "make", "posts"], "brand": ["exposure", "frame", "placement", "challenges"],
                       "organizer": ["live", "show", "gaps", "fans", "venue", "scan"]}
    for role, names in by_role.items():
        assert f"{role}: [" + ", ".join(f'"{n}"' for n in names) + "]" in script, role       # the script knows the same tabs
        for i, name in enumerate(names):
            tag = re.search(rf'<div id="view-{role}-{name}"[^>]*>', html).group(0)
            assert f'aria-labelledby="tab-{role}-{name}"' in tag and (" hidden>" in tag) == (i > 0)
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    for block in ("review-go", "pair", "studio-songs", "posts", "brand-pick", "brand-song-chart", "brand-zone-chart", "brand-report",
                  "sponsored-form", "crowd-plan", "energy-chart", "gaps", "sim-chart", "funnel", "fan-board", "venue-plan", "scan"):
        assert block in ids, block


def test_no_page_shows_a_raw_error():
    """Errors reach people as one sentence (UI.problem or the API's own words), never as a status code,
    an address or an exception's text."""
    raw = re.compile(r"\$\{err\.message\}|\$\{e\.message\}|returned \$\{|answered \$\{|status\(e\.message|"
                     r"went wrong \(\$\{")
    for path in (config.FRONTEND_DIR / "js").glob("*.js"):
        assert not raw.search(path.read_text(encoding="utf-8")), path.name


def test_connect_gives_an_address_for_phones():
    with TestClient(app) as client:
        body = client.get("/api/connect").json()
    assert body["base_url"].startswith("http")
    assert isinstance(body["lan"], bool)
    assert {"name": "Fan page", "path": "/app/"} in body["pages"]
