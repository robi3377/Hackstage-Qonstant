#!/usr/bin/env python3
"""The demo state behind docs/presentation: a fresh demo in its own data folder, served on its own port.

Used by capture_screens.py, presentation_data.py and build_presentation.py. The project's data/ folder and a server you
may have running on port 8000 are never touched: reset_demo.sh runs with AFTERGLOW_DATA_DIR set to a folder in the
system's temp directory (AFTERGLOW_PRESENTATION_DIR to choose another).

    python scripts/presentation_state.py --reset     rebuild the state and stop (about 3 minutes)
    python scripts/presentation_state.py --serve     serve the state until Ctrl+C, to look at it in a browser

reset() does: reset_demo.sh --mock, then through the API: variants for every song with clips, 10 simulated review decisions,
5 Style DNA choices and 4 live demo steps. The fan's own part (AG-DEMO-0002) is played in the browser by capture_screens.py.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "presentation"
SHOTS = DOCS / "shots"
DATA_DIR = Path(os.environ.get("AFTERGLOW_PRESENTATION_DIR") or Path(tempfile.gettempdir()) / "afterglow-presentation")
PORT = int(os.environ.get("AFTERGLOW_PRESENTATION_PORT") or 8020)
BASE = f"http://127.0.0.1:{PORT}"
DEMO_TICKET = "AG-DEMO-0002"
CHOICES = 5
TICKS = 4
REVIEW_DECISIONS = 10


def environment() -> dict:
    env = dict(os.environ)
    env.update({"AFTERGLOW_DATA_DIR": str(DATA_DIR), "AFTERGLOW_PORT": str(PORT), "AFTERGLOW_SCAN_MODE": "mock",
                "AFTERGLOW_HOST": "127.0.0.1",         # the QR code then holds no address of the network this runs on
                "AFTERGLOW_HIDE_TEST_CLIPS": "1", "PYTHONIOENCODING": "utf-8"})
    return env


def api(method: str, path: str, body: dict | None = None, timeout: float = 120):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read() or b"null")
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"{method} {path}: {err.code} {err.read().decode('utf-8', 'replace')[:300]}") from None


@contextlib.contextmanager
def server():
    """The app on PORT with the presentation's data folder, for the length of a with block."""
    with contextlib.suppress(Exception):
        urllib.request.urlopen(BASE + "/api/health", timeout=2)
        raise SystemExit(f"error: something already answers on port {PORT}. Stop it, or set AFTERGLOW_PRESENTATION_PORT.")
    log = open(DATA_DIR.with_suffix(".server.log"), "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=ROOT / "backend", env=environment(), stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(120):
            if proc.poll() is not None:
                raise SystemExit(f"error: the server stopped. See {log.name}")
            try:
                health = api("GET", "/api/health", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise SystemExit("error: the server did not answer within a minute.")
        if health["scan_mode"] != "mock":
            raise SystemExit("error: the presentation is made in mock mode.")
        yield
    finally:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(10)
        log.close()


def bash() -> str:
    """Git Bash on Windows (the bash in System32 is WSL, which sees other paths), plain bash elsewhere."""
    if os.name == "nt":
        git = shutil.which("git")
        for path in [Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None,
                     Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"]:
            if path and path.exists():
                return str(path)
        raise SystemExit("error: Git Bash not found; it runs scripts/reset_demo.sh.")
    return shutil.which("bash") or "bash"


def reset() -> None:
    """A clean demo, then everything the dashboards need to have something to show."""
    print(f"Demo state in {DATA_DIR}", flush=True)
    subprocess.run([bash(), str(ROOT / "scripts" / "reset_demo.sh"), "--yes", "--mock"], cwd=ROOT, env=environment(), check=True,
                   stdout=subprocess.DEVNULL)
    with server():
        prepare()


def prepare() -> None:
    print("  variants for every song with clips", flush=True)
    api("POST", "/api/studio/prepare", {"blur_crowd": True, "subtitles": False})
    deadline = time.time() + 600
    while (r := api("GET", "/api/studio/style")["rendering"])["active"]:
        if time.time() > deadline:
            raise SystemExit("error: the variants were not ready after 10 minutes.")
        time.sleep(2)
    if r["error"]:
        raise SystemExit(f"error: {r['error']}")

    print(f"  {REVIEW_DECISIONS} simulated review decisions", flush=True)
    api("POST", f"/api/demo/review/simulate?n={REVIEW_DECISIONS}")

    # A scripted artist with one plain taste: of two edits, always the one that cuts faster in the loud parts. Of the pairs
    # the page offers, it answers those where the two differ most in that.
    print(f"  {CHOICES} choices between two edits (scripted: the faster cut wins)", flush=True)
    rate = lambda edit: edit["style"]["realized"]["cut_rate"]          # noqa: E731
    for _ in range(CHOICES):
        pairs = [p for p in (api("GET", "/api/studio/pair?explore=1")["pair"] for _ in range(12)) if p]
        if not pairs:
            raise SystemExit("error: no pair of edits left to choose from.")
        pair = max(pairs, key=lambda p: abs(rate(p["a"]) - rate(p["b"])))
        api("POST", "/api/studio/choices", {"a": pair["a"]["id"], "b": pair["b"]["id"],
                                            "winner": "a" if rate(pair["a"]) > rate(pair["b"]) else "b"})

    print(f"  {TICKS} live demo steps", flush=True)
    for _ in range(TICKS):
        api("POST", "/api/demo/live-tick?fans=4")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    if args.reset:
        reset()
    if args.serve:
        with server():
            print(f"{BASE}/app/  (Ctrl+C to stop)", flush=True)
            with contextlib.suppress(KeyboardInterrupt):
                while True:
                    time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
