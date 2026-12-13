#!/usr/bin/env python3
"""Design lint for Afterglow's frontend: greps our own files for banned patterns.

    python scripts/design_lint.py            -> prints every problem and "N problems"; exit 1 if any

Checks (see "## Design" in CLAUDE.md):
  gradients, backdrop-filter, text-shadow, colored box-shadow (at most one neutral one in all),
  fully round corners (999px / 50% / var(--r-round)) outside the record button and avatars,
  emoji and decorative symbols, banned marketing words, CDN URLs, fonts outside the allowed list,
  looping animations, overshooting (bounce/elastic) easing, alert()/confirm() dialogs, <progress> bars.

Scans frontend/ except the vendored libraries (frontend/vendor/) and the font files, and docs/presentation/.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
PRESENTATION = ROOT / "docs" / "presentation"         # the product document: the same rules, on paper
EXTENSIONS = {".html", ".css", ".js", ".webmanifest"}
SKIP_DIRS = {"vendor", "fonts", "icons"}

# Selectors where a fully round shape is allowed: the record button and avatars.
ROUND_ALLOWED = re.compile(r"record|avatar", re.I)

BANNED_WORDS = ["magic", "magical", "ai-powered", "ai powered", "seamless", "seamlessly", "unlock", "unlocks", "elevate",
                "supercharge", "supercharged", "revolutionize", "revolutionary", "effortless", "effortlessly", "empower",
                "empowers", "let's get started", "sparkle", "sparkles"]
CDN_HOSTS = ["cdn.jsdelivr.net", "unpkg.com", "cdnjs.cloudflare.com", "fonts.googleapis.com", "fonts.gstatic.com",
             "esm.sh", "cdn.skypack.dev", "ajax.googleapis.com", "code.jquery.com", "use.typekit.net"]
ALLOWED_FONTS = {"bricolage grotesque", "schibsted grotesk", "sans-serif", "ui-monospace", "monospace", "inherit",
                 "initial", "unset"}
BANNED_FONTS = ["inter", "roboto", "arial", "open sans", "space grotesk", "helvetica", "segoe ui", "system-ui",
                "-apple-system", "montserrat", "poppins", "lato"]

# Emoji and the decorative symbols that stand in for them (check marks, stars, warning signs, dots).
EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u25A0-\u25FF\u2190-\u2191\u2193-\u21FF\u2300-\u23FF"
    "\uFE0F\u200D\u2022\u00B7]")
# Allowed: → (U+2192, "13 → 12"), – — … “ ” ’ × and ordinary punctuation.

PATTERNS = [
    ("gradient", re.compile(r"(?:repeating-)?(?:linear|radial|conic)-gradient\s*\(", re.I)),
    ("backdrop-filter", re.compile(r"backdrop-filter|backdropFilter", re.I)),
    ("text-shadow", re.compile(r"text-shadow|textShadow", re.I)),
    ("gradient text", re.compile(r"background-clip\s*:\s*text", re.I)),
    ("looping animation", re.compile(r"\binfinite\b|iteration-count\s*:\s*(?!1\b)\d", re.I)),
    ("blocking dialog (show the result inline)", re.compile(r"(?<![\w.])(?:window\.)?(?:alert|confirm|prompt)\s*\(")),
    ("<progress> bar (only the 2px upload line is allowed)", re.compile(r"<progress\b", re.I)),
]


def own_files() -> list[Path]:
    files = []
    for folder in (FRONTEND, PRESENTATION):
        for path in sorted(folder.rglob("*")):
            rel = path.relative_to(folder)
            if path.is_file() and path.suffix in EXTENSIONS and not (set(rel.parts[:-1]) & SKIP_DIRS):
                files.append(path)
    return files


def _is_gray(color: str) -> bool:
    color = color.strip().lower()
    if color in ("black", "white", "transparent", "currentcolor"):
        return True
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", color)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        return max(r, g, b) - min(r, g, b) <= 12
    m = re.fullmatch(r"rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+).*\)", color)
    if m:
        r, g, b = (int(x) for x in m.groups())
        return max(r, g, b) - min(r, g, b) <= 12
    return False


def _shadow_problem(value: str) -> str | None:
    value = value.strip().rstrip(";").strip()
    if value in ("none", "", "inherit", "initial", "unset"):
        return None
    if "var(--" in value and "var(--shadow" not in value:
        return "colored box-shadow (a token color)"
    colors = re.findall(r"#[0-9a-fA-F]{3,6}\b|rgba?\([^)]*\)|\b(?:black|white|transparent)\b", value)
    if not colors:
        return "box-shadow without an explicit neutral color"
    if not all(_is_gray(c) for c in colors):
        return "colored box-shadow"
    return None


def _strip_comments(text: str, suffix: str) -> str:
    """Blank out comments but keep line numbers."""
    def blank(m: re.Match) -> str:
        return re.sub(r"[^\n]", " ", m.group(0))
    if suffix in (".css", ".js"):
        text = re.sub(r"/\*.*?\*/", blank, text, flags=re.S)
    if suffix == ".js":
        text = re.sub(r"(?<![:\"'\\])//[^\n]*", blank, text)
    if suffix == ".html":
        text = re.sub(r"<!--.*?-->", blank, text, flags=re.S)
    return text


def _css_blocks(text: str):
    """Yield (selector, body, line of the body start) for each CSS rule, at any nesting depth."""
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", text):
        yield m.group(1).strip(), m.group(2), text.count("\n", 0, m.start(2)) + 1


def lint_file(path: Path) -> list[tuple[int, str, str]]:
    raw = path.read_text(encoding="utf-8")
    text = _strip_comments(raw, path.suffix)
    lines = text.split("\n")
    problems: list[tuple[int, str, str]] = []

    def add(lineno: int, what: str) -> None:
        snippet = raw.split("\n")[lineno - 1].strip()
        problems.append((lineno, what, snippet[:110]))

    for i, line in enumerate(lines, 1):
        for name, rx in PATTERNS:
            if rx.search(line):
                add(i, name)
        for m in EMOJI.finditer(line):
            add(i, f"emoji or decorative symbol U+{ord(m.group(0)):04X}")
        low = line.lower()
        for word in BANNED_WORDS:
            if re.search(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", low):
                add(i, f'banned word "{word}"')
        for host in CDN_HOSTS:
            if host in low:
                add(i, f"CDN URL ({host}): vendor the file instead")
        for font in BANNED_FONTS:
            if re.search(r"(?<![\w-])" + re.escape(font) + r"(?![\w-])", low) and ("font" in low or "family" in low):
                add(i, f'font not in the allowed list ("{font}")')

    # Declarations: box-shadow, border-radius, font-family (CSS, and inline styles / canvas fonts in JS and HTML).
    shadows = []
    if path.suffix == ".css":
        for selector, body, start in _css_blocks(text):
            for d in re.finditer(r"([\w-]+)\s*:\s*([^;]+)", body):
                prop, value = d.group(1).lower(), d.group(2)
                lineno = start + body.count("\n", 0, d.start())
                if prop == "box-shadow":
                    why = _shadow_problem(value)
                    if why:
                        add(lineno, why)
                    elif value.strip() != "none":
                        shadows.append(lineno)
                if prop in ("border-radius", "border-top-left-radius", "border-top-right-radius",
                            "border-bottom-left-radius", "border-bottom-right-radius"):
                    if re.search(r"999|9999|50%|100%|var\(--r-round\)", value) and not ROUND_ALLOWED.search(selector):
                        add(lineno, f"fully round corners outside the record button and avatars ({selector[:40]})")
                if prop == "font-family":
                    for fam in value.split(","):
                        fam = fam.strip().strip("\"'").lower()
                        if fam and not fam.startswith("var(") and fam not in ALLOWED_FONTS:
                            add(lineno, f'font not in the allowed list ("{fam}")')
                if prop == "font" and re.search(r"[\"']", value):
                    for fam in re.findall(r"[\"']([^\"']+)[\"']", value):
                        if fam.lower() not in ALLOWED_FONTS:
                            add(lineno, f'font not in the allowed list ("{fam}")')
                if prop in ("transition-timing-function", "animation-timing-function", "transition", "animation"):
                    for bez in re.findall(r"cubic-bezier\(([^)]*)\)", value):
                        nums = [float(x) for x in bez.split(",")]
                        if len(nums) == 4 and (nums[1] < 0 or nums[1] > 1 or nums[3] < 0 or nums[3] > 1):
                            add(lineno, "overshooting (bounce/elastic) easing")
    else:
        for i, line in enumerate(lines, 1):
            for m in re.finditer(r"(?:box-shadow|boxShadow)\s*[:=]\s*[\"'`]?([^;\"'`]+)", line):
                why = _shadow_problem(m.group(1))
                if why:
                    add(i, why)
                elif m.group(1).strip() != "none":
                    shadows.append(i)
            for m in re.finditer(r"(?:border-radius|borderRadius)\s*[:=]\s*[\"'`]?([^;\"'`]+)", line):
                if re.search(r"999|50%|100%", m.group(1)) and not ROUND_ALLOWED.search(line):
                    add(i, "fully round corners outside the record button and avatars")
            for m in re.finditer(r"font(?:-family|Family)?\s*[:=]\s*[\"'`]([^\"'`]*)[\"'`]", line):
                for fam in re.findall(r"\"([^\"]+)\"", m.group(1)):
                    if fam.lower() not in ALLOWED_FONTS:
                        add(i, f'font not in the allowed list ("{fam}")')
    return problems, shadows


def main() -> int:
    total = 0
    all_shadows: list[tuple[Path, int]] = []
    for path in own_files():
        problems, shadows = lint_file(path)
        all_shadows += [(path, s) for s in shadows]
        for lineno, what, snippet in problems:
            total += 1
            print(f"{path.relative_to(ROOT).as_posix()}:{lineno}: {what}: {snippet}")
    if len(all_shadows) > 1:                      # at most one neutral shadow: the swipe card while dragged
        for path, lineno in all_shadows[1:]:
            total += 1
            print(f"{path.relative_to(ROOT).as_posix()}:{lineno}: more than one shadow in the UI (only the dragged "
                  "swipe card may have one)")
    print(f"{total} problem{'' if total == 1 else 's'} in {len(own_files())} files")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
