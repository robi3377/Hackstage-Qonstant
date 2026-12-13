#!/usr/bin/env python3
"""Screenshots of every important screen, for docs/presentation.

    python scripts/capture_screens.py                  every screen (needs a fresh state: presentation_state.py --reset)
    python scripts/capture_screens.py --only venue     only the groups named: fan, review, artist, brand, organizer, venue, report, qr

Phone screens are 390x844, laptop screens 1440x900 cropped to the page's column, all at twice the pixels, saved as PNG in
docs/presentation/shots/. The "fan" group plays AG-DEMO-0002 from the ticket to the recap and can run once per state: it is the
real flow (sign up, take a challenge, upload with a dropped connection, Moment Scan, points, recap). Everything else only looks,
or undoes what it did.

Each screen waits until fonts, charts and video frames are there and two pictures in a row are the same. A screen that shows an
error, "Loading", or an empty block stops the script.
"""

from __future__ import annotations

import argparse
import json
import math
import secrets
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

import presentation_state as state

PHONE = {"width": 390, "height": 844}
LAPTOP = {"width": 1440, "height": 900}
GROUPS = ["fan", "review", "artist", "brand", "organizer", "venue", "report", "qr"]
ACCOUNT = state.DATA_DIR / "presentation-fan.json"         # the fan's random password, for a second run on the same state
UPLOAD_KBPS = 700
BANNER_SPOT = {"x": 25.0, "y": 2.0, "facing_deg": 180.0}     # the stage wall right of the screen: where the Quilla banner is tried
CLOSE_UP = {"width": 560, "height": 1100}                     # a narrow window: the venue plan with larger labels, for print

PROBLEMS = """() => {
  const shown = (n) => n.offsetParent !== null && n.getClientRects().length;
  const bad = [];
  document.querySelectorAll('.empty, [data-tone="error"], .form-error').forEach((n) => {
    if (shown(n) && n.textContent.trim()) bad.push(n.textContent.trim()); });
  const text = document.body.innerText;
  (text.match(/(Could not|Loading|Running the|did not load|went wrong|You're offline|undefined|NaN|\\bnull\\b)[^\\n]*/g) || []).forEach((t) => bad.push(t));
  document.querySelectorAll('canvas').forEach((c) => {
    if (!shown(c)) return;
    const px = c.width > 1 && c.height > 1 ? c.getContext('2d').getImageData(0, 0, c.width, c.height).data : [];
    let ink = 0;
    for (let i = 3; i < px.length; i += 4) if (px[i]) ink += 1;
    if (ink < 400) bad.push(`a blank chart: ${c.getAttribute('aria-label') || c.parentElement.id}`); });
  document.querySelectorAll('img').forEach((i) => { if (shown(i) && !(i.complete && i.naturalWidth)) bad.push('a picture that did not load: ' + i.src); });
  document.querySelectorAll('video').forEach((v) => { if (shown(v) && v.readyState < 2) bad.push('a video without a frame'); });
  return [...new Set(bad)];
}"""

# The pictures must not depend on this computer's Wi-Fi: the app's own "signal drop" button is the only way to be offline here.
ALWAYS_ONLINE = """
  Object.defineProperty(navigator, 'onLine', { get: () => true });
  window.addEventListener('offline', (e) => e.stopImmediatePropagation(), true);
  try {                                                  // not the first visit, and uploading open (js/fan.js)
    localStorage.setItem('afterglow.welcomed', '1');
    localStorage.setItem('afterglow.uploads', 'open');
  } catch (_) { /* about:blank */ }
"""

SETTLE_VIDEO = """async (at) => {
  const wait = (v, event) => new Promise((ok) => { v.addEventListener(event, ok, { once: true }); setTimeout(ok, 4000); });
  for (const v of document.querySelectorAll('video')) {
    if (v.offsetParent === null) continue;
    v.pause(); v.muted = true;
    if (v.readyState < 1) { v.load(); await wait(v, 'loadedmetadata'); }
    const t = Math.min(at, Math.max(0, (v.duration || 1) - 0.2));
    if (Math.abs(v.currentTime - t) > 0.01) { v.currentTime = t; await wait(v, 'seeked'); }
    v.pause();
  }
  await document.fonts.ready;
}"""


class Shots:
    def __init__(self, page: Page):
        self.page, self.errors = page, []
        page.add_init_script(ALWAYS_ONLINE)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)

    def save(self, name: str, *, clip: dict | None = None, video_at: float = 1.6, settle: bool = True) -> None:
        """One settled, checked screenshot. clip: CSS pixels from the top of the page (which is not scrolled then)."""
        if settle:
            self.page.evaluate(SETTLE_VIDEO, video_at)
        options = {"animations": "disabled", "caret": "hide", **({"clip": clip} if clip else {})}
        last, picture = None, b""
        for _ in range(12):
            picture = self.page.screenshot(**options)
            if not settle or picture == last:
                break
            last = picture
            self.page.wait_for_timeout(350)
        else:
            raise SystemExit(f"error: {name}: the screen keeps changing.")
        bad = self.page.evaluate(PROBLEMS) + self.errors
        if bad:
            state.SHOTS.joinpath("failed.png").write_bytes(picture)
            raise SystemExit(f"error: {name}: the screen shows {bad} (docs/presentation/shots/failed.png)")
        path = state.SHOTS / f"{name}.png"
        path.write_bytes(picture)
        print(f"  {path.name}", flush=True)

    # -- laptop pages ------------------------------------------------------------------------------
    def open(self, place: str, ready: str) -> None:
        """A tab of the dashboard, loaded: ready is a CSS selector that only exists with data."""
        self.page.set_viewport_size(LAPTOP)
        self.page.goto(f"{state.BASE}/app/dashboard.html#{place}")
        self.page.reload()
        self.page.wait_for_function("document.querySelector('#updated').textContent !== '' && !document.body.classList.contains('refreshing')",
                                    timeout=90_000)
        self.page.wait_for_selector(ready, timeout=60_000)
        # As tall as the page, so that nothing is resized (and no chart redrawn) while the picture is taken.
        self.page.set_viewport_size({"width": LAPTOP["width"],
                                     "height": max(LAPTOP["height"], self.page.evaluate("document.documentElement.scrollHeight"))})
        self.page.wait_for_timeout(600)

    def column(self, top: str | None = None, bottom: str | None = None, *, pad: int = 24, x: int | None = None,
               width: int | None = None) -> dict:
        """The page's column, from the top of one element to the bottom of another (default: from the role bar to the foot)."""
        box = self.page.evaluate("""([top, bottom]) => {
          const at = (sel) => { const r = document.querySelector(sel).getBoundingClientRect(); return [r.top + scrollY, r.bottom + scrollY]; };
          const main = document.querySelector('main').getBoundingClientRect();
          return { x: main.left, width: main.width, y0: top ? at(top)[0] : 0, y1: bottom ? at(bottom)[1] : at('.dash-foot')[0] }; }""",
                                 [top, bottom])
        y0 = max(0, box["y0"] - (pad if top else 0))
        return {"x": box["x"] if x is None else x, "y": y0, "width": box["width"] if width is None else width,
                "height": box["y1"] + (pad if bottom else -8) - y0}


# ---------------------------------------------------------------------------
# The fan, on a phone
# ---------------------------------------------------------------------------
def fan_videos() -> list[Path]:
    """Four clips for the fan to upload: AI-generated demo clips, cut again so they are new files. The first one is large
    enough to watch it upload."""
    out = state.DATA_DIR / "presentation-clips"
    out.mkdir(exist_ok=True)
    sources = {"IMG_2041.mp4": "kling_20261212_VIDEO_realistic__1132_0.mp4", "IMG_2042.mp4": "kling_20261211_VIDEO_vertical_h_4329_0.mp4",
               "IMG_2043.mp4": "kling_20261212_VIDEO_vertical_h_1129_0.mp4", "IMG_2044.mp4": "kling_20261212_VIDEO_realistic__1122_0.mp4"}
    for i, (name, source) in enumerate(sources.items()):
        if (out / name).exists():
            continue
        rate = ["-b:v", "11M", "-minrate", "11M", "-maxrate", "11M", "-bufsize", "11M", "-x264-params", "nal-hrd=cbr"] if i == 0 else ["-crf", "21"]
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "0.1", "-i", str(state.DATA_DIR / "ingest" / source), "-map_metadata", "-1",
                        "-c:v", "libx264", "-preset", "fast", *rate, "-c:a", "aac", str(out / name)], check=True)
    return [out / n for n in sources]


def login(page: Page) -> None:
    """Back in as the fan of an earlier run."""
    account = json.loads(ACCOUNT.read_text(encoding="utf-8"))
    res = state.api("POST", "/api/fanlink/login", {"ticket_code": account["ticket"], "password": account["password"]})
    page.goto(f"{state.BASE}/app/")
    page.evaluate("""([t, me]) => { localStorage.setItem('afterglow.token', t); localStorage.setItem('afterglow.me', JSON.stringify(me)); }""",
                  [res["token"], res["fan"]])
    page.goto(f"{state.BASE}/app/?again")
    page.wait_for_selector("#view-home:not([hidden])")


def capture_fan(browser) -> None:
    ctx = browser.new_context(viewport=PHONE, device_scale_factor=2, is_mobile=True, has_touch=True, reduced_motion="reduce",
                              service_workers="block", color_scheme="dark")
    page = ctx.new_page()
    page.set_default_timeout(60_000)
    shots = Shots(page)
    shots.errors = Quiet()                              # the service worker is blocked on purpose and says so
    first_time = not ACCOUNT.exists()
    if first_time:
        play_onboarding(page, shots)
        play_uploads(page, shots, ctx)
    else:
        login(page)
        print("  (the fan exists already: onboarding and upload keep their pictures)")

    # My clips: what each clip earned and why, then one Moment Scan record.
    page.click("#tab-clips")
    page.wait_for_selector("#clips .clip-points")
    if page.locator("#recap video").count() == 0:
        page.get_by_role("button", name="Make my recap").click()
        page.wait_for_selector("#recap video", timeout=240_000)
    page.evaluate("window.scrollTo(0, 0)")
    shots.save("fan-06-clips")
    clip = page.locator("#clips > li").filter(has_text="challenge").first
    clip.locator("details.clip-more > summary").click()
    clip.locator(".scan details > summary").click()
    page.evaluate("(n) => window.scrollTo(0, n.getBoundingClientRect().top + scrollY - 64)", clip.element_handle())
    shots.save("fan-07-moment-scan")
    page.evaluate("window.scrollTo(0, document.querySelector('#recap-title').getBoundingClientRect().top + scrollY - 72)")
    shots.save("fan-09-recap", video_at=3.0)

    page.click("#tab-board")
    page.wait_for_selector("#board tr.you, #board-me tr.you, #board-me table")
    page.evaluate("window.scrollTo(0, 0)")
    shots.save("fan-08-leaderboard")

    page.click("#tab-film")
    page.wait_for_selector("#rewards .reward-row")
    page.evaluate("window.scrollTo(0, document.querySelector('#rewards-title').getBoundingClientRect().top + scrollY - 72)")
    shots.save("fan-10-rewards")
    box = page.locator("#rewards").bounding_box()
    shots.save("fan-13-reward-list", clip={"x": 0, "y": box["y"] - 1, "width": 390, "height": box["height"] + 2})
    ctx.close()


class Quiet(list):
    """Console errors, without the one about the blocked service worker."""

    def append(self, text: str) -> None:
        if "Service Worker" not in text:
            super().append(text)


def play_onboarding(page: Page, shots: Shots) -> None:
    password = secrets.token_urlsafe(12)
    page.goto(f"{state.BASE}/app/")
    form = page.locator("#form-signup")
    form.locator("[name=zone] option").nth(1).wait_for(state="attached")
    form.locator("[name=ticket_code]").fill(state.DEMO_TICKET)
    form.locator("[name=password]").fill(password)
    form.locator("[name=birth_year]").fill("1999")
    form.locator("[name=zone]").select_option("Back-Left")
    page.evaluate("() => { document.activeElement.blur(); window.scrollTo(0, 0); }")
    shots.save("fan-01-ticket")
    form.locator("button[type=submit]").click()
    page.wait_for_selector("#levels input")
    ACCOUNT.write_text(json.dumps({"ticket": state.DEMO_TICKET, "password": password}), encoding="utf-8")
    page.locator("#levels input[value=artist_license]").check()
    page.locator("#board-choice input[value=anonymous]").check()
    page.evaluate("() => { document.activeElement.blur(); window.scrollTo(0, 0); }")
    shots.save("fan-02-passport")
    page.click("#passport-submit")
    page.wait_for_selector("#view-first:not([hidden])")
    shots.save("fan-03-first-challenge")
    page.click("#first-take")
    page.wait_for_selector("#my-challenges li")
    page.wait_for_selector("#challenges li")
    page.evaluate("window.scrollTo(0, 0)")
    shots.save("fan-04-film")
    box = page.locator("#mine-section").bounding_box()
    shots.save("fan-12-challenge", clip={"x": 0, "y": box["y"] + 20, "width": 390, "height": box["height"] - 40})


def play_uploads(page: Page, shots: Shots, ctx) -> None:
    videos = fan_videos()
    # The first clip, for the challenge, over a slow line that drops once.
    slow = ctx.new_cdp_session(page)
    slow.send("Network.enable")
    slow.send("Network.emulateNetworkConditions", {"offline": False, "latency": 40, "downloadThroughput": -1,
                                                   "uploadThroughput": UPLOAD_KBPS * 1024})
    percent = "(+(document.querySelector('#queue .q-status')?.textContent.match(/^(\\d+)%/)?.[1] ?? -1))"
    page.set_input_files("#file-capture", str(videos[0]))
    page.wait_for_function(f"{percent} >= 45")
    page.get_by_role("button", name="Simulate a signal drop").click()
    page.wait_for_function("document.querySelector('#queue .q-note').textContent.startsWith('Connection back')", timeout=60_000)
    page.wait_for_function(f"{percent} >= 58")
    page.evaluate("window.scrollTo(0, 0)")
    shots.save("fan-05-upload", settle=False)
    slow.send("Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1})
    uploaded(page, 1)
    for i, (video, song) in enumerate(zip(videos[1:], ("Neon Ferry", "Low Orbit Love", "Glass Tide")), start=2):
        page.click("#tab-film")
        page.select_option("#filmed-at", song)
        page.set_input_files("#file-capture", str(video))
        uploaded(page, i)


def uploaded(page: Page, n: int) -> None:
    """Until the fan's n-th clip went through Moment Scan and the Clip Passport."""
    page.wait_for_function("""async (n) => {
      const res = await fetch('/api/me/clips', { headers: { Authorization: 'Bearer ' + localStorage.getItem('afterglow.token') } });
      const clips = await res.json();
      return clips.length >= n && clips.every((c) => c.status === 'available'); }""", arg=n, timeout=180_000, polling=1000)
    page.wait_for_timeout(2500)                          # the challenge and the points follow a moment later


# ---------------------------------------------------------------------------
# Clip Review, on the artist's phone
# ---------------------------------------------------------------------------
def capture_review(browser) -> None:
    before = state.api("GET", "/api/artist/preferences")["n_decisions"]
    ctx = browser.new_context(viewport=PHONE, device_scale_factor=2, reduced_motion="reduce", service_workers="block")
    page = ctx.new_page()
    shots = Shots(page)
    page.goto(f"{state.BASE}/app/review.html")
    page.wait_for_selector(".review-card[data-pos='0'] video")
    page.wait_for_timeout(800)
    page.evaluate(SETTLE_VIDEO, 2.2)
    card = page.locator(".review-card[data-pos='0']").bounding_box()
    x, y = card["x"] + card["width"] * 0.4, card["y"] + card["height"] * 0.55
    page.mouse.move(x, y)
    page.mouse.down()
    for step in range(1, 12):
        page.mouse.move(x + step * 11, y - step)
    page.wait_for_timeout(150)
    shots.save("review-01-like", settle=False)
    page.mouse.move(x, y, steps=8)                       # back to the middle: no decision
    page.mouse.up()
    page.wait_for_timeout(500)

    page.click("#nope")
    page.wait_for_selector("#sheet.open")
    for reason in page.locator("#reasons button").all()[:2]:
        reason.click()
    page.mouse.move(380, 480)                            # no hover on a phone
    page.wait_for_timeout(400)
    shots.save("review-02-reasons", video_at=2.2)
    page.click("#sheet-skip")                            # nothing is kept ...
    page.wait_for_timeout(300)
    page.click("#undo")                                  # ... and the "No" is taken back
    page.wait_for_timeout(800)
    ctx.close()
    after = state.api("GET", "/api/artist/preferences")["n_decisions"]
    if after != before:
        raise SystemExit(f"error: the review screens left {after - before} decisions behind.")


# ---------------------------------------------------------------------------
# The laptop
# ---------------------------------------------------------------------------
def laptop(browser) -> tuple:
    ctx = browser.new_context(viewport=LAPTOP, device_scale_factor=2, reduced_motion="reduce", service_workers="block")
    page = ctx.new_page()
    page.set_default_timeout(60_000)
    return ctx, page, Shots(page)


def capture_artist(browser) -> None:
    ctx, page, shots = laptop(browser)
    shots.open("artist/review", "#review-top table")
    shots.save("artist-01-review", clip=shots.column())
    shots.save("artist-07-taste", clip=shots.column("#prefs-title", "#review-top"))
    shots.open("artist/style", "#pair video")
    shots.save("artist-02-style-dna", clip=shots.column(), video_at=4.0)
    shots.save("artist-08-pair", clip=shots.column(".studio-grid", "#pair", pad=14), video_at=4.0)
    shots.save("artist-03-dots", clip=shots.column("#dna", "#dna", pad=12, **rect(page, "#dna", 12)), video_at=4.0)
    shots.open("artist/make", "#studio-songs table")
    shots.save("artist-04-make", clip=shots.column())
    shots.open("artist/posts", "#player video")
    page.wait_for_selector("#posts table")
    shots.save("artist-05-posts", clip=shots.column(), video_at=4.0)
    shots.save("artist-09-ranked", clip=shots.column("#posts", "#posts tbody tr:nth-child(3)", pad=10), video_at=4.0)
    shots.save("artist-06-privacy-guard", clip=shots.column("#player", "#player", pad=16), video_at=4.0)
    ctx.close()


def rect(page: Page, selector: str, pad: int = 0) -> dict:
    """x and width of an element, for column()."""
    box = page.locator(selector).bounding_box()
    return {"x": box["x"] - pad, "width": box["width"] + 2 * pad}


def capture_brand(browser) -> None:
    ctx, page, shots = laptop(browser)
    shots.open("brand/exposure", "#brand-song-chart canvas")
    shots.save("brand-01-exposure", clip=shots.column())
    shots.save("brand-06-charts", clip=shots.column("#sponsor-lead", "#brand-zone-chart", pad=12))
    shots.open("brand/frame", "#brand-position-chart canvas")
    shots.save("brand-02-frame", clip=shots.column())
    shots.save("brand-07-in-frame", clip=shots.column("#brand-position-title", "#brand-position-chart"))
    # Not captured: the Placement tab. Its table writes "null" for a zone hidden by k-anonymity (known issue, docs/PROGRESS.md).
    shots.open("brand/challenges", "#sponsored table")
    shots.save("brand-04-challenges", clip=shots.column())
    ctx.close()


def capture_organizer(browser) -> None:
    ctx, page, shots = laptop(browser)
    shots.open("organizer/live", "#crowd-bars canvas")
    page.wait_for_function("document.querySelector('#crowd-lead').textContent.includes('minute ago')")
    page.wait_for_function("Number((document.querySelector('#crowd-clock').textContent.match(/:(\\d\\d)/) || [])[1]) >= 20")
    page.click("#crowd-pause")
    page.mouse.move(5, 5)
    shots.save("organizer-01-live", clip=shots.column())
    shots.save("organizer-08-crowd", clip=shots.column("#crowd-lead", ".crowd-split", pad=10))
    shots.open("organizer/show", "#energy-chart canvas")
    shots.save("organizer-02-show", clip=shots.column())
    shots.save("organizer-07-energy", clip=shots.column("#energy-title", "#energy-chart", pad=14))
    shots.open("organizer/gaps", "#gaps table")
    page.wait_for_function("document.querySelector('#matcher-tiles').textContent.includes('matcher closed')", timeout=180_000)
    shots.save("organizer-03-gaps", clip=shots.column(None, "#gaps"))
    shots.save("organizer-09-gap-list", clip=shots.column("#gaps-title", "#gaps .more", pad=12))
    shots.save("organizer-04-matcher", clip=shots.column("#matcher-title", "#sim-chart"))
    shots.open("organizer/fans", "#funnel canvas")
    shots.save("organizer-05-fans", clip=shots.column(None, "#funnel"))
    shots.open("organizer/scan", "#scan table")
    shots.save("organizer-06-scan", clip=shots.column())
    ctx.close()


def capture_venue(browser) -> None:
    """The plan in four states: the whole tab on the laptop, then close-ups. A banner is moved and put back; nothing is saved."""
    ctx, page, shots = laptop(browser)
    shots.open("organizer/venue", "#venue-walls canvas")
    shots.save("venue-00-tab", clip=shots.column())

    page.set_viewport_size(CLOSE_UP)
    page.wait_for_timeout(500)
    page.set_viewport_size({**CLOSE_UP, "height": page.evaluate("document.documentElement.scrollHeight")})
    page.wait_for_timeout(500)
    plan = lambda: shots.column("#venue-plan", "#venue-plan", pad=12)   # noqa: E731
    shots.save("venue-01-walls", clip=plan())
    page.check("#layer-positions")
    page.uncheck("#layer-walls")
    shots.save("venue-02-positions", clip=plan())

    # A clip with a frame: one of the AI-generated ones.
    clip = None
    for i, p in enumerate(state.api("GET", "/api/venue/viewpoints")["viewpoints"]):
        hits = state.api("GET", f"/api/venue/clips/{p['clip_id']}/hits")
        if hits["source"] == "ai_generated" and hits["thumb_url"] and len(hits["hits"]) > 2:
            clip = i
            break
    if clip is None:
        raise SystemExit("error: no AI-generated clip on the venue plan.")
    page.check("#layer-saw")
    page.locator(f'.v-dot[data-i="{clip}"]').dispatch_event("focus")       # as with the keyboard: that exact dot
    page.wait_for_selector("#venue-panel img")
    page.wait_for_timeout(300)
    shots.save("venue-03-clip", clip=shots.column("#venue-layout", "#venue-layout", pad=12))

    page.uncheck("#layer-positions")
    page.check("#layer-walls")
    page.wait_for_timeout(300)
    grab = page.locator('.v-banner[data-sponsor="quilla"] .v-grab').bounding_box()
    x, y = grab["x"] + grab["width"] / 2, grab["y"] + grab["height"] / 2
    before = page.inner_text("#venue-live")
    page.mouse.move(x, y)
    page.mouse.down()
    box = page.locator("#venue-plan svg").bounding_box()
    target = box["x"] + (BANNER_SPOT["x"] + 1) * box["width"] / 42
    for i in range(1, 13):
        page.mouse.move(x + (target - x) * i / 12, y + math.sin(i / 12 * math.pi) * 5)
        page.wait_for_timeout(40)
    page.wait_for_function("(old) => document.querySelector('#venue-live').textContent !== old && document.querySelector('#venue-live .key')", arg=before)
    page.wait_for_timeout(600)
    shots.save("venue-04-banner", settle=False, clip=shots.column("#venue-plan", "#venue-plan", pad=12))
    shots.save("venue-05-estimate", settle=False, clip=shots.column(".venue-live", ".venue-live", pad=8))
    page.keyboard.press("Escape")
    page.mouse.up()
    page.wait_for_timeout(500)
    state.api("DELETE", "/api/venue/planned")
    ctx.close()
    if any(b["kind"] == "planned" for b in state.api("GET", "/api/venue")["banners"]):
        raise SystemExit("error: the venue plan kept a moved banner.")


def capture_report(browser) -> None:
    """The first two pages of the printable sponsor report, as they print."""
    import pypdfium2

    ctx, page, shots = laptop(browser)
    page.goto(f"{state.BASE}/app/report.html?sponsor=zentrix")
    page.wait_for_selector("body[data-ready='1']")
    page.evaluate("document.fonts.ready")
    page.wait_for_timeout(600)
    bad = page.evaluate(PROBLEMS)
    if [b for b in bad if "can be shown yet" not in b] or shots.errors:
        raise SystemExit(f"error: the report shows {bad + shots.errors}")
    pdf = page.pdf(prefer_css_page_size=True, print_background=True)
    ctx.close()
    doc = pypdfium2.PdfDocument(pdf)
    for i, name in enumerate(("brand-05-report", "brand-08-report-2")):
        doc[i].render(scale=2.5).to_pil().save(state.SHOTS / f"{name}.png")
        print(f"  {name}.png (page {i + 1} of {len(doc)})", flush=True)


def capture_qr(browser) -> None:
    ctx, page, shots = laptop(browser)
    shots.errors = Quiet()
    page.goto(f"{state.BASE}/app/")
    page.wait_for_selector("[data-join] svg")
    shots.save("fan-11-join", clip={"x": 200, "y": 0, "width": 1040, "height": 900})
    box = page.locator(".auth-join").bounding_box()
    shots.save("fan-14-code", clip={"x": box["x"] - 24, "y": box["y"] - 14, "width": box["width"] + 48, "height": 352})
    ctx.close()


def capture(groups: list[str]) -> None:
    state.SHOTS.mkdir(parents=True, exist_ok=True)
    state.SHOTS.joinpath("failed.png").unlink(missing_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for group in GROUPS:
            if group in groups:
                print(group, flush=True)
                globals()[f"capture_{group}"](browser)
        browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="+", choices=GROUPS, default=GROUPS)
    args = parser.parse_args()
    started = time.time()
    with state.server():
        capture(args.only)
    print(f"Captured in {time.time() - started:.0f} s: {state.SHOTS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
