# Libraries, licenses and AI tools

Afterglow uses only small, pip-installable libraries plus FFmpeg. Every new
dependency is added here and to `backend/requirements.txt`.

## Python libraries (`backend/requirements.txt`)

| Library | Version range | License | Used for |
|---|---|---|---|
| [FastAPI](https://github.com/fastapi/fastapi) | >=0.115,<1 | MIT | HTTP API, auto-generated docs at `/docs` |
| [Starlette](https://github.com/encode/starlette) (FastAPI dependency) | via FastAPI | BSD-3-Clause | Static file serving for `frontend/` |
| [Uvicorn](https://github.com/encode/uvicorn) | >=0.30,<1 | BSD-3-Clause | ASGI server |
| [Pydantic](https://github.com/pydantic/pydantic) | >=2.7,<3 | MIT | Response models, validation of AI outputs |
| [NumPy](https://numpy.org) | >=1.26,<3 | BSD-3-Clause | Signal processing (loudness, motion, Show Pulse) |
| [anthropic](https://github.com/anthropics/anthropic-sdk-python) | >=2.0,<3 | Apache-2.0 (MIT before 2.0) | Claude API client (Moment Scan in `claude` mode: structured outputs) |
| [httpx2](https://pypi.org/project/httpx2/) (installed with anthropic 2.x) | via anthropic | BSD-3-Clause | The SDK's HTTP client; the tests use its `MockTransport` to inspect the exact request sent to Claude |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | >=1.0,<2 | BSD-3-Clause | Reads settings from `.env` |
| [OpenCV](https://opencv.org) (`opencv-python-headless`) | >=5.0,<6 | Apache-2.0 (the wheel also bundles FFmpeg libraries, LGPL-2.1) | Privacy Guard: runs the face detector and blurs the faces it finds. Detection only, on this computer |
| [c2pa-python](https://github.com/contentauth/c2pa-python) | >=0.39,<0.40 | MIT or Apache-2.0 | Signs and reads the C2PA provenance manifest in every edit |
| [cryptography](https://github.com/pyca/cryptography) (also needed by c2pa-python) | >=42 | Apache-2.0 or BSD-3-Clause | Makes the local C2PA test certificate |
| requests, certifi, toml (installed with c2pa-python) | via c2pa-python | Apache-2.0, MPL-2.0, MIT | Not used by our code; nothing is fetched when an edit is signed |
| [pytest](https://github.com/pytest-dev/pytest) | >=8,<10 | MIT | Tests (development only) |
| [HTTPX](https://github.com/encode/httpx) | >=0.27,<1 | BSD-3-Clause | FastAPI test client (development only) |

Standard library only for storage (`sqlite3`), password hashing (`hashlib.pbkdf2_hmac`) and
session token signing (`hmac`). The app icons are drawn by `scripts/make_icons.py` with NumPy
and `zlib` (no image library).

## Development only: the product document (`docs/presentation/requirements.txt`)

The app never needs these. They build `docs/presentation/Afterglow-presentation.pdf`.

| Library | Version range | License | Used for |
|---|---|---|---|
| [Playwright for Python](https://github.com/microsoft/playwright-python) | >=1.58,<2 | Apache-2.0 | Screenshots of the running app and printing the document to PDF. Its Chromium (BSD-3-Clause and others) is downloaded once with `playwright install chromium` |
| [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) | >=5,<6 | BSD-3-Clause or Apache-2.0 (PDFium: BSD-3-Clause) | Checking the PDF (pages, fonts) and turning its pages into pictures |
| [Pillow](https://github.com/python-pillow/Pillow) | >=11,<13 | MIT-CMU | JPEG copies of the screenshots, so the PDF stays small |

## Bundled model and video font

| File | Version | License | Used for |
|---|---|---|---|
| [YuNet](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) (`backend/app/models/face_detection_yunet_2026may.onnx`, 230 KB) | 2026may | MIT (`LICENSE-yunet.txt`) | Face detection in Privacy Guard: says where a face is, never whose. OpenCV 5 no longer ships the Haar cascades; YuNet is OpenCV's own replacement |
| [Schibsted Grotesk SemiBold](https://github.com/schibsted/schibsted-grotesk) (`assets/fonts/SchibstedGrotesk-SemiBold.ttf`) | main, December 2026 | OFL-1.1 | The text burned into videos: AI label, title, subtitles (FFmpeg cannot read the web fonts) |

## External tools

| Tool | License | Used for |
|---|---|---|
| [FFmpeg / ffprobe](https://ffmpeg.org) | LGPL-2.1+ (GPL-2.0+ for builds with libx264) | Synthetic clips, Moment Scan media analysis (duration, frames, decoded audio and video for the per-second signals), renders. Called as a separate program via `subprocess`; not bundled or linked. |

## Frontend

Plain HTML, CSS and JavaScript with no build step. Every library and font is downloaded once
from npm (via jsDelivr), pinned, and served from `frontend/vendor/` and `frontend/fonts/`, so
the app works with the network off. No CDN is used at runtime. Each folder keeps the
package's license file.

| Library | Version | License | File | Used for |
|---|---|---|---|---|
| [Chart.js](https://www.chartjs.org) (`chart.js`) | 4.6.3 | MIT | `vendor/chart.js/chart.umd.min.js` | Charts on `dashboard.html`, styled by `js/chart-theme.js`. Every chart also has a table with the same numbers. |
| [Lucide](https://lucide.dev) (`lucide`) | 1.91.0 | ISC | `vendor/lucide/lucide.min.js` | Outline icons on actions only (upload, camera, refresh, back) |
| [Motion](https://motion.dev) (`motion`) | 15.0.2 | MIT | `vendor/motion/motion.js` | Spring animations for the swipe card in Clip Review and small state changes |
| [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator) (`qrcode-generator`) | 2.0.4 | MIT | `vendor/qrcode-generator/qrcode.js` | QR codes on the dashboard so judges can open the pages on a phone, generated locally |
| [Bricolage Grotesque](https://github.com/ateliertriay/bricolage) (`@fontsource-variable/bricolage-grotesque`) | 5.3.1 | OFL-1.1 | `fonts/bricolage-grotesque-*.woff2` | Display font: titles and big numbers (variable: weight, width, optical size) |
| [Schibsted Grotesk](https://github.com/schibsted/schibsted-grotesk) (`@fontsource-variable/schibsted-grotesk`) | 5.3.1 | OFL-1.1 | `fonts/schibsted-grotesk-*.woff2` | UI and body font (variable weight) |

Browser built-ins: `fetch`/`XMLHttpRequest` (chunk upload with progress), IndexedDB (the offline
upload queue), a service worker and a web app manifest (installable PWA), the View Transitions
API for screen and tab changes (with an instant fallback), and Pointer Events for the swipe.
The CSS is our own (`css/tokens.css`, `css/base.css`, `css/style.css`); no CSS framework.

## AI tools

| Tool | Provider | Used for | Data it receives |
|---|---|---|---|
| Claude (model from `AFTERGLOW_MODEL`, default `claude-opus-5-5`) via the Claude API | Anthropic | Moment Scan: one analysis per clip (only when `AFTERGLOW_SCAN_MODE=claude`), as a JSON record checked against a schema (structured outputs). For supported models the request allows Anthropic's server-side fallback model if the main model declines. | Up to 12 video frames (JPEG, metadata stripped) + per-second numeric signals + the fictional setlist and sponsor list. No names, ticket codes, fan or clip IDs, or other personal data (checked by a test that inspects the request). |
| Claude, same model and settings | Anthropic | The optional written edit plan in Artist Studio (only when `AFTERGLOW_SCAN_MODE=claude` and the button is pressed); otherwise a simulated text, labeled so | Numbers about the planned cut (song title, shot count and lengths, zones) and the artist's learned style values. Nothing about fans. |
| YuNet (see above) | OpenCV Zoo | Finding crowd faces to blur in Privacy Guard | Video frames, on this computer only: nothing is sent anywhere and no face is stored |
| Claude Code (Claude Opus 5.5) | Anthropic | Writing and testing this project's code and docs; writing the invented song lyrics in `assets/subtitles/` | Project source code, and frames of the AI-generated demo clips while checking the face blur |

## AI tools for demo content

The demo's media was made with these tools. Full details per file, and the fields still to
fill in, are in [`assets/AI_TOOLS.md`](assets/AI_TOOLS.md).

| Content | Tool (exact name and version) | Provider | License / terms for the output | Files |
|---|---|---|---|---|
| Music: the fictional setlist tracks | **to be filled in** | **to be filled in** | **to be filled in** | `assets/music/*.mp3` (3 tracks) |
| Video: the concert clips | **to be filled in** (file names and the files' AIGC tag point to Kling AI: confirm) | **to be filled in** | **to be filled in** | `assets/clips/kling_*.mp4` (12 clips) |
| Clip analysis (Moment Scan, `claude` mode only) | Claude, model from `AFTERGLOW_MODEL` (default `claude-opus-5-5`) | Anthropic | Anthropic's API terms | none (analysis records in the database) |

Not AI: the synthetic clips (`scripts/make_synthetic_clip.py`, ffmpeg) and the simulated clips
(`backend/app/seed.py`, numbers only).

All AI-generated content is labeled "AI-generated - Afterglow", visibly and in file metadata:
ingested clips carry the label on screen and in their metadata, and so does every Artist Studio
edit, which also has a C2PA provenance manifest (signed with a test certificate).
