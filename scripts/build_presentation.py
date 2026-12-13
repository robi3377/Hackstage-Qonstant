#!/usr/bin/env python3
"""Build docs/presentation/Afterglow-presentation.pdf: the product document for the judges.

    python scripts/build_presentation.py                    everything, from a clean demo state (about 5 minutes)
    python scripts/build_presentation.py --keep-state       capture and print again on the state of the last run
    python scripts/build_presentation.py --print-only       only the PDF, from the pictures and numbers that are there
    python scripts/build_presentation.py --team "Team name"  adds a line to the cover
    python scripts/build_presentation.py --pages some/dir   also writes every page as a PNG, to look at

Steps: presentation_state.py (a fresh demo in its own folder, never data/), capture_screens.py (docs/presentation/shots),
presentation_data.py (data.json), then index.html printed to A4 by Chromium.

It stops when a number in the text does not come from data.json, a value or a picture is missing, something does not fit its
page, the document is not 12 to 16 pages, the fonts are not in the file, or the PDF is over 15 MB.

Once: .venv/Scripts/python -m pip install -r docs/presentation/requirements.txt, then .venv/Scripts/python -m playwright install chromium
"""

from __future__ import annotations

import argparse
import mimetypes
import re
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import presentation_state as state

PDF = state.DOCS / "Afterglow-presentation.pdf"
PRINT = state.DOCS / "print"
PAGES = range(12, 17)
MAX_MB = 15
JPEG_QUALITY = 90
HOST = "http://presentation.test"                       # not a server: Chromium gets the files from serve()
PUBLIC = ("docs/presentation/", "frontend/css/", "frontend/fonts/")
NAMES_WITH_DIGITS = re.compile(r"\bC2PA\b|\bc2pa-python\b|\b3D\b")


class TypedNumbers(HTMLParser):
    """Digits in the visible text that are not inside a data-v element."""

    def __init__(self):
        super().__init__()
        self.skip, self.inside, self.found = 0, [], []

    def handle_starttag(self, tag, attrs):
        if tag in ("meta", "link", "img", "rect", "path", "br"):
            return
        self.inside.append((tag, any(k == "data-v" for k, _ in attrs) or tag in ("script", "style", "title")))

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        while self.inside and self.inside.pop()[0] != tag:
            pass

    def handle_data(self, data):
        text = NAMES_WITH_DIGITS.sub("", data)
        if re.search(r"\d", text) and not any(ok for _, ok in self.inside):
            self.found.append(f"line {self.getpos()[0]}: {' '.join(data.split())[:90]}")


def typed_numbers(html: str) -> list[str]:
    parser = TypedNumbers()
    parser.feed(html)
    return parser.found


def jpegs() -> None:
    """The pictures the document uses, as JPEG: Chromium keeps them as they are, and the PDF stays small."""
    from PIL import Image

    PRINT.mkdir(exist_ok=True)
    used = re.findall(r'data-shot="([\w-]+)"', (state.DOCS / "index.html").read_text(encoding="utf-8"))
    for name in sorted(set(used)):
        source = state.SHOTS / f"{name}.png"
        if not source.exists():
            raise SystemExit(f"error: {source.relative_to(state.ROOT)} is missing. Run scripts/capture_screens.py.")
        Image.open(source).convert("RGB").save(PRINT / f"{name}.jpg", quality=JPEG_QUALITY, subsampling=0, optimize=True)


def serve(route) -> None:
    """Files for the page, and only the ones it may use."""
    path = unquote(urlsplit(route.request.url).path).lstrip("/")
    file = (state.ROOT / path).resolve()
    if not path.startswith(PUBLIC) or state.ROOT.resolve() not in file.parents or not file.is_file():
        route.fulfill(status=404, body="")
        return
    route.fulfill(status=200, body=file.read_bytes(), content_type=mimetypes.guess_type(file.name)[0] or "application/octet-stream")


# For every page: what sticks out of it, and the largest empty stretch between its blocks (in mm).
MEASURE = """() => [...document.querySelectorAll('.page')].map((page) => {
  const mm = page.getBoundingClientRect().height / 297, box = page.getBoundingClientRect(), style = getComputedStyle(page);
  const inner = { top: box.top + parseFloat(style.paddingTop), bottom: box.bottom - parseFloat(style.paddingBottom),
    left: box.left + parseFloat(style.paddingLeft), right: box.right - parseFloat(style.paddingRight) };
  const blocks = [...page.children].map((n) => n.getBoundingClientRect());
  const out = [...page.querySelectorAll('*')].filter((n) => { const r = n.getBoundingClientRect();
    return r.width && !n.closest('svg') && (r.bottom > inner.bottom + 1 || r.right > inner.right + 1 || r.left < inner.left - 8); })
    .map((n) => `${n.tagName.toLowerCase()} ${(n.textContent || n.alt || '').trim().slice(0, 40)}`);
  let empty = inner.bottom - blocks[blocks.length - 1].bottom;                        // negative: too long
  blocks.slice(1).forEach((b, i) => { empty = Math.max(empty, b.top - blocks[i].bottom); });
  return { title: (page.querySelector('h1, h2') || {}).textContent, cover: page.classList.contains('cover'), out, empty: Math.round(empty / mm) };
})"""


def print_pdf(team: str, draft: Path | None = None) -> None:
    from playwright.sync_api import sync_playwright

    typed = typed_numbers((state.DOCS / "index.html").read_text(encoding="utf-8"))
    if typed:
        raise SystemExit("error: numbers typed into index.html (they belong in data.json):\n  " + "\n  ".join(typed))
    jpegs()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1000, "height": 1300})
        page.route("**/*", serve)
        page.goto(f"{HOST}/docs/presentation/index.html?print&team={quote(team)}")
        page.wait_for_function("window.ready", timeout=60_000)
        if (ready := page.evaluate("window.ready")) != "yes":
            raise SystemExit(f"error: {ready}")
        page.emulate_media(media="print")
        sheets = page.evaluate(MEASURE)
        for i, sheet in enumerate(sheets, 1):
            print(f"  {i:2}  {sheet['empty']:3} mm empty  {sheet['title']}")
        broken = [f"page {i}: {', '.join(s['out'][:3])}" for i, s in enumerate(sheets, 1) if s["out"]]
        pdf = page.pdf(prefer_css_page_size=True, print_background=True)
        browser.close()
    if broken:
        if draft:
            rasterize(draft, pdf)                       # to see what is wrong; the document itself is not replaced
        raise SystemExit("error: does not fit:\n  " + "\n  ".join(broken))
    PDF.write_bytes(pdf)
    for copy in PRINT.glob("*.jpg"):                     # only needed while printing
        copy.unlink()
    PRINT.rmdir()
    check(len(sheets))


def check(expected: int) -> None:
    import pypdfium2

    doc, size = pypdfium2.PdfDocument(PDF), PDF.stat().st_size / 2 ** 20
    if len(doc) != expected or len(doc) not in PAGES:
        raise SystemExit(f"error: {len(doc)} pages in the PDF, {expected} in the document; it should be {PAGES.start} to {PAGES.stop - 1}.")
    if size > MAX_MB:
        raise SystemExit(f"error: the PDF is {size:.1f} MB, over {MAX_MB} MB.")
    width, height = (round(x / 72 * 25.4) for x in doc[0].get_size())
    if (width, height) != (210, 297):
        raise SystemExit(f"error: the pages are {width} x {height} mm, not A4.")
    fonts = set()
    for page in doc:
        for obj in page.get_objects(filter=[pypdfium2.raw.FPDF_PAGEOBJ_TEXT]):
            font = obj.get_font()
            fonts.add((font.get_base_name(), bool(font.is_embedded)))
    loose = sorted(name for name, embedded in fonts if not embedded)
    if loose or not fonts:
        raise SystemExit(f"error: fonts missing from the file: {', '.join(loose) or 'all'}")
    print(f"{PDF.relative_to(state.ROOT).as_posix()}: {len(doc)} pages, {size:.1f} MB, fonts embedded")


def rasterize(folder: Path, pdf: bytes | Path = PDF) -> None:
    import pypdfium2

    folder.mkdir(parents=True, exist_ok=True)
    for i, page in enumerate(pypdfium2.PdfDocument(pdf), 1):
        page.render(scale=2).to_pil().save(folder / f"page-{i:02}.png")
    print(f"Pages as PNG in {folder}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep-state", action="store_true")
    parser.add_argument("--print-only", action="store_true")
    parser.add_argument("--team", default="")
    parser.add_argument("--pages", type=Path)
    args = parser.parse_args()
    started = time.time()
    if not args.print_only:
        if not args.keep_state:
            state.reset()
        for script in ("capture_screens.py", "presentation_data.py"):
            if subprocess.run([sys.executable, str(state.ROOT / "scripts" / script)], env=state.environment()).returncode:
                return 1
    print_pdf(args.team, args.pages)
    if args.pages:
        rasterize(args.pages)
    print(f"Done in {time.time() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
