# Afterglow

Fans film at concerts anyway. Afterglow turns their clips into content for the
artist, visibility proof for sponsors, show data for organizers, and challenges
and points that send fans exactly where clips are missing.

The loop: clips -> one AI analysis per clip (Moment Scan) -> content + data -> challenges -> more clips.

Built for an "AI/ML in entertainment" hackathon. The show, artist ("Mira Vale"),
songs, sponsors and tickets are fictional. See `CLAUDE.md` for the full spec and
`docs/PROGRESS.md` for what is built so far.

## Quick start

Requirements: Python 3.11+, FFmpeg (with ffprobe) on PATH, and bash
(on Windows, use Git Bash).

```bash
./scripts/run.sh
```

The script creates a virtualenv in `.venv`, installs `backend/requirements.txt`,
initializes the SQLite database in `data/`, and starts Uvicorn on `0.0.0.0:8000`.

- Start here: http://localhost:8000/app/. The bar at the top of every page has the four roles: Fan, Artist, Brand, Organizer.
- On a laptop the fan page shows a QR code of its own network address, for the judges' phones.
- API docs: http://localhost:8000/docs
- Health: http://localhost:8000/api/health
- On a phone on the same Wi-Fi: `http://<your computer's LAN IP>:8000/app/`

### Load the demo

The dashboards need clips. One command wipes `data/` and builds the demo state (stop the
server first, then start it again with `run.sh`):

```bash
./scripts/reset_demo.sh            # asks first; --yes to skip the question, --mock to stay offline
```

It creates the database, seeds 30 simulated fans with about 90 simulated clips (numbers only)
and 10 synthetic videos that go through the real upload and Moment Scan, then ingests the
AI-generated videos in `assets/clips/` through the same fan upload API. About a minute in
`mock` mode. Then check the whole loop: `python scripts/smoke_flow.py`.

## Try the fan page

1. **The ticket.** Open the fan page on a phone and tap "Use a demo ticket" (or type `AG-DEMO-0001` or
   `AG-DEMO-0002`). One ticket = one account, so a second sign-up on a ticket is refused: log in instead.
2. **The Clip Passport.** Choose who may use your clips (Private / Artist may use / Artist may license), and how you
   appear on the leaderboard: public with a display name, anonymous ("Fan 4821", the default) or hidden. Under 16,
   public is not available. Both can be changed later under **You**.
3. **The first challenge.** An intense moment nobody in your zone has filmed yet. "Take this challenge" makes your next
   clip count as filmed at that moment (simulated time), so it works without being at the show.
4. On **Film**, tap the **Upload a clip** button (on a phone: record now or pick a video). Below it: your accepted
   challenge with "Upload for this", up to 3 offered challenges with "Accept", then your points and the rewards.
5. While it uploads, turn on airplane mode or tap **Simulate a signal drop**: the upload pauses, then says
   "Connection back, resuming at 4.1 MB". It also continues after a page reload.
6. On **Clips**, the status goes from Uploaded to Available (a few seconds in `mock` mode, up to about a minute
   with Claude), then one line says what the clip earned and why: "+71: sharp shot during the Low Orbit Love chorus,
   challenge completed". **Analysis and permissions** has the full Moment Scan and the Clip Passport of the clip.
   **Make my recap** cuts 15 to 20 seconds from your own clips, best moments first. Only you see it.
7. **Leaderboard**, and **You**: tonight's program, your choices and log out. The other fans and the rewards are
   simulated, and say so. On a laptop there is also **Join by phone**, the QR code again.

The Challenge Matcher offers up to 3 challenges at a time; you can take 2 at once. When a clip completes one, the gap
disappears from the organizer's dashboard within a few seconds. To start over: `./scripts/reset_demo.sh`.

## The four roles

One bar at the top of every page (no role login yet: a demo). Each role has its own color and its tools and data in tabs;
every tab opens with one sentence that holds its number. Small labels say what is simulated or AI-generated. Addresses
can be linked: `/app/dashboard.html#organizer/gaps`.

- **Fan** (coral), `/app/`: the fan page above.
- **Artist** (green):
  - *Review*: "2 of 12 clips reviewed.", the large **Review N clips** button (and a QR code to swipe on a phone), and what
    Clip Review has learned: the best clips for that taste, the history.
  - *Style DNA*: pick between two edits; the sliders show what Afterglow learned from the choices.
  - *Make edits*: the clips fans allowed, per song, with "Make 3 variants". The crowd is blurred unless that is switched off.
  - *Posts*: the edits that passed every Privacy Guard step (crowd blurred, AI label, C2PA provenance), closest to the Style DNA
    first, with simulated views and likes. Nothing is posted anywhere. No fan credits.
- **Brand** (white, and each brand in its own color): pick Zentrix, Lunora or Quilla. "Open the report" gives a printable page.
  - *Exposure*: coverage-adjusted points over the show, by song, by zone (zones under 5 fans hidden), next to the other brands.
  - *In frame*: seconds by position and by logo size, and the top clips when there are any that may be shown.
  - *Placement*: where a banner would have been seen, and the link to the venue plan.
  - *Challenges*: the brand's sponsored challenges with their budgets, and a form to launch one.
- **Organizer** (purple):
  - *Live*: 600 simulated people as dots that move in real time while the show replays, with the people in each zone now.
  - *Show*: crowd energy with the top 3 moments numbered and the gaps shaded, and the useful clips per zone.
  - *Gaps*: the gaps with their challenges. "Simulate one step" (or Auto) makes the simulated fans take and film challenges, so
    the gaps close during a pitch. Below: the Challenge Matcher against random assignment (simulation).
  - *Fans*: from ticket to challenge, the open challenges, the leaderboard.
  - *Venue*: the venue from above, walls shaded by where the cameras pointed. Drag a banner to see a simulated estimate of what it
    would get elsewhere. Only "planned" positions are saved; "Show actual layout" clears them.
  - *Scan*: Moment Scan, real AI or simulated, clips per kind, the average time and the cost.

The pages check for changes every 4 s and reload by themselves.

**Synthetic test clips** (the ffmpeg clips from `make_synthetic_clip.py`, seeded or uploaded by `smoke_flow.py`) are
stored with `source = "synthetic_test"` and never shown to the artist or used in edits and recaps. They still count in
Show Pulse and Brand View. `include_test=true` on the studio and recap endpoints brings them back for tests.

The page is an installable PWA. Browsers allow the service worker and "Install app" only on
HTTPS or `localhost`; over plain `http://<LAN IP>` everything else (sign-up, upload, resume,
offline queue) still works.

Install FFmpeg if it is missing:
Windows `choco install ffmpeg` (or `winget install Gyan.FFmpeg`), macOS `brew install ffmpeg`,
Debian/Ubuntu `sudo apt install ffmpeg`.

The project folder sits in OneDrive here. To keep the virtualenv out of the sync,
point it elsewhere, e.g. `AFTERGLOW_VENV=~/.venvs/afterglow ./scripts/run.sh`.

## Configuration

Copy `.env.example` to `.env`. Settings are read from the environment first, then `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `AFTERGLOW_SCAN_MODE` | `mock` | `mock` works offline (demo fallback); `claude` calls the Claude API |
| `AFTERGLOW_MODEL` | `claude-opus-5-5` | Claude model for Moment Scan |
| `AFTERGLOW_MAX_FRAMES` | `12` | Frames per clip sent to Claude (capped at 12) |
| `AFTERGLOW_SCAN_EFFORT` | `low` | Claude effort per clip: `low`, `medium`, `high`, `xhigh`, `max` |
| `AFTERGLOW_SCAN_TIMEOUT_S` | `35` | Seconds per Claude attempt (5-120); 3 attempts at most, about 50 s in total, then the simulated fallback |
| `ANTHROPIC_API_KEY` | none | Needed only in `claude` mode. Never commit it. |
| `AFTERGLOW_DATA_DIR` | `data` | Database, uploads, chunks, frames, blurred copies, renders, the C2PA test certificate |
| `AFTERGLOW_HIDE_TEST_CLIPS` | `1` | Keep synthetic test clips out of the artist's and fans' lists; `0` shows them |
| `AFTERGLOW_SECRET_KEY` | generated | Signs fan session tokens. If unset, a random key is created once and kept in the database. |

`run.sh` also reads `AFTERGLOW_PORT`, `AFTERGLOW_HOST`, `AFTERGLOW_VENV`,
`AFTERGLOW_NO_VENV=1` and `AFTERGLOW_RELOAD=1` from the shell.

## Tests

```bash
cd backend && ../.venv/bin/python -m pytest -q        # Windows: ../.venv/Scripts/python.exe
```

Use the virtualenv that `run.sh` creates: the Moment Scan tests need `anthropic>=2` (they
capture the exact HTTP request sent to Claude, through a fake transport; nothing goes out).
Tests use a temporary data folder, never `data/`. The tests that need FFmpeg are skipped
(with the install command) when it is missing.

## Moment Scan

Every finished upload is queued and analyzed once, in the background (2 worker threads):

1. `media.py` runs ffprobe/ffmpeg: duration, up to 12 evenly spaced JPEG frames (no metadata),
   and per-second NumPy signals: loudness (dBFS), motion (frame difference), camera shake,
   sharpness, clipping.
2. The song comes from the filming time vs the setlist, never from audio recognition.
3. `moment_scan.py` fills one validated record (`schemas.py`): key moments with energy, sponsors
   in view (size, position, time ranges), foreground faces yes/no (never identified), quality,
   a cut suggestion, a summary and `_meta` (mode, model, `ai_generated: true`, duration).
   - `claude` mode sends only the frames, the numbers, the setlist and the sponsor list, with
     structured outputs, then validates the answer with Pydantic. On a timeout or an error it
     retries twice, then falls back to the simulated analysis (`_meta.mode = "mock_fallback"`).
   - `mock` mode is a deterministic heuristic (signals + sponsor colors in the frames). It
     works offline and is labeled "Simulated analysis".
   - Results are cached by file hash, so a re-uploaded video is not analyzed again.
4. `pipeline.py` then re-checks the Clip Passport and awards points (`rewards.py`): up to 50 per
   clip (15 for a steady camera, 15 for a sharp image, 20 for an intense moment; less under 10 s), at
   most 500 per ticket, valid 90 days, none for a duplicate.

## Privacy Guard and provenance

Every edit goes through the same steps (`studio.produce()`); if one fails, there is no edit:

1. The Clip Passport is checked again: a clip without consent cannot be in an edit.
2. `privacy_guard.py` finds faces with OpenCV's YuNet (detection, never recognition) and blurs the crowd's
   in a copy of the clip. The stage stays sharp: which is which comes from the zone the fan filmed from, and
   the face's height and size in the frame. Kept: the blurred copy and the number of faces, nothing else.
3. The AI label is burned in and written to the file's metadata, with subtitles if asked (`subtitles.py`).
4. `provenance.py` signs a C2PA manifest into the file: who made it, which AI tools, what kind of sources.
   The certificate is a test one that the server makes for itself in `data/c2pa/`, so C2PA readers say "valid,
   signer not trusted". Where signing does not work, the same manifest is written next to the video as JSON.

The fan's recap (`highlight.py`) goes through the same steps, with one difference: it may also use the fan's Private
clips, because nobody else sees it. It is not in the Artist Studio, and its video address is signed and works for an hour.

## Scripts

- `scripts/run.sh`: install, init the database, start the server.
- `scripts/make_synthetic_clip.py`: generate a vertical test clip with stage lights,
  a moving shape, a sponsor banner, the "AI-generated - Afterglow" label and a
  generated tone. Example:
  `python scripts/make_synthetic_clip.py --sponsor "Quilla Water" --seed 4 --filmed-at 2026-12-10T20:07:30+02:00`
- `scripts/reset_demo.sh`: wipe `data/`, create the database, seed, ingest (see "Load the demo").
  `--quick` renders 3 synthetic clips instead of 10; `--force` skips the running-server check.
- `scripts/ingest_assets.py`: normalize the videos in `assets/clips/` (vertical 720x1280, at most
  15 s, the AI label on screen), replace their sound with a section of an `assets/music/` track
  (angles of one moment get the same section; the clip's own sound stays 18 dB under it), check
  with ffprobe (exactly one audio stream) and upload them through the fan API as simulated fans.
  Idempotent. `--dry-run` prints the plan.
- `python -m app.seed` (from `backend/`): the simulated fans and clips on their own. Idempotent.
- `scripts/smoke_flow.py`: the whole loop through the API, OK/FAIL per step: sign up, take a
  gap's challenge, upload in chunks with a dropped connection and resume, wait for Moment Scan,
  then check Show Pulse, Brand View, the challenge, Artist Studio (the edit's faces, label and
  provenance manifest), the leaderboard settings and the recap. Against a running server
  (`--base-url`, default `http://127.0.0.1:8000`) or `--in-process`.
- `scripts/build_presentation.py`: build the product document for the judges, `docs/presentation/Afterglow-presentation.pdf`
  (screenshots, numbers and layout, from a fresh demo in its own folder; needs `docs/presentation/requirements.txt`).
- `scripts/checkpoint.sh <N>`: copy the project to `../afterglow-checkpoints/stage-N/`
  (without `data/`, caches, `.venv` and `.env`).
- `scripts/make_icons.py`: redraw the app icons in `frontend/icons/`.

## API (so far)

| Endpoint | What it does |
|---|---|
| `POST /api/fanlink/register` | Ticket code + password + birth year + zone (+ simulated parent check under 16) -> session token |
| `POST /api/fanlink/login` | Ticket code + password -> session token |
| `GET /api/me`, `PUT /api/me/passport` | The signed-in fan; choose the Clip Passport level |
| `GET /api/passport/rules` | The Clip Passport in plain words |
| `POST /api/uploads` | Start an upload (file name, size, filming time) -> id and chunk size (2 MB) |
| `GET /api/uploads/{id}` | Bytes received so far: where to resume |
| `PUT /api/uploads/{id}?offset=N` | Raw bytes from byte N (one chunk) |
| `POST /api/uploads/{id}/complete` | Check with ffprobe, create the clip ("uploaded") and its Clip Passport, queue it for Moment Scan |
| `DELETE /api/uploads/{id}` | Cancel |
| `GET /api/me/clips` | The fan's clips: status, Moment Scan record, Clip Passport, points |
| `GET /api/clips/{id}` | One of the fan's clips: status (uploaded -> analyzing -> analyzed -> passport_checked -> available, or failed) and its record |
| `GET /api/me/points` | Points balance, the 500 cap, what is left to earn, expiry, every entry |
| `GET /api/leaderboard` | The top 20 and, with a token, your own row. Never a ticket, an age, or the name of a fan who is not public |
| `PATCH /api/me/leaderboard` | `{"visibility": "public" / "anonymous" / "hidden", "display_name"}`. Public needs a name of 2-20 characters and is refused under 16 |
| `GET /api/me/highlight`, `POST /api/me/highlight` | Your latest recap and its signed video address; make a new one from your own clips |
| `GET /api/rewards`, `POST /api/rewards/{id}/claim` | The store (simulated rewards); spend points on one |
| `POST /api/fanlink/demo-ticket` | Issue a fresh simulated demo ticket (when `AG-DEMO-0001/0002` are taken) |
| `GET /api/pulse` | Show Pulse: energy, sound level and clips per second, top moments, song sections, useful clips per zone × song (zones under 5 fans merged), ranked gaps |
| `GET /api/pulse/version` | A token that changes when clips or challenges change (the dashboard polls it) |
| `GET /api/brand` | Brand View: raw and coverage-adjusted exposure per sponsor, by song, zone and time, top clips, placement suggestions |
| `GET /api/brand/clips/{id}/thumb?sponsor=` | A frame with the sponsor's logo, only from clips whose fan allowed licensing |
| `GET /api/venue`, `/api/venue/viewpoints`, `/api/venue/clips/{id}/hits` | Venue plan: zones, walls with their exposure, banners; estimated filming positions (no fan data); what one clip pointed at |
| `POST /api/venue/estimate`, `GET /api/venue/suggestions` | Simulated estimate for a banner at another position (writes nothing); the best free spot per sponsor |
| `PUT /api/venue/planned/{sponsor}`, `DELETE /api/venue/planned` | Save a planned banner position; back to the actual layout |
| `GET /api/crowd/plan`, `GET /api/crowd/live` | Live crowd (simulated): the venue outline; one dot per invented person and the people per location now, with the change over a minute |
| `GET /api/challenges?status=active\|closed\|all` | No token: every challenge (organizer). With a token: the matcher's offers for you (up to 3) and the ones you took |
| `POST /api/challenges/{id}/accept`, `/dismiss`, `/complete` | Take a challenge (2 at a time); "Not for me" or drop it; complete it with a clip (also automatic when the clip becomes available) |
| `POST /api/challenges/sponsored` | Launch a sponsored challenge: sponsor, song section, zone or any, points per clip, budget |
| `GET /api/challenges/summary` | The matcher's funnel (real and simulated fans), caps, what it learned, sponsor budgets |
| `POST /api/demo/live-tick?fans=4` | Simulated: a few simulated fans take, ignore and film challenges through the real matcher |
| `GET /api/demo/bandit-simulation` | Simulated: matcher (TF-IDF + Thompson sampling) vs random assignment, gaps closed per round |
| `GET /api/studio/songs`, `GET /api/studio/clips?song=` | Clips the artist may use, per song, grouped into moments |
| `POST /api/studio/edits` | Render one edit for a song now (`blur_crowd`, default true; `subtitles`, default false); `GET /api/studio/edits[/{id}[/video]]` to list, read and play them |
| `GET /api/studio/edits/{id}/provenance` | The edit's provenance manifest, read back from the file and checked against it |
| `GET /api/dashboard/funnel` | Tickets -> accounts -> fans who filmed -> fans who took a challenge, with the share of the step before and how many are simulated |
| `GET /api/dashboard/scan` | Moment Scan status: mode, clips per kind of analysis, average time, cost (measured or estimated, with the price used) |
| `GET /api/dashboard/posts` | The artist's edits, ready to post when every Privacy Guard step is on the file, by Style DNA match; views and likes simulated |

Send the token as `Authorization: Bearer <token>`. Full details at `/docs`.

## Layout

```
backend/app/      FastAPI app, one module per file (config.py, db.py, main.py, fanlink.py,
                  passport.py, uploads.py, media.py, schemas.py, moment_scan.py,
                  pipeline.py, rewards.py, leaderboard.py, highlight.py, show_pulse.py, brand_view.py, challenges.py,
                  venue_plan.py (2D venue, venue_layout.json), live_crowd.py (simulated people in the venue),
                  matcher.py (TF-IDF, Thompson sampling, caps, simulation), demo.py (simulated
                  live demo), studio.py, dashboards.py (funnel, Moment Scan status and cost, edits ready
                  to post), seed.py)
backend/tests/    pytest suite
frontend/         static HTML/CSS/JS served at /app/ (fan page PWA: manifest, sw.js, icons/;
                  dashboard.html for the artist, the brands and the organizer)
scripts/          run, reset_demo, ingest_assets, smoke_flow, checkpoint, synthetic clips, icons
assets/music/     AI-generated tracks for the fictional setlist
assets/clips/     AI-generated demo clips + moment_groups.json (angles of one moment)
assets/AI_TOOLS.md  which AI tool made which demo file, and its license
data/             runtime data (database, uploads, renders); not in checkpoints
docs/PROGRESS.md  progress per stage: real vs simulated, known issues
LIBRARIES.md      libraries, licenses and the AI tools used
```

## Real vs simulated

Everything simulated is labeled "simulated" in the UI. The show data is invented.
AI-generated content carries the visible label "AI-generated - Afterglow" and the
same label in its file metadata. Only video frames and numeric signals are sent
to Claude, never personal data. A Moment Scan record is labeled "AI analysis" when Claude
made it and "Simulated analysis" when the offline heuristic did.
