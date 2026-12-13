# Afterglow progress

## Stage 0: Scaffold (2026-12-10)

### Done
- `CLAUDE.md` with the project spec.
- Structure: `backend/app/`, `backend/tests/`, `frontend/` (`css/`, `js/`), `scripts/`, `docs/`,
  `assets/music/`, `assets/clips/`, `data/` (excluded from checkpoints).
- `backend/app/config.py`: the fictional show (show, zones, setlist, sponsors, demo and
  simulated tickets), helpers `song_at()` and `show_offset_s()`, product rules (AI label,
  2 MB chunks, 500-point cap, 90-day expiry, k=5, age limits, max 12 frames), paths under
  `data/`, and env settings (`AFTERGLOW_SCAN_MODE`, `AFTERGLOW_MODEL`, `AFTERGLOW_MAX_FRAMES`,
  `ANTHROPIC_API_KEY`, `AFTERGLOW_DATA_DIR`) read from the environment or `.env`.
  The API key is never printed (hidden from `repr`); health reports only whether it is set.
- `backend/app/db.py`: SQLite schema (meta, tickets, fans, uploads, upload_chunks, clips,
  passports, challenges, challenge_events, points, edits, style_choices) with foreign keys and
  CHECK constraints, plus helpers (`transaction`, `query_all`, `query_one`, `execute`, `insert`,
  `update`, `get`, `count`, `list_tables`, JSON `dumps`/`loads`). One ticket = one account is
  enforced by `UNIQUE(fans.ticket_code)`. Fans have no name or contact fields.
- `backend/app/main.py`: FastAPI app with `/api/health`, `/api/show`, the frontend at `/app/`,
  `/` redirecting to `/app/`, Swagger docs at `/docs` (ReDoc at `/redoc`).
- `frontend/`: landing page showing the show (marked "Simulated") and the system status.
- `scripts/make_synthetic_clip.py`: vertical synthetic clip via ffmpeg (stage lights, moving
  shape, crowd silhouette, sponsor banner with the sponsor name, hand-held shake, visible
  "AI-generated - Afterglow" label, generated tone). The label is also in the metadata;
  `--filmed-at` sets `creation_time`. About 3 s to render 6 s at 720x1280.
- `scripts/run.sh`, `scripts/checkpoint.sh`, `.env.example`, `backend/requirements.txt`,
  `README.md`, `LIBRARIES.md`.
- Tests (22): health, show, docs and frontend serving, API key never exposed; DB init,
  idempotency, round trip, one ticket = one account, foreign keys and CHECKs, rollback,
  identifier validation; config (setlist, song lookup, time zones, tickets, settings
  parsing); synthetic clip (vertical, audio and video, metadata label, motion, banner color).

### Verified
- `cd backend && pytest -q`: 22 passed (system Python and the `.venv` created by `run.sh`).
- `./scripts/run.sh` (Git Bash on Windows 11): created `.venv`, installed the requirements,
  created `data/afterglow.db` (12 tables), started Uvicorn on `0.0.0.0:8000`.
  `/api/health` returned `status: ok`; `/docs`, `/api/show`, `/app/` returned 200; `/` redirects to `/app/`.
  Landing page checked in headless Edge.
- ffmpeg 8.0.1 and ffprobe are installed (Chocolatey).

### Real vs simulated
- Real: API, database, configuration, synthetic clip generation, tests.
- Simulated: all show data (artist, songs, sponsors, tickets) is invented and labeled
  "Simulated" in the UI. Synthetic clips are generated with ffmpeg, not filmed.
- Not built yet: every product module (Fan Link, upload, Passport, Moment Scan, Privacy Guard,
  Artist Studio, Show Pulse, Challenge Matcher, Brand View, Rewards, dashboards).

### Known issues
- `run.sh` creates `.venv` inside the project, which is in OneDrive; set `AFTERGLOW_VENV`
  to keep it out of the sync.
- The synthetic clip text needs a TrueType font (Arial on Windows, DejaVu on Linux, Arial on
  macOS, or `AFTERGLOW_FONT`). Without one the clip is rendered without text and a warning.
- No AI music or AI video tools chosen yet (placeholders in `LIBRARIES.md`).

## Stage 1: Fan Link, Clip Passport, resumable upload, fan page (2026-12-10)

Goal: a fan signs up with a ticket on their phone, accepts the Clip Passport and uploads a
clip that survives a dropped connection. Done and verified.

### Done
- **Fan Link** (`backend/app/fanlink.py`): `POST /api/fanlink/register` (ticket code, password,
  birth year, zone), `POST /api/fanlink/login`, `GET /api/me`, `PUT /api/me/passport`.
  - One ticket = one account: `UNIQUE(fans.ticket_code)` plus a clear 409 ("log in instead").
  - Passwords: PBKDF2-HMAC-SHA256, 600,000 iterations, random 16-byte salt, stored as
    `pbkdf2_sha256$<iterations>$<salt>$<hash>`. A wrong ticket and a wrong password get the
    same answer and take about as long.
  - Sessions: HMAC-SHA256 signed token (`payload.signature`), 30 days, sent as
    `Authorization: Bearer`. Key from `AFTERGLOW_SECRET_KEY`, else a random key created once
    and kept in the database.
  - The birth year is only used to work out the age group and is not stored. It is counted
    conservatively: the youngest age the fan could be on show day.
  - Under 16 needs a parent or guardian checkbox at sign-up (simulated check, labeled).
  - `AG-DEMO-0001` and `AG-DEMO-0002` are seeded at startup (idempotent). Tickets of kind
    `simulated` are reserved for simulated fans and cannot be registered.
- **Clip Passport** (`backend/app/passport.py`): `evaluate()` returns, for a clip, every use
  (personal highlight, anonymous show totals, artist edits, licensing) with yes/no and a
  plain-words reason, plus a summary. Rules: three consent levels (Private / Artist may use /
  Artist may license); under 16 without a parent's confirmation = clip held, nothing allowed;
  under 18 never licensable (and cannot choose licensing); only label-catalog setlist songs
  are licensable (unknown song = not licensable). `save_for_clip()` stores it in `passports`.
  `GET /api/passport/rules` serves the same wording to the Passport screen.
- **Resumable upload** (`backend/app/uploads.py`): `POST /api/uploads`, `GET /api/uploads/{id}`,
  `PUT /api/uploads/{id}?offset=N` (2 MB max per chunk), `POST /api/uploads/{id}/complete`,
  `DELETE /api/uploads/{id}`, `GET /api/me/clips`.
  - Bytes are written as they arrive and progress is saved every 256 KB, so a connection cut
    in the middle of a chunk keeps what arrived: the phone resumes from the last received
    byte, not from the chunk start. A wrong offset gets 409 with the exact resume point.
  - A new PUT takes over from an older one still hanging on a dead connection; the old one
    stops writing. The `.part` file is never held open across an await (Windows file locks).
  - Complete: ffprobe check (needs a video stream and a duration; handles phone rotation),
    file moved to `data/uploads/<clip id>.<ext>`, SHA-256 stored, clip created with status
    `uploaded`, Clip Passport stored. Calling complete again returns the same clip.
  - Filming time, in order: simulated demo time > the video's own `creation_time` > the
    phone's file time minus the duration > upload time minus the duration. The source is
    stored (`filmed_at_source`). The song is the setlist song at the clip's midpoint.
  - Uploads must have an accepted Clip Passport; only the owner can see or touch an upload.
- **Database** (`backend/app/db.py`): schema v2. New columns (`uploads.consent_level`,
  `uploads.filmed_at_source`, `clips.filmed_at_source`, `clips.sha256`,
  `passports.consent_level`, `passports.uses_json`) are added by `init_db()` to existing
  databases too.
- **Fan page** (`frontend/index.html`, `js/fan.js`, `js/uploader.js`, `css/style.css`):
  sign up / log in tabs (demo tickets one tap away), live age-group note, simulated parent
  check under 16, Passport screen in plain words (nothing preselected; licensing disabled
  for minors), upload card with "Film a clip" (`<input type="file" accept="video/*"
  capture="environment">`) and "Choose a video", progress bars, My clips (song, filming time
  and its source, each use with ✓/✕ and "Why?"), ticket card. The show card and the system
  status from stage 0 are kept (status is now collapsible).
  - Upload engine: XHR per chunk (progress), asks the server where to resume before each
    attempt, waits while offline and resumes on reconnect, detects silent connections
    (20 s without progress), backs off on errors, keeps the queue and the files in
    IndexedDB so uploads continue after a reload. Shows "Resumed N× · kept X KB of the
    interrupted chunk".
  - "Simulate a signal drop" (labeled simulated): aborts the request mid-chunk and stays
    offline for 5 s, for showing resume without airplane mode.
  - PWA: `manifest.webmanifest`, `sw.js` (keeps the page's files so it opens offline;
    network first; never caches `/api/`), icons drawn by `scripts/make_icons.py`,
    "Install app" button when the browser offers it.
- `.env.example`, `README.md` (how to try the fan page, API table), `LIBRARIES.md` updated.
  No new dependencies.
- Tests: 70 (48 new) in `test_fanlink.py`, `test_passport.py`, `test_uploads.py`,
  `test_pwa.py`: register/login/me, same answer for wrong ticket and wrong password,
  one ticket = one account, validation, under-16 parent rule, PBKDF2 format and real
  strength, token tampering and expiry, passport choice; passport rules for every age case
  and consent level, music rights, storage, rules endpoint; upload with a chunk cut off
  700 KB in that resumes from the exact byte (byte-identical result), wrong offset, oversized
  chunk, early complete, a hanging request superseded by a retry, owner-only access, cancel,
  a real video through a drop to a clip (song, passport, SHA-256, idempotent complete),
  filming-time sources, minor never licensable; PWA files and icon PNGs.

### Verified
- `cd backend && pytest -q`: 70 passed.
- Server started on the real `data/`: database migrated from schema v1 to v2, demo tickets
  seeded, `/api/health` ok, manifest served as `application/manifest+json`, JS as
  `text/javascript`. No fan was registered in `data/`, so both demo tickets are still free.
- Headless Edge at a 390x844 phone viewport, driven over the DevTools Protocol against a
  server with a separate data folder: 21/21 checks passed. No horizontal scroll; under-16
  parent check; Passport needs an explicit choice; 15 MB upload throttled to ~1.2 MB/s, then
  DevTools offline: banner shown, server kept 4 MB, resumed from there, clip byte-identical,
  song "Low Orbit Love" from the file's time, licensable; "Simulate a signal drop" cut a chunk
  in the middle (server kept 912 KB of it) and the upload resumed from that byte, simulated
  time -> "Glass Tide" labeled simulated; page reload at ~33% resumed by itself from IndexedDB;
  service worker controls the page and it opens with no connection; second sign-up on the
  same ticket refused with "Log in instead"; logging back in shows the same clips. No
  JavaScript errors; the only console entries were the expected offline errors and the
  deliberate 409.

### Real vs simulated
- Real: accounts, password hashing, signed sessions, one-ticket-one-account, Passport rules,
  chunked upload with byte-level resume, ffprobe check, clip records, IndexedDB queue,
  service worker, offline detection.
- Simulated (labeled in the UI): the demo tickets; the parent or guardian confirmation (a
  checkbox); "When was it filmed? -> during <song>" (stored as `filmed_at_source=simulated`
  and shown as "simulated time"); the "Simulate a signal drop" button (the request is really
  cut; being offline is pretended for 5 s).
- Not built yet: Moment Scan, Privacy Guard, Artist Studio + Style DNA, Show Pulse,
  Challenge Matcher, Brand View, Fan Rewards / Fan Highlight (the Passport text already
  promises points and a personal highlight), the artist/sponsor/organizer dashboards,
  simulated fans.

### Known issues
- The age from a birth year alone is conservative: born 2010 counts as under 16 and born 2008
  as 16-17, even for fans who already had their birthday this year.
- No login rate limiting and no per-fan upload quota yet.
- Logging out only forgets the token on the device; tokens cannot be revoked before they
  expire (30 days).
- The service worker and "Install app" need HTTPS or `localhost`. On a phone over
  `http://<LAN IP>` everything else works.
- If the browser refuses to store the video in IndexedDB (private mode, storage full), the
  upload still finishes, but after a reload the fan has to pick the same video again (the page
  says so).
- Uploads pause when the tab is closed (native background upload is future work).
- Abandoned uploads and their `.part` files are not cleaned up yet.
- The phone's file time is only an approximation of the filming time; the video's own
  `creation_time` is preferred when present.
- `data/` sits inside OneDrive; moving a finished upload retries briefly if a sync or virus
  scan holds the file. Set `AFTERGLOW_DATA_DIR` outside OneDrive if errors appear.

## Stage 2: Moment Scan, processing queue, Fan Rewards v1, live clip status (2026-12-10)

Goal: every uploaded clip is analyzed once by Moment Scan, in the background, and the fan
sees the result within 30-60 seconds. Done and verified (in `mock` mode a clip is ready
2-4 s after the upload completes).

### Done
- **Media analysis** (`backend/app/media.py`): ffprobe for duration, size, rotation and audio.
  - Up to `AFTERGLOW_MAX_FRAMES` (max 12) evenly spaced JPEG frames with timestamps, long side
    ≤768 px, written without any metadata (no Exif, no encoder tag).
  - Per-second NumPy arrays from one decoding pass:
    - loudness (RMS dBFS, -100 = silence) and clipping, from 16 kHz mono audio;
    - motion (mean frame difference), camera shake (phase correlation) and sharpness
      (Laplacian variance), from a ≤8 fps, 320 px video stream.
  - Small thumbnails are kept for the sponsor color check. About 1 s for a 6 s 720x1280 clip.
    A 180 s timeout kills a stuck ffmpeg.
- **Moment Scan record** (`backend/app/schemas.py`, Pydantic), with these fields:
  - `likely_song`: from the filming time vs the setlist, with confidence and the songs the
    clip overlaps;
  - `key_moments`: time, kind, label, energy 0-1;
  - `sponsors`: names only from the sponsor list, with area %, size small/medium/large, a
    position on a 3x3 grid and time ranges;
  - `faces.foreground_faces` (yes/no only), `quality` (stability, sharpness, sound, overall,
    a note), `cut_suggestion`, `summary`;
  - the frame times and the per-second signals;
  - `_meta`: mode, model, `ai_generated: true`, simulated, label, the "AI-generated -
    Afterglow" label, analysis time, frames, cached, attempts, fallback reason.

  Lenient validators clamp numbers and trim text. Times are fitted to the clip's length.
- **Moment Scan** (`backend/app/moment_scan.py`):
  - **`claude` mode.** One `messages.create` call with structured outputs (JSON schema made
    from the Pydantic model), then `stop_reason` checks (refusal, max_tokens) and Pydantic
    validation.
    - The request holds only the frames (base64 JPEG, each with its timestamp), a CSV of the
      per-second numbers, the clip duration and size, the likely song, the setlist and the
      sponsor list with colors.
    - The data comes from a `ScanContext` that has no fan, ticket, clip or file fields, so
      personal data cannot be added by mistake.
    - Effort `low` by default (`AFTERGLOW_SCAN_EFFORT`).
    - For supported models the request also allows Anthropic's server-side fallback model if
      the main model declines; if the API rejects that option (400), it retries without it.
  - **Retries and fallback.**
    - Up to 3 attempts (1 plus 2 retries), each with a timeout (`AFTERGLOW_SCAN_TIMEOUT_S`,
      default 35 s), all within a 50 s budget. Backoff is 1 s, then 2 s.
    - Retried: 429, 5xx, timeouts, connection errors, an invalid or cut-off answer.
    - Not retried: 401/403/404, other 400s, refusals.
    - If no attempt succeeds, the mock fills the record with `_meta.mode = "mock_fallback"`
      and the reason.
  - **`mock` mode.** A deterministic heuristic, labeled "Simulated analysis":
    - energy = 0.6 loudness + 0.4 motion; peaks, build-ups and calm moments;
    - quality from shake, sharpness and sound level;
    - the best-energy window as the cut;
    - sponsors found by their brand color in the thumbnails, where enough pixels must be
      very close to the exact color (this rejects stage lights of a similar hue).
  - **Cache.** Keyed by file SHA-256 + mode + model + effort + prompt version + frame count +
    song (table `scan_cache`). A hit skips the analysis entirely. Fallback results are not
    cached, so the next upload of that video tries Claude again.
- **Processing queue** (`backend/app/pipeline.py`):
  - Two background worker threads, started and stopped with the app. Completing an upload
    queues the clip.
  - Status: `uploaded -> analyzing -> analyzed -> passport_checked -> available`, or `failed`
    with a reason the fan can read.
  - A conditional UPDATE claims each clip, so it is never analyzed twice. At startup, clips
    left unfinished by a crash are reset to `uploaded` and queued again.
  - After the scan, the Clip Passport is evaluated again with the scanned song; foreground
    faces add a note that Privacy Guard blurs them before any artist use.
  - Frames stay in `data/frames/<clip id>/` for the next stages.
  - `GET /api/clips/{id}` (owner only) returns the status, its label, the record, the
    Passport and the points. `GET /api/me/clips` returns the same per clip.
- **Fan Rewards v1** (`backend/app/rewards.py`):
  - Points per clip = 50 x quality x length factor (full from 10 s, at least 0.3), at least 1.
  - At most 500 points per ticket; points are valid 90 days.
  - 0 points while a clip is held by the Passport (under 16 without a parent), and 0 for a
    video already uploaded before (same SHA-256, any fan).
  - Awarded once per clip (unique index plus a lock). `GET /api/me/points` returns the balance,
    what is left under the cap, the next expiry and every entry.
- **Database**: schema v3.
  - New clip statuses and columns (`scan_started_at`, `available_at`); the `mock_fallback`
    scan mode; the `scan_cache` table; `points.detail`.
  - SQLite cannot change a CHECK constraint, so `init_db()` rebuilds the `clips` table of an
    older database inside a transaction, keeping every row and every reference. Old statuses
    `queued`/`scanning`/`scanned` become `uploaded`, so those clips are analyzed again.
- **Fan page** (`frontend/js/fan.js`, `css/style.css`). Each clip in My clips shows:
  - a live step tracker (Uploaded -> Analyzing -> Analyzed -> Passport checked -> Available),
    or the failure reason. The page asks `GET /api/clips/{id}` every 1.5 s while a clip is
    unfinished, every 5 s when offline, and stops when everything is done;
  - the record with an "AI analysis" or "Simulated analysis" badge plus "AI-generated -
    Afterglow", and the fallback reason when Claude was not used;
  - the summary, and a "Full analysis" panel: song and how it was found, key moments with
    energy bars, sponsors with their color, size, position and seconds, faces, quality bars,
    the best part for an edit, and how the analysis was made;
  - the points it earned (or why none) and their expiry;
  - the Clip Passport, marked "Checked after scan", with any notes.

  The ticket card shows the points balance, what is left under the cap and the next expiry.
  Open panels stay open while the list refreshes.
- Config: `AFTERGLOW_SCAN_EFFORT`, `AFTERGLOW_SCAN_TIMEOUT_S`. `/api/health` also reports the
  effort, the timeout and the queue length.
- `README.md` (Moment Scan section, API, config, tests), `.env.example` and `LIBRARIES.md`
  updated. The `anthropic` SDK license is now listed correctly as Apache-2.0 (it changed from
  MIT in 2.0). `httpx2`, which comes with the SDK, is listed too. No new dependencies.
- Tests: 111 (41 new).
  - `test_media.py` (7): extraction on a synthetic clip (signals, frame times, JPEGs without
    metadata), a clip without sound, not a video, missing ffmpeg.
  - `test_moment_scan.py` (17):
    - the mock validates against the schema, is deterministic and finds each sponsor; cache
      by file hash.
    - No personal data in the Claude payload: a clip uploaded through the API, analyzed by
      the worker, with the real HTTP request captured by a fake transport. Checked (body and
      headers): no ticket code, password, fan/clip/upload ID, file name, file hash, exact
      filming time or zone; only expected keys; images are JPEG without Exif/GPS.
    - Fallback works when the API fails: 9 cases (500, 529, 429, connection error, timeout,
      401, refusal, schema mismatch, max_tokens), with the right number of attempts and
      nothing cached.
    - Also: a retry after a bad answer, the 400 retry without server-side fallback, the time
      budget, a sloppy answer fitted to the clip.
  - `test_pipeline.py` (6): upload to available in the background, the status visible while
    analyzing, owner only, unreadable video -> failed, restart recovery, the faces note.
  - `test_rewards.py` (9): formula, awarded once, the 500 cap, expiry, duplicates, held clips,
    the endpoint.
  - `test_db.py`: a stage 1 database migrated with its clips. `test_config.py`: the new
    settings.

### Verified
- `cd backend && ../.venv/Scripts/python.exe -m pytest -q`: 111 passed.
- Server on a separate data folder, `mock` mode:
  - Two synthetic clips (720x1280, 8 s and 12 s) uploaded in 2 MB chunks were `available`
    2-4 s after the upload finished: right song, right sponsor, Passport re-checked, points
    awarded (34 and 43, the 8 s clip x0.8).
- The same server in headless Chrome at a 390x844 phone viewport, driven over the DevTools
  Protocol:
  - three clips picked with the page's own file input went Uploaded -> Analyzing ->
    Available on screen within about 3 s;
  - the ticket card updated by itself (156 -> 239 points);
  - the video uploaded a second time showed "No points: the same video was uploaded before";
  - no JavaScript errors.
- Fallback with no network: the server in `claude` mode with a dummy key and
  `ANTHROPIC_BASE_URL` pointing at a closed local port.
  - 3 attempts, then the clip was `available` after 12 s with "Simulated analysis" and the
    reason "could not reach the Claude API". Nothing left the machine.
- Real `data/` (backed up first): migrated from schema v2 to v3, `/api/health` ok
  (`schema_version` 3, 13 tables), `/app/`, `/docs`, `/api/show` 200, the new endpoints 401
  without a token. No fan was registered there, so both demo tickets are still free.

### Real vs simulated
- **Real:** frame extraction and per-second signals (ffmpeg + NumPy), the record schema and its
  validation, the queue and statuses, the cache, the retry and fallback logic, the Passport
  re-check, points (formula, cap, expiry, duplicates), the live status on the fan page.
  `claude` mode makes a real Claude API call when a key is set.
- **Simulated (labeled "Simulated analysis" in the UI and `_meta.simulated: true`):** every
  record made in `mock` mode, which is the default, and every `mock_fallback` record. Its
  "faces" answer is always "no", because the mock has no face detector.
- All show data stays fictional. Every record carries `ai_generated: true` and the
  "AI-generated - Afterglow" label.
- **Not built yet:** Privacy Guard, Artist Studio + Style DNA, Show Pulse, Challenge Matcher,
  Brand View, Fan Highlight, the role dashboards, simulated fans.

### Known issues
- `claude` mode has not been run against the real API here (no key on this machine). The
  request format, the privacy guarantees and every failure path are tested with a fake
  transport, but the first real run should be checked: answer quality, latency at effort
  `low`, and that the server-side fallback option is accepted for the chosen model.
- The mock never detects faces (always "no"); a face detector arrives with Privacy Guard.
- Loudness is RMS dBFS, not LUFS.
- The mock's sponsor detection looks for exact brand colors. It is tuned on the synthetic
  clips (60/60 correct) and would miss or misread real banners under stage lighting.
- The 500-point cap counts every point a ticket ever earned, expired ones included, so
  expiry never frees room under the cap.
- A re-uploaded video (same SHA-256) earns 0 points, even when the first copy came from
  another fan. Its record comes from the cache, so no new frames are written for it.
- Clip statuses from stage 1 were renamed (`queued`/`scanning`/`scanned` no longer exist);
  `test_db.py`'s round trip now uses `analyzed`.
- On Windows a refused connection takes about 2 s per attempt, so with the API unreachable a
  clip takes about 12 s (3 attempts plus backoff) before the fallback.
- The fan page only follows clips it already knows. A clip uploaded from another device
  appears when the page is reloaded or brought back to the foreground.
- Analysis runs in two threads in the server process. A long queue (many clips at once)
  waits its turn; there is no separate worker process yet.

## Stage 3: the full loop on real data, first dashboards (2026-12-12)

Goal: the whole loop works end to end (clips -> Moment Scan -> Show Pulse gaps -> challenges ->
more clips -> artist edit and sponsor numbers), with a first simple version of every dashboard
on real data from the database. Done and verified.

### Done
- **Demo seed** (`backend/app/seed.py`, `python -m app.seed`, idempotent):
  - 30 simulated fans (tickets `AG-SIM-0001`...`0030`) spread over the five zones (8/7/5/4/6),
    with age groups and Passport choices. Two are under 16: one with a parent's confirmation,
    one without, whose clips are held and never count. Four are 16-17.
  - Simulated fans log in through the normal API. Their password is an HMAC of the server's
    secret, never stored or printed.
  - About 90 "virtual" clips: no video, a Moment Scan record made by the real mock analysis
    from a simulated show (an energy curve with choruses and the encore as the peak, and a
    venue layout that decides which banners each zone sees). They are labeled `simulated`,
    "Simulated analysis" and `_meta.virtual = true`. Ten zone × song-part cells are left
    empty on purpose: those are the demo's coverage gaps.
  - 10 synthetic videos (`scripts/make_synthetic_clip.py`), uploaded as simulated fans through
    the same API as a fan's phone (login, 2 MB chunks, complete), then analyzed by the real
    pipeline. Source "synthetic".
- **Asset ingest** (`scripts/ingest_assets.py`, idempotent): turns the 12 AI-generated videos in
  `assets/clips/` into fan clips.
  - Normalized with ffmpeg: vertical 720x1280 (crop position per clip), at most 15 s and 30 fps,
    "AI-generated - Afterglow" on screen. The generator's metadata is replaced by ours: the
    label, where the video and audio came from, and `creation_time` = the filming time.
  - The clip's own generated sound is always replaced by a section of a track from
    `assets/music/`; if the clip had sound, it stays 18 dB under the music.
  - Angles of one moment (`moment_groups.json`, or a shared prefix such as `peak_a`/`peak_b`)
    get the same track at the exact same offset. Other moments get other sections: calm clips
    a quiet one, energetic clips a loud one (from per-second track loudness, avoiding fades and
    silence). The plan is stored in the database, so re-runs never move a moment.
  - Each track gives the setlist song (`Neon Tide.mp3` -> Neon Ferry, `Glass Hours.mp3` -> Glass
    Tide, `Afterglow.mp3` -> Afterglow). The filming time is the song's start + the offset.
    Every angle of a moment goes to a different simulated fan in its zone.
  - ffprobe check on every output: exactly one audio stream, one video stream, 720x1280,
    at most 15 s. Then the upload goes through the fan API with source `ai_generated`, shown
    as "AI-generated demo content": Moment Scan, Passport and points like any clip.
    `--dry-run` prints the plan.
- **Show Pulse** (`backend/app/show_pulse.py`, `GET /api/pulse`):
  - per second of the show: the mean energy of the clips filming it, a 9 s average (blank
    where nobody filmed) and the number of clips;
  - up to 6 top moments, at least 45 s apart;
  - per song: clips, mean and peak energy, share filmed;
  - coverage per zone × song: clips, seconds, share. Zone energy is hidden below 5 clips
    (k-anonymity);
  - gaps: a third of a song (opening, middle, closing) with less than 4 s filmed from a zone,
    ranked by the show's energy there.

  Only available clips whose Passport allows anonymous show totals count; held clips never do.
- **Brand View** (`backend/app/brand_view.py`, `GET /api/brand`): raw exposure = seconds in view
  × size weight (small 0.5 / medium 1 / large 1.5) × position weight (center 1, edge 0.8,
  corner 0.6) × (1 + show energy at that second). Per sponsor: total, share, by song, by zone
  (zones with fewer than 5 clips hidden and merged), by position, by size. Labeled "raw, not
  coverage-adjusted".
- **Challenge Matcher v1** (`backend/app/challenges.py`):
  - one challenge per Show Pulse gap, opened and closed by `sync()` (after every available
    clip, after the seed, before each list). A unique index on the active gap key prevents
    duplicates.
  - `GET /api/challenges` (with a token: the fan's zone first and their status),
    `POST /api/challenges/{id}/accept`, `POST /api/challenges/{id}/complete` (own clip,
    available, uploaded after the challenge, counts for show totals, at least 4 s from the
    zone inside the window; clear 4xx messages otherwise).
  - When a clip becomes available, the challenges its fan accepted that it covers complete
    automatically. Reward: 20 + 30 × gap importance points, within the 500 cap, once per fan.
    Challenge points are a new points reason.
- **Artist Studio v1** (`backend/app/studio.py`): `GET /api/studio/songs`, `GET /api/studio/clips`,
  `POST /api/studio/edits`, `GET /api/studio/edits[/{id}[/video]]`.
  - Usable clips: available, with a video file, Passport allows artist edits, no foreground
    faces (until Privacy Guard).
  - Clips overlapping at least 1 s in show time are angles of one moment. The edit cuts between
    them every 1.25 s while one audio track runs on. Single clips give their best part (at
    most 6 s). The strongest segments go in, up to 20 s, in show order.
  - One ffmpeg pass renders 720x1280, 30 fps, H.264 + AAC. "AI-generated edit - Afterglow" is on
    screen for the whole edit (below the clip's own label) and in the metadata. If the label
    cannot be drawn, the edit fails instead of going out unlabeled.
  - No fan names, tickets or credits anywhere; the provenance (clip ids and cuts) stays in the
    database.
- **Fan Link**: `POST /api/fanlink/demo-ticket` issues a fresh simulated demo ticket (at most 500).
- **Uploads**: a `source` field. Only simulated fans may upload `synthetic` or `ai_generated`
  clips. Clips show a source label.
- **Database**: schema v4 (the clip sources `ai_generated` and `asset`, `uploads.source`,
  `challenges.gap_key` + the unique index on active gaps). Older databases are migrated in place.
- **`media.py`**: a shared `drawtext` helper with font discovery (`AFTERGLOW_FONT` overrides),
  and the H.264 encoder, or MPEG-4 when libx264 is missing.
- **Dashboards** (`frontend/dashboard.html`, `js/dashboard.js`, Chart.js 4.4.1 from a CDN): tabs
  Artist / Sponsor / Organizer, on live API data, with a "what these numbers are" card (how many
  clips are simulated, synthetic, AI-generated or real).
  - Artist: songs with usable clips and moments, "Render edit", a player with how the edit was
    cut, every edit.
  - Sponsor: a tile per sponsor, raw exposure by song (grouped bars in the sponsors' colors),
    by zone (hidden zones marked), and where in the frame (3×3 grid) and by size.
  - Organizer: tiles, crowd energy per second with song bands and the top 3 moments labeled,
    clips per second on the same time axis, coverage zone × song (one-hue scale, gaps marked
    ⚠), and the gaps with their challenges (open / covered, fans on it, completed).
  - Every chart has a table with the same numbers. Colors were checked with a colorblind-safety
    validator against the dark background.
- **Fan page**: a Challenges card (the fan's zone first, other zones folded). "Take this
  challenge" also sets "When was it filmed?" to the challenge's window (simulated time). The
  card shows status and points. The sign-up form has "Get a fresh demo ticket". Clips show
  their source label. Links to the dashboards. The service worker cache is now v3.
- **`scripts/reset_demo.sh`**: one command to a clean demo. It wipes the data folder, creates
  the database, runs the seed and the ingest.
  - It refuses while a server answers on the port, and refuses folders that do not look like
    an Afterglow data folder.
  - It asks first (`--yes` skips the question). `--mock` stays offline, `--quick` makes 3
    synthetic clips.
- **`scripts/smoke_flow.py`**: the whole loop through the API, OK/FAIL/SKIP per step.
  1. Demo ticket and sign-up in the top gap's zone, then take that gap's challenge.
  2. Synthetic clip filmed in the window. Chunked upload where the connection drops in the
     middle of chunk 2; resume from the server's byte; sha256 check.
  3. Wait for available.
  4. Show Pulse coverage +1 and the gap closed; Brand View +1 for the detected sponsor; the
     challenge completed with points and gone for others.
  5. The clip usable in Studio and an edit rendered.

  Runs against a live server (`--base-url`) or `--in-process`; exit code 1 on any FAIL.
- **Docs**: `assets/AI_TOOLS.md` (per tool: name, provider, license, plan, date, prompts, with
  **TO FILL IN** fields; which file came from which tool); a new "AI tools for demo content"
  section and Chart.js in `LIBRARIES.md`; `assets/clips/README.md` (`moment_groups.json`
  format); `assets/music/README.md` (track matching); `README.md` (load the demo, dashboards,
  scripts, API).
- **Tests**: 152 (41 new).
  - `test_show_pulse.py` (7), `test_brand_view.py` (6), `test_challenges.py` (5, including
    challenges without a time window and unpublished drafts).
  - `test_seed.py` (6): seed twice = no new rows; fans, zones and Passport choices; virtual
    clips labeled simulated, with points, held clips never counted, exactly the designed gaps;
    synthetic clips through the real pipeline; real fans cannot upload demo sources.
  - `test_ingest.py` (7): temporary assets with a manifest group, a prefix group, a clip without
    sound and a quiet/loud track.
    - Every clip goes through the fan flow as `ai_generated` and is labeled.
    - Exactly one audio stream at 720x1280.
    - Angles share the offset and their audio correlates above 0.9 although their own sounds
      differed; different moments do not overlap; calm goes to the quiet half, high to the
      loud half.
    - A re-run adds nothing and keeps the plan. Also: grouping rules, a second audio stream is
      rejected, track-to-song matching.
  - `test_studio.py` (6): moment grouping, multi-angle cuts with one audio, the single-clip best
    part, the length limit. Through the API: a two-angle edit (720x1280, one audio stream,
    label in metadata, no fan details, private clips refused 422, empty 409, unknown song 404).
    No font means a failed render, never an unlabeled one.
  - `test_smoke_flow.py` (2): the smoke flow in-process, every step OK; a failed first step
    skips the rest.
  - `test_pwa.py`: every file the service worker pre-caches is served; the dashboard and the
    challenges card are there.

### Verified
- `cd backend && ../.venv/Scripts/python.exe -m pytest -q`: 152 passed.
- `scripts/reset_demo.sh --yes --mock --quick` on a scratch data folder: 37 s. Then
  `scripts/smoke_flow.py` against a live server on it: **13 OK, 0 FAIL, 0 SKIP**.
  - The server kept exactly the 146,338 bytes that arrived before the connection dropped, and
    the upload resumed from there.
  - The clip was available 1.6 s after completing; the gap closed (10 -> 9); Lunora Mobile
    48 -> 49 clips.
  - The challenge completed automatically (+38 points), and an edit rendered.
  - No errors in the server log.
- The dashboard in headless Edge (1280 px), all three tabs with real data: charts, tables, the
  coverage map. Fixed after looking: the two time charts' axes did not line up, and the coverage
  scale was too coarse for per-zone shares (9-35%).
- The fan page in headless Edge at 390x844 (DevTools Protocol), as a new demo fan in Stands:
  4 challenges in their zone, 5 folded under other zones. "Take this challenge" switched it to
  Accepted and set "When was it filmed?" to that window.
- Edit frames checked: the edit label sits under the clip's own label (they overlapped before);
  the 4-angle cut of the encore moment alternates angles in sync.
- Real `data/` (only the 2 unused demo tickets in it; backed up first):
  `scripts/reset_demo.sh --yes` in 58 s.
  - 112 clips counted: 90 simulated, 10 synthetic, 12 AI-generated. 2 more are held by the
    Passport.
  - 10 gaps = the 10 designed ones, 10 open challenges.
  - Studio has usable clips for every song (Afterglow: 9, 3 multi-angle moments).
  - `scripts/run.sh` serves `/app/`, `/app/dashboard.html`, `/docs`, and all the new endpoints
    answer. No fan has registered, so `AG-DEMO-0001/0002` are still free.

### Real vs simulated
- **Real:** the upload, Moment Scan pipeline, Passport, points and challenge logic that every
  video clip goes through; ffmpeg normalization, audio replacement and the ffprobe check;
  Show Pulse, Brand View and Challenge Matcher math over whatever is in the database; Studio
  planning and rendering; the dashboards and the fan page reading the live API.
- **Simulated (labeled in the UI):**
  - the 30 fans and their tickets, ages and choices;
  - the about 90 virtual clips: numbers only, "Simulated analysis", "simulated (no video)";
  - the filming times of seeded, ingested and challenge clips (simulated time);
  - every Moment Scan record in `mock` mode, the demo default.
- **AI-generated demo content (labeled "AI-generated demo content" and "AI-generated -
  Afterglow"):** the 12 videos and 3 music tracks. Their tool names and licenses are still to
  be filled in, in `assets/AI_TOOLS.md`.
- **Synthetic:** the 10 ffmpeg videos ("Synthetic demo clip (ffmpeg)").
- **Not built yet:** Privacy Guard (face blur, C2PA), Style DNA (3 variants and learning the
  artist's taste), coverage-adjusted Brand View with placement suggestions and the printable
  report, TF-IDF + Thompson-sampling challenge matching with caps and sponsored challenges,
  Fan Highlight, role logins for the dashboards.

### Known issues
- In `mock` mode Moment Scan finds no sponsors on the AI-generated clips. It looks for exact
  brand colors, and real-looking banners under stage light do not match. So those 12 clips
  add nothing to Brand View; `claude` mode should read the banners (not run with a real key
  here).
- The mock never reports faces. In `mock` mode Studio therefore also uses AI-generated clips
  that show (generated, not real) people up close; Privacy Guard will blur them.
- Brand View is raw: a moment many fans filmed counts more. The coverage-adjusted version is
  next.
- k=5 hides most per-zone energy values in this small demo (14 of 25 cells after the reset).
- The dashboards have no role login: anyone who can open the page sees all three tabs.
- `POST /api/fanlink/demo-ticket` lets anyone mint up to 500 demo tickets. Demo only; remove or
  protect it for a real launch.
- Simulated fans' passwords derive from the server secret, so whoever holds the secret (in the
  database, or `AFTERGLOW_SECRET_KEY`) can log in as them. Demo only.
- No AI track yet for Paper Comets and Low Orbit Love. The ingested clips cover three songs; the
  synthetic and virtual clips cover the rest.
- The AI generator's own metadata (Kling `ProduceID`) is dropped on normalize. Our metadata
  states the origin instead; a C2PA manifest comes with Privacy Guard.
- With a fan token, `GET /api/challenges?status=active` also returns the closed challenges that
  fan took part in (so they can see their result). Others see only open ones.
- Every `smoke_flow.py` run leaves a demo fan, a clip and an edit behind and closes one gap. Run
  it on a demo database and reset afterwards.
- `reset_demo.sh` in `claude` mode sends the 22 demo videos to Claude (frames + numbers only);
  `--mock` keeps it offline.
- The dashboard charts need the Chart.js CDN. Offline, the tables still show every number.

## Stage 4: the loop, live: Show Pulse -> Challenge Matcher -> new clips (2026-12-12)

Goal: Show Pulse finds the gaps, the Challenge Matcher sends fans there, new clips close the gap, all
visible live. Done and verified.

### Done
- **Song sections** (`config.py`, `SECTION_TEMPLATE`, `song_sections()`, `section_at()`): every setlist
  song split into intro, verse 1, chorus 1, verse 2, chorus 2, bridge, final chorus, outro, by fixed
  fractions of its length. **This adds fictional show data** (the setlist times are unchanged): it is
  what lets a challenge say "Glass Tide chorus 1". In a real show these would come from the
  production's timecode cue sheet. The seed's simulated choruses (33%, 60%, 86% of each song) fall
  inside the three chorus sections.
- **Show Pulse** (`show_pulse.py`, rewritten around the same helpers):
  - Per-second energy = 0.7 × the clip's measured signal (sound 60% + motion 40%) + 0.3 × Moment
    Scan's key-moment energies, interpolated. The clips' sound level is also its own series. Both 9-s
    averages; peaks are named by section ("Afterglow final chorus").
  - Moments: the 40 sections with their energy (estimated from the song where nobody filmed); the top
    half by energy are "high energy". Each has a focus window: its 20 most intense seconds.
  - Useful clip = Moment Scan quality ≥ 0.4. Coverage zone × song counts useful clips.
  - k-anonymity by **fans** (was by clips): a zone where 1-4 fans contributed is never shown alone. It is
    merged with the next smallest zone(s) until the row has ≥ 5 fans and ≥ 2 zones (so it cannot be
    recovered by subtracting the other rows from the totals); all zones together under 5 fans = one
    suppressed "All zones" row. A cell's energy is hidden below 5 fans. In the demo, Back-Right
    (4 fans) is merged with Back-Left; a fifth fan in Back-Right splits it out again (seen live).
  - Gaps: a high-energy section that a zone's useful clips film for less than 4 s. Ranked by
    importance = section energy × deficit (1 - covered/4 s). Replaces the stage 3 "thirds of a song".
  - `GET /api/pulse/version`: a cheap token over clips, challenges, events and points.
- **Challenge Matcher** (`matcher.py`: algorithms, no database; `challenges.py`: database and API):
  - One challenge per gap, titled like "Glass Tide chorus 1, from Back-Left, 20 s", for the gap's focus
    window; reward 20 + 30 × importance. Closing reasons: `covered`, `not_a_gap`, `budget`.
  - TF-IDF: a challenge is a document of tokens (zone, song, section kind, sponsor, encore); a fan is a
    document of what their clips filmed plus their zone. Relevance = cosine. The fan sees why ("you're
    in Stands · you filmed Glass Tide · you film choruses").
  - Thompson sampling: per challenge, Beta(take | shown) × Beta(film | taken). Empirical Bayes: the prior
    is the rate over all challenges (worth 4 observations); a challenge also borrows half the counts of
    its family (same song + section kind, or same sponsor), because a gap closes after one clip and
    never collects much data itself. Score = sampled rate × (0.25 + relevance) × (0.5 + importance).
  - Caps: up to 3 offers at once, 2 taken at a time (409 beyond), none once the ticket has its 500
    points (409 on accept). An offer not taken within 5 min lapses and may come back after 10 min;
    "Not for me" removes it for good; dismissing a taken challenge drops it.
  - Bandit update: the events (shown, accepted, completed, dismissed, expired) are the counts; a
    "Not for me" followed by taking it after all counts correctly.
  - Completion now also needs a useful clip ("too shaky, dark or quiet to fill the gap" otherwise).
  - Sponsored challenges: `POST /api/challenges/sponsored` (a fictional sponsor, a song section, any zone
    or one, points per clip, a budget). Labeled "Sponsored by …"; several fans can complete one; it
    closes when the budget cannot pay another reward. Points still count toward the fan's cap.
  - `GET /api/challenges/summary`: funnel (real and simulated fans separately), caps, what was learned
    per family, sponsor budgets.
  - **API change**: with a fan's token, `GET /api/challenges` now returns the fan's offers and the
    challenges they took (not every active one); without a token it still lists everything. The `part`
    field became `section`. New endpoints: `/dismiss`, `/sponsored`, `/summary`.
- **Simulated fans and the live demo** (`demo.py`, `seed.py`):
  - Each simulated fan has 2 favorite songs (they film them more), an eagerness and a skill. Each
    challenge has a hidden appeal and difficulty, mostly shared by its family; a few are close to
    impossible. Only the simulated behavior uses these; the matcher never sees them.
  - `POST /api/demo/live-tick?fans=4`: fans who took a challenge earlier film it now (a virtual clip in
    the challenge window, through the same insert as the seed, then the real `on_clip_available`) or
    give up; then a few fans get offers from the real matcher and take or ignore them. Tick N's choices
    are seeded by N. Real fans are never touched.
  - `GET /api/demo/bandit-simulation`: the seeded fans (with what the seed has them film) and one gap
    challenge per zone and intense section (100), the same caps; 10 rounds, 40 simulated shows per
    policy; matcher, TF-IDF only and random. Cached per server process (about 2 s).
- **Seed** (`seed.py`): every zone films every section (201 virtual clips) except 13 designed blind
  cells, all in intense sections; clips are given to fans of the zone, three times as likely when it is a
  favorite song. The synthetic plan uses sections. Three sponsored challenges (Zentrix: the confetti
  moment, Lunora: the LED wall, Quilla: the lighters). `insert_virtual_clip()` is shared with the live
  demo.
- **Database**: schema v5 (`challenges.section`, `budget_points`, `closed_reason`,
  `challenge_events.detail`, an index on (fan, challenge)). Migrated in place.
- **Organizer dashboard**: polls the version every 4 s and reloads Show Pulse, the challenges, the
  summary and Brand View on a change (charts update in place, no flash); a live line and a feed
  ("✓ Gap closed: …", each simulated step, sponsored launches); covered gaps flash in the table.
  - Energy chart: energy and sound level (one axis, both 0-1), the top moments, and the open gaps as
    warning-colored marks at their focus windows (named in the tooltip).
  - Coverage heatmap: useful clips per zone (or merged zones) × song, ⚠ per gap section, a k note.
  - Ranked gaps with their challenge (reward, offered, taken, filmed), and the covered ones.
  - Challenge Matcher: funnel tiles and what it learned per family (expected rate).
  - Matcher vs random chart (labeled "Simulation", with its assumptions on the card), table view with
    TF-IDF only.
  - "Simulate one step" and "Auto: every 5 s" for the pitch.
  - Colors checked with the dataviz validator against the panel surface `#171329`: blue/orange (energy,
    sound) pass every check; the random baseline uses the recessive lavender on purpose.
- **Sponsor dashboard**: sponsored challenges with budget used, and a form to launch one.
- **Fan page**: the Challenges card shows the matcher's offers: title, reward within the cap, "Picked for
  you", "Sponsored by …" (with the sponsor's color), "Why you", "Take this challenge" / "Not for me",
  then "Use for my next upload" / "Drop it", and a caps note. It refreshes every 15 s while visible.
  **Removed**: the folded "Challenges in other zones" list (fans now see only what the matcher picks).
  Service worker cache v4.
- `scripts/smoke_flow.py`: uses sections and merged coverage rows; takes the gap's challenge from the
  open list and says whether the matcher had offered it.
- README updated (fan steps, dashboards, API). No new dependencies.
- Tests: 185 (33 new; some stage 3 tests rewritten for sections and the matcher).
  - `test_show_pulse.py` (16): sections, blended energy, gap detection and ranking (calm sections are not
    gaps; a blurry clip does not cover; 3 s gives deficit 0.25), k-anonymity zone groups (5 cases), merged
    coverage rows, cell energy hidden below 5 fans, the version endpoint.
  - `test_matcher.py` (12): TF-IDF relevance and reasons, the bandit update, Thompson sampling learning to
    prefer the challenge fans film, family and empirical-Bayes pooling, the caps (6 cases), the
    simulation: matcher closes more gaps than random, deterministic.
  - `test_challenges.py` (13, on a private copy of the seeded show): designed gaps become titled
    challenges; sync; offers within the caps (3 offers, 2 taken, drop, other zones refused); no offers at
    500 points; offers lapse, come back, "Not for me" is final; bandit counts from events; sponsored
    budget closes the challenge; a shaky clip does not fill a gap; an uploaded clip closes its gap live.
  - `test_demo.py` (3): live ticks accept, ignore, film and close gaps without touching real fans; caps
    hold; the simulation endpoint.
  - `conftest.py`: `seeded_template` (seeded once per session, no videos) and `seeded_copy`.

### Verified
- `cd backend && ../.venv/Scripts/python.exe -m pytest -q`: 185 passed.
- Real `data/` (only the 30 simulated fans, no events, no edits) backed up to
  `../afterglow-checkpoints/data-backup-before-stage4/`, then `scripts/reset_demo.sh --yes --mock`
  (63 s). Show Pulse: 221 clips, 20 intense sections, 13 gaps = the designed ones (Afterglow chorus 1
  from Back-Left is ranked lower: an AI clip films 1 s of it), Back-Left + Back-Right merged, 16 open
  challenges (3 sponsored).
- `scripts/smoke_flow.py` against `scripts/run.sh`: **13 OK, 0 FAIL, 0 SKIP**. The fan was offered the
  top gap ("Afterglow final chorus, from Back-Right, 20 s") among their 3 offers; upload with a dropped
  connection resumed; the gap closed (13 -> 12) and the challenge completed automatically (+45 points);
  Back-Right split out of the merged row (5 fans now).
- Headless Edge over the DevTools Protocol, same server: **15/15 checks**. Organizer tab loads gaps and
  the simulation chart; two "Simulate one step" clicks filled the feed (12 -> 9 open gaps); a gap closed
  through the API alone appeared on the dashboard **3.5 s later with no click**, announced in the feed;
  a sponsored challenge launched from the sponsor form; the fan page at 390×844 showed 3 matched offers
  with "Why you", no horizontal scroll, "Not for me" replaced an offer, "Take" set the filming time; no
  JavaScript errors. Screenshots checked by eye. Fixed after looking: a simulation tile claimed "fewer
  wasted offers" that the numbers did not support (11.4 vs 11.3 per 100 offers); it now compares with
  TF-IDF only, in words chosen from the numbers.
- Simulation (40 simulated shows, 100 gaps, 29 fans, 10 rounds), gaps closed:

  | round | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
  |---|---|---|---|---|---|---|---|---|---|---|
  | matcher (TF-IDF + Thompson) | 9.7 | 18.5 | 27.0 | 35.1 | 41.2 | 45.2 | 48.4 | 51.4 | 54.5 | 56.3 |
  | TF-IDF only | 13.1 | 22.9 | 30.6 | 36.0 | 40.9 | 45.0 | 49.2 | 52.4 | 54.7 | 56.6 |
  | random | 8.7 | 15.5 | 22.9 | 29.3 | 34.7 | 40.0 | 44.7 | 49.1 | 52.7 | 55.6 |

  The matcher closes more gaps than random in every round (+19% after round 5); random catches up at
  the end, when every fan has seen what they can film.
- After all checks the demo was reset again: 30 simulated fans, 13 gap + 3 sponsored challenges, no
  challenge events; `AG-DEMO-0001/0002` are free. The server log had no 500s and no app errors.

### Real vs simulated
- **Real:** Show Pulse math (energy blend, sections, useful clips, k-anonymity grouping, gap ranking),
  the matcher (TF-IDF, Thompson sampling, caps, offers, budgets), the events and points, completion
  rules, the live polling, every endpoint, the fan page and dashboards.
- **Simulated (labeled):** the song sections (fictional show data); the 30 fans, their tastes, eagerness
  and skill; each challenge's hidden appeal and difficulty; every live-demo step and its clips
  ("Simulated fans", "simulated (no video)"); the bandit-vs-random chart ("Simulation", with its
  assumptions on the card). Sponsored challenges use the fictional sponsors.
- **Not built yet:** Privacy Guard, Style DNA, coverage-adjusted Brand View with placement suggestions
  and the printable report, Fan Highlight, role logins.

### Known issues
- **In the simulation, Thompson sampling adds no gaps over TF-IDF alone** (56.3 vs 56.6 at the end;
  TF-IDF only is ahead in rounds 1-4, about level after). The matcher beats random in every round, which
  is what the chart shows; the TF-IDF-only line is in its table view, and a tile says it in words. Each
  gap closes after one clip and is offered only to its zone's fans, so there is little to learn per show.
  Learning across shows would help; not built. Thompson sampling was not tuned to win.
- The simulated fan behavior (tastes, attention, difficulty) is invented; the simulation shows what the
  method does under those assumptions, not measured results.
- With no clips there is no energy, so there are no "high energy" sections and no gaps (an empty show
  has no challenges). The threshold is relative: the top half of the sections.
- A challenge keeps the window it was created with; the gap's focus window can drift by a second as
  clips arrive (the smoke flow shows 18:15-18:35 for the gap, 18:16-18:36 for its challenge).
- Gaps and challenges name a zone even with fewer than 5 fans (fans need to know where to film from);
  they say only that a moment is missing there. Brand View's per-zone table still hides by clips, not
  fans.
- In the demo the top moment is Neon Ferry at 1:16, not the encore: two AI-generated clips there carry
  a loud mastered track. Real data, but worth knowing for the pitch.
- For simulated clips the sound-level line almost covers the energy line (their sound follows the
  simulated energy); it differs on the AI-generated and synthetic clips.
- `/api/demo/*` and `/api/challenges/sponsored` have no login (demo). Disable or protect them for a launch.
- Live updates poll every 4 s and reload four endpoints on a change (Show Pulse about 40 ms); fine for a
  demo; server-sent events would scale better.
- A fan who takes a challenge and never films or drops it gives the bandit no failure signal.
- Offer lapse (5 min) and cooldown (10 min) are wall-clock; the live demo's simulated fans decide at once.
- The fan page repeats the caps (3 offers, 2 taken) as constants in `fan.js`.
- After a pitch with live steps, `scripts/reset_demo.sh --yes --mock` (about a minute) brings the gaps
  back; there is no "reset the live demo" button.

## Stage 5a: design foundation (2026-12-12)

Look only: no behavior, endpoint or data change, except a small `/api/connect` for the QR codes and a
`/favicon.ico` route.

### Done
- `CLAUDE.md`: the "## Design" section appended; the Stack line now says the frontend libraries are
  vendored in `frontend/vendor/`.
- Vendored (no CDN at runtime; pinned, licenses in each folder and in `LIBRARIES.md`): Chart.js 4.6.3,
  Lucide 1.91.0, Motion 15.0.2, qrcode-generator 2.0.4; fonts from Fontsource (OFL-1.1): Bricolage
  Grotesque 5.3.1 (variable wght/wdth/opsz) and Schibsted Grotesk 5.3.1 (variable wght), latin +
  latin-ext woff2.
- `frontend/css/tokens.css` (colors, type scale 13-72, spacing 4-72, radii, easing and durations, paper
  variant for print) and `frontend/css/base.css` (fonts, typography, layout helpers, buttons primary /
  secondary / ghost with every state, inputs, tables, the muted label, text tabs with an accent
  underline, 1px list rows, the 9:16 media frame, empty states, inline status lines, the 2px upload
  line, disclosures, reduced motion). `css/style.css` rewritten as the page layer on top.
- `frontend/js/ui.js` (`UI.go` with View Transitions and an instant fallback, `UI.icons`, number / time /
  list formatting, `UI.label(kind)`), `frontend/js/chart-theme.js` (one Chart.js theme: no legend,
  direct end labels, light horizontal grid, neutral series plus the accent).
- Fan page and dashboards restyled. Removed: emoji and symbol glyphs, pill badges, gradients and
  gradient text, glow, tile grids and hero-metric rows, the skill-style meters, the blinking live dot,
  `alert()`s. Now: one display title per screen (the dashboards lead each tab with one sentence holding
  the number that matters), statuses as words, labels as small muted text, tiles as sentences or tables,
  processing steps as words, the setlist as a concert-program table, errors inline where they happened,
  two-step inline confirms instead of dialogs, the coverage table on a neutral ramp with gaps marked by
  a coral rule and the word "Gap". Same ids, endpoints and behavior; `test_pwa` passes unchanged except
  the icon color.
- App icon redrawn flat: a coral disc on `#141112` (no gradient, no glow); manifest colors updated;
  `test_pwa` now expects the new background `(20, 17, 18)` in the icon corner.
- Service worker: cache `afterglow-shell-v5`, now with the new CSS / JS, vendored libraries and fonts.
- Dashboard: "Open on a phone" shows QR codes made locally; `GET /api/connect` returns the address
  phones can open (the LAN address when the server listens on the network, otherwise this computer only,
  said in the panel).
- `scripts/design_lint.py` (gradients, backdrop-filter, text-shadow, colored or extra box-shadows, round
  corners outside record button / avatars, emoji and symbol glyphs, banned words, CDN URLs, fonts outside
  the list, looping animations, overshooting easing, blocking dialogs, `<progress>`), `docs/DESIGN-CHECK.md`
  (manual checklist), `backend/tests/test_design.py` (lint passes and catches planted problems, pages load
  only local files, `/api/connect`). `scripts/checkpoint.sh` accepts `5a`.

### Verified
- `python scripts/design_lint.py`: **0 problems in 13 files**. On the five stage-4 pages and scripts it finds 114
  (gradients, colored shadows, 999px pills, emoji, CDN, `alert()`, looping animations).
- `pytest -q`: **189 passed**. `scripts/smoke_flow.py` against `scripts/run.sh`: **13 OK, 0 FAIL, 0 SKIP**.
- Design check (headless Edge over the DevTools Protocol, 390×844 and 1440×900, fan page signed out and
  signed in as a simulated fan, dashboard Artist / Sponsor / Organizer), every screenshot looked at:
  no request left the machine (fonts, icons, libraries all local); both fonts loaded; no horizontal
  scroll; at most one primary button per screen (Create account, Film a clip, Launch challenge, Simulate
  one step; the Artist tab has none yet); one display title; labels for simulated and AI content
  present; Tab reaches every control with a 2px outline. Fixed during the check: coral was on every
  reward and points number (now text; coral stays on the main action); a second coral number on the
  Organizer tab; the "Caps" label widened the phone page by 7 px; wide tables squeezed on the phone (now
  a minimum width, scrolling in their own box); a skipped view transition logged an unhandled error;
  the tab focus outline was clipped by the scrolling tab strip; mixed cells like "317.3, 242 s, 30" used
  tabular figures (see below).
- Contrast: muted `#a39a94` on `#141112` 6.8:1, coral on `#141112` 6.7:1, ink on coral 6.7:1, coverage
  ramp text at least 4.67:1.

### Real vs simulated
- Unchanged from stage 4. Every simulated block keeps a "Simulated" (or "Simulated fans", "Simulation",
  "Simulated analysis") label; AI content keeps "AI-generated - Afterglow".

### Known issues
- Schibsted Grotesk's tabular figures also widen commas, periods and colons. Tabular figures are used
  only in single-number columns; mixed cells (time ranges, "242 s, 30") are right-aligned with
  proportional figures (`table.data .r`).
- Chart.js draws on a canvas, which cannot switch on tabular figures: axis ticks use proportional digits
  (they are right-aligned). The table under each chart has the same numbers in tabular figures.
- The QR code points to `127.0.0.1` when the server listens only on this computer
  (`AFTERGLOW_HOST=127.0.0.1`); the panel says so. `scripts/run.sh` listens on the network by default.

## Stage 5b: Clip Review, the swipe (2026-12-12)

### Done
- `db.py` schema v6 (idempotent, nothing dropped): `clip_reviews` (one row per artist and clip, like /
  nope, reasons, a note of at most 140 characters enforced by the table too, `simulated` flag) and
  `artist_prefs` (the learned weights, decision count).
- `backend/app/clip_review.py`:
  - Features per clip from its Moment Scan record: stability, sharpness, sound, energy of its strongest
    moment, stage share, peak moment, sponsor in view, foreground faces, length, plus one-hot zone and song.
  - Bayesian online logistic regression in NumPy (diagonal Gaussian posterior, Laplace approximation; the
    prior is the L2 term). A quick reason adds a second update (weight 1.5) that sees only its feature;
    the swipe itself then counts 0.4, because the reason already explains the skip. "Not our look" only
    counts; the note is stored and shown, never parsed.
  - The weights are the replay of every stored decision, so undo restores them exactly.
  - Queue by predicted like probability; about 1 card in 5 by Thompson sampling, labeled "Picked to learn
    your taste". The same state gives the same queue, so a refresh does not reshuffle.
  - One-sentence explanation from the largest learned shifts; below 5 decisions it makes no claim.
- API: `GET /api/artist/review/queue`, `POST /api/artist/review` (posting the last clip again amends its
  reasons and note), `POST /api/artist/review/undo`, `GET /api/artist/preferences`,
  `POST /api/artist/preferences/reset`, `GET /api/artist/review/clips/{id}/video` (Passport-approved clips
  only), and `POST /api/demo/review/simulate` (simulated).
- `frontend/review.html` + `js/review.js`: one 9:16 clip, muted autoplay loop, tap for sound; drag with
  Pointer Events (up to 8 degrees; past a third of the width it flies out, otherwise it springs back;
  Motion springs without overshoot), Like / No buttons, Left / Right / Z keys, the next 2 clips preloaded,
  and after a "No" a bottom sheet with the reasons and a note. The next swipe closes the sheet and keeps
  what was picked. Cached by the service worker and added to the dashboard's QR codes.
- Dashboard, Artist tab: the taste sentence, "Review clips", the 5 best clips, the decision history,
  "Simulate 10 decisions" (labeled), "Forget what was learned" (two-step).
- The matcher simulation (2.2 s of CPU) is now computed once at server start (`AFTERGLOW_WARMUP=1`, set by
  `scripts/run.sh`) behind a lock, and asked for only on the Organizer tab. Before, the first dashboard
  load after a start slowed every other request for several seconds.

### Verified
- `pytest -q`: 198 passed, then `test_demo` + `test_health` again after the warm-up change (7 passed).
  Tested: with a neutral prior, 10 simulated decisions rejecting shaky clips with "Shaky" rank every stable
  clip above every shaky one, and the opposite taste flips the order; undo restores identical weights;
  clips without artist consent never appear, cannot be reviewed and their video is a 404; the note is
  refused above 140 characters by the API, the function and the table.
- `scripts/smoke_flow.py`: 13 OK, 0 FAIL, 0 SKIP. `design_lint.py`: 0 problems in 15 files.
- Headless Edge: a mouse drag likes, a short drag springs back, Left opens the sheet, Save stores "Shaky"
  and the note, Right then Z undoes; no console errors, no outside requests.
- Design check at 390x844 and 1440x900 (review page, dashboard): pass. Fixed on the way: the explanation
  claimed a taste after 2 decisions; the header pushed the buttons to the screen edge on a phone; the demo
  label wrapped with an indent; number columns sat too close to the next text column.

### Real vs simulated
- **Real:** the model, the queue, every decision made on the review page.
- **Simulated (labeled):** "Simulate 10 decisions" follows an invented taste, on simulated clips without
  video, so the real queue stays full.
- **Estimated:** stage share is not in the Moment Scan record; it comes from the zone and the kinds of key
  moments. "Too dark" maps to sharpness, because there is no brightness measure.

### Known issues
- There is no artist login: anyone who opens the page reviews as Mira Vale (labeled on the page).
- Swiping was tested with a mouse in a headless browser, not yet with a finger on a real phone.

## Stage 5c: Artist Studio + Style DNA (2026-12-12)

### Done
- `backend/app/edit_planner.py`: a style is 8 numbers from 0 to 1: cut speed in the loud parts, shot length
  in the quiet parts, crowd vs stage, cuts on the beat, color and contrast, zoom and motion, peak moments,
  length (8-22 s).
  - Sound: one continuous stretch of the song's AI-generated track when there is one (Neon Ferry, Glass
    Tide, Afterglow), otherwise the clips' own sound. Loudness and onsets are measured from that sound.
  - Clips: Passport-approved only, no foreground faces, ranked by Clip Review score first (the artist's own
    likes and skips count most); the best ones that give enough footage are used.
  - The style is measured back from the planned cuts (`realized`), because 5-12 s clips cannot give every
    style. Render: 720x1280, "AI-generated edit - Afterglow" on screen and in the metadata, no fan credits.
- `backend/app/style_dna.py`: Bradley-Terry over the measured styles (logistic regression on the
  difference, Gaussian prior, full-covariance Laplace posterior, NumPy); "Can't decide" is half a win each.
  Thompson sampling proposes variants and pairs, with a Safe / Explore slider; variants differ where the
  model is least sure. Three variants per request, rendered in the background by one worker.
- `db.py` schema v7: `style_choices` accepts ties (table rebuilt, rows kept, idempotent).
- API: `GET /api/studio/style`, `POST /api/studio/variants`, `GET /api/studio/pair`,
  `POST /api/studio/choices`, `POST /api/studio/prepare`, `POST /api/studio/plan`,
  `POST /api/studio/style/reset`.
- Dashboard, Artist tab (`js/studio.js`): A and B as equal-size players, side by side on a laptop and
  stacked on a phone; "Prefer A", "Prefer B", "Can't decide"; the Style DNA as a dot plot (coral now, gray
  before the last choice, only the dot's transform animates, 200 ms) under the sentence; "Prepare for
  demo"; "Write a plan for the next edit", labeled "Written by Claude" or "Simulated".
- Changed: the "Render edit" button per song is now "Make 3 variants". The simple single edit still exists
  in the API (`POST /api/studio/edits`, used by the smoke flow).

### Verified
- `pytest -q`: 208 passed. `scripts/smoke_flow.py`: 13 OK, 0 FAIL, 0 SKIP. `design_lint.py`: 0 problems in
  16 files.
- Learning, 80 simulated artists with 3 clear preferences, 10 choices on ideal style points: strongest
  preference right in 100%, all three in 98%; agreement on new pairs 80% (50% is a coin flip).
- Learning on real planned edits, 4 invented artists, 12 runs each: after 10 choices the sentence named the
  main preference in 10 to 12 of 12 runs for three of them; the fourth (slow, still, natural) was split
  between its preferences and twice also named one the artist did not have.
- "Prepare for demo": 15 edits in 26 s on this laptop, the first pair after 6 s.
- Design check, 390x844 and 1440x900, every page: pass (no sideways scroll, at most one primary button, no
  console errors, no outside requests). Fixed on the way: the dots widened the page; the slider was coral;
  the sentence named a style on weak evidence (it now needs more, or says "No clear style yet").

### Real vs simulated
- **Real:** the planner, the renders, the model, every choice made on the page.
- **Simulated (labeled):** the source clips (AI-generated or ffmpeg test clips); the written plan in mock
  mode. Crowd vs stage is an estimate, as in Clip Review.

### Known issues
- The Claude-written plan was tested against a fake API only, never with a real key.
- Paper Comets and Low Orbit Love have only ffmpeg test clips and no track, so their edits look and sound
  like test patterns. Afterglow and Glass Tide are the ones to show.
- The model is linear: it can learn "faster" or "slower", not "medium".
- Renders left waiting when the server stops are marked failed at the next start; make new ones.

## Stage 6a: Brand View with coverage-adjusted exposure (2026-12-12)

### Done
- `backend/app/brand_view.py`:
  - Raw exposure is unchanged: seconds x size x position x (1 + show energy).
  - **Adjusted exposure** ("adjusted points") = the raw exposure of each zone and moment / the clips filmed
    there, with or without the logo. A moment is a song section, as in Show Pulse. It is what one average clip
    gave the sponsor in each zone and moment, added up over the show.
  - Adjusted points per 20 s of the show, by song, by zone, and each sponsor's share.
  - **Placement suggestions**: intense moments a zone filmed well (not a Show Pulse gap) where the sponsor was
    never in view. Value = the average clip's seconds there x the sponsor's usual look from that zone x
    (1 + energy). It is the most it could gain: it assumes every one of those clips shows the banner, so the
    sentence says "up to about".
  - Top 3 clips with a real frame of the video (`GET /api/brand/clips/{id}/thumb`).
- Sponsor tab: one sponsor at a time (a select, remembered), opening with the key sentence; timeline (the
  sponsor in its color, others gray), tables by song and zone with a small bar in the adjusted cell, top clips,
  suggestions, all sponsors (totals only), where in the frame. Blocks are in `js/brand.js`, shared with:
- **The report**, `/app/report.html?sponsor=zentrix` ("Open the report" on the tab): paper colors, A4, a page
  break between sections, methodology in two paragraphs, what is simulated.
- **Changed on purpose**: the grouped bar chart of all three sponsors by song and the summary table are gone
  (replaced by the per-sponsor timeline and tables). `/api/brand` keeps every old field and adds new ones;
  `adjusted_for_coverage` is now `true`.
- **Privacy, stricter than before**:
  - Thumbnails come only from clips whose fan chose "Artist may license". The Passport tells everyone else that
    the video is not shared or licensed, so their clips count in the numbers and stay unseen.
  - Per-zone rows are now also hidden for zones with fewer than 5 *fans* (with a partner zone, as in Show
    Pulse), not only under 5 clips.

### Verified
- `pytest -q`: 218 passed (10 new: both formulas, 50 fans vs 2 fans, dilution by clips without the logo, a clip
  across two moments, totals adding up, k-anonymity by fans, suggestions, thumbnails by consent).
- `scripts/smoke_flow.py` on a copy of the demo data: 13 OK, 0 FAIL, 0 SKIP. `design_lint.py`: 0 problems.
- Design check, sponsor tab and report at 390x844 and 1440x900, plus the report printed to PDF (4 pages, no
  dark backgrounds, no split tables): pass. Fixed on the way: the adjusted number was off-screen on a phone (now
  the first column); the timeline's smoothing dipped below zero; "13 min 3 s" broke across two lines.

### Real vs simulated
- **Real:** both formulas, over whatever clips are in the database; the frames shown.
- **Simulated (labeled):** most clips (199 of 225 have no video); every "would have added" number.

### Known issues
- Raw and adjusted are close in this demo (688 vs 588 for Zentrix), because the seed puts about one clip in
  each zone and moment. The gap grows where fans crowd: the encore drops from 102 to 61.
- Zentrix and Quilla show 2 top clips, not 3: only 2 of their videos are licensable. All are ffmpeg test clips,
  because the mock scan finds no logos in the AI-generated videos.

## Stage 6b: Venue Plan (2026-12-12)

### Done
- `backend/app/venue_layout.json`: Riverside Arena (invented), 40 x 30 m, the stage at the top, the five zones,
  88 wall segments of about 2 m, 11 mount points. Walls are seen from one side only, so people in the stands look
  over the front of the stands.
  - **Banner positions, and why**: Zentrix left of the stage (x 11), Lunora in the middle of the LED screen (x 20),
    Quilla right of the stage (x 29). That is the layout the Stage 3 seed used for the clips (`VIEW` in `seed.py`:
    Zentrix on the left, Lunora in the middle and on the LED wall, Quilla on the right).
  - No mounts at the ends of the screen: it is 6 m wide, and a 3 m banner there would overlap Lunora's.
- `db.py` schema v8: the seven venue tables. Existing databases are migrated at the next start, and every existing
  clip is placed on the plan then (under a second for 226 clips).
- `backend/app/venue_plan.py`: viewpoints, 9 rays per clip, wall hits, the aggregate, the banner model, suggestions,
  the API. Runs in the seed, at server start, after every Moment Scan and after every live-demo clip.
- Organizer tab, "Venue plan" (`js/venue-plan.js`): the SVG plan, three layers, drag and keyboard, suggestions with
  "Apply", the wall table, the clip panel. Brand View's placement suggestions link to it.
- `scripts/smoke_flow.py` has a `venue` step: the uploaded clip must appear on the plan and add hits.

### Where this differs from the brief, and why
- **There is no organizer role check.** The brief refers to an existing one; the app has no role login at all
  (known since Stage 3). The venue endpoints are as open as the other organizer endpoints. They share one router,
  so one dependency will protect them all when a login exists.
- **There is no `/api/demo` reset.** The reset is `scripts/reset_demo.sh`; it goes through the seed, which loads the
  plan. No endpoint that wipes data was added.
- **"Calibrated on N real clips" says "N clips (M simulated)"**, because almost all of them are simulated.
- **`error_deg` includes the reading error.** Moment Scan stores a 3x3 grid cell, so a banner's place in the frame is
  known to a third of its width. The fit's own error is often 0.1 degrees, which would look far too exact.
- **Two banners do not always give the heading within 3 degrees.** Two bearings cannot fix x, y and heading. With
  exact positions in the frame, about 3 in 4 such clips are within 3 degrees (3 banners: about 95%). With the grid
  cell the typical error is about 9 degrees and 4 m. The test checks the share, not one chosen clip.
- **A new clip also lowers `adjusted_hits` of segments it does not hit**, when it shares a zone and moment with other
  clips: their divisor grew. The raw columns change only where it points. The result always equals a full recompute.
- **Private clips are not drawn one by one.** The Clip Passport promises they count only in show totals, so they are
  in the wall exposure and in the one "hidden for privacy" number, next to clips from zones under 5 fans.
- **The partner of a zone under 5 fans shows the shared count** ("83 clips with Back-Right"), as in Show Pulse;
  its own count would give the small zone away by subtraction.
- When two sponsors want the same mount, the combination with the most points in total wins.

### Verified
- `pytest -q`: 253 passed (35 in `test_venue_plan.py`). `design_lint.py`: 0 problems in 20 files.
- `scripts/smoke_flow.py`: 14 OK, 0 FAIL, 0 SKIP. With the plan open in a browser, a clip uploaded through the fan
  flow changed the plan 2 s after the server had it, with no click.
- Headless Edge, 35 interaction checks: layers make no request and change no number; arrows, Enter, Escape; mouse and
  one-finger drag, snapping, throttled estimates; an occupied spot is refused; Apply and reset; dots by keyboard and
  by tap; wedges per zone above 300 clips; the link from Brand View; no console errors, no outside requests.
- An estimate answers in about 4 ms. `reset_demo.sh` on an empty folder builds the whole plan.
- Design check at 390x844 and 1440x900 with all six layer combinations: pass. One coral (the walls and the delta),
  one primary button on the tab, label contrast 5.4:1. Fixed on the way: a one-finger drag scrolled the page instead;
  the link from Brand View arrived before the tab was visible; a five-line headline; three rows of checkboxes on a
  phone; suggestions that made Quilla and Zentrix swap sides for fewer points in total.

### Real vs estimated
- **Real:** clip counts per zone, Moment Scan's banner sightings and their place in the frame (a 3x3 cell), Brand
  View's exposure.
- **Estimated or simulated (labeled):** the 2D geometry, every clip's position and heading, modelled hits, and every
  number for a banner that was moved. Most clips are simulated themselves.

### Known issues
- **The model sees banners more often than Moment Scan does**: Lunora 92% vs 45% of clips, Quilla 62% vs 33%,
  Zentrix 62% vs 42%. The page shows this. One scale per sponsor corrects the points, not the shape, so treat a
  gain as a direction. The fit is measured on the clips it was calibrated on, not on new ones.
- 66 degrees is a phone held sideways. The clips are vertical, where the real field of view is about 40 degrees; that
  probably explains part of the gap above.
- Lunora also appears on the LED screen during big moments. Moment Scan cannot tell that from its banner, so moving
  the banner "moves" the LED exposure too in the estimate.
- In mock mode the AI-generated videos get no sighting, even where a banner is readable, so they are placed by zone.
- Storing the exact x of a logo in the Moment Scan record would cut the typical heading error from about 9 to 2
  degrees. It changes the record and the Claude prompt, so it was left out.

## Stage 7: Privacy Guard: face blur, AI label, provenance, subtitles (2026-12-12)

### Done
- **Face blur** (`backend/app/privacy_guard.py`): OpenCV 5 installed without trouble, but it no longer ships Haar cascades,
  so the detector is YuNet, OpenCV's own small neural network, bundled in `backend/app/models/`. Detection only.
  - Detections are joined into tracks, so a decision holds for a whole face and does not flicker. Crowd or stage is
    decided by height in the frame and size, per zone (limits at the top of the file).
  - The crowd's faces are pixelated and blurred in a copy of the clip (`data/blurred/`), and edits are cut from the copy.
    Stored: the copy and a count. No boxes, no face images, no face data.
  - It runs after Moment Scan for every clip the artist may use, at server start for older clips, and again before a
    render if a result is missing.
- **One safe step for every edit** (`studio.produce()`), for the simple edit and the Style DNA variants: Clip Passport
  again, blur, label, subtitles, provenance, then the finished file is read back. If a step fails there is no edit.
- **AI label**: exactly "AI-generated - Afterglow" on screen and in the metadata (before: "AI-generated edit - Afterglow").
  Demo clips carry the same label at the top, which zooming cut in half; edits now leave that strip of the source out.
- **Provenance** (`backend/app/provenance.py`): real C2PA, signed with a test certificate the server makes for itself. The
  sidecar JSON, with the same structure, is used only where signing fails. The manifest names the AI tools and counts the
  sources by kind. It has no clip ids, zones or hashes, because the file is public and they could lead back to a fan.
- **Subtitles** (`backend/app/subtitles.py`, `assets/subtitles/*.srt`): invented lyrics for the five songs, 22 lines each,
  in step with the song sections. White Schibsted Grotesk with a thin dark outline, no box.
- **Artist Studio**: "Blur crowd" (on every time the page opens) and "Subtitles" (off); the two-column list on both edits of
  a pair and on the player; "Read the provenance manifest". "30 clips left out: no consent." there and in Clip Review.
- **Licensing**: an edit with a clip that may not be licensed (for example from a fan under 18) says "Not for licensing".
- `db.py` schema v9: table `face_checks`, column `edits.safety_json`. `STYLE_VERSION` is `style-2`.

### Where this differs from the brief, and why
- **Clips from fans under 18 are still used in edits** when the fan (and under 16 a parent) allowed it. The Clip Passport
  promises exactly that, and it is a fixed decision. "Under 18" keeps them out of licensing only.
- **Edits from before this stage are not offered in pairs any more**: they were made without the blur. They stay in the list
  and say "Faces blurred - No, Provenance - None". Press "Prepare for demo" once to make new ones.
- **Moment Scan's question about faces changed** to "somebody in the audience, not a performer" (`PROMPT_VERSION` ms-2).
  Otherwise Claude would flag every close-up of the artist.

### Verified
- `pytest -q`: 274 passed (21 new). Drawn faces come out of a crowd blurred (no longer detected, under 10% of the detail
  left) while the performer stays sharp; a private clip reaches neither the review queue nor an edit, not even when it is
  put into the plan by force; a changed video makes the manifest invalid.
- The 12 AI-generated clips, by eye: real audience faces are blurred, the artist never is, sponsor banners stay sharp.
  Outside the blurred spots the copy matches the original (46 dB PSNR). About 2 s per 5 s clip.
- `scripts/smoke_flow.py` on a copy of the demo data: 14 OK, 0 FAIL, 0 SKIP, now with the manifest check.
  `reset_demo.sh` in an empty folder: 22 clips checked, 0 problems.
- `design_lint.py`: 0 problems in 20 files. Design check, Artist tab and Clip Review at 390x844 and 1440x900: pass (one
  primary button, no sideways scroll, visible focus on both toggles, no console errors, no outside requests). Fixed on the
  way: "C2PA, test certificate" broke over two lines; the new sentence pushed the hint off the phone screen.

### Real vs simulated
- **Real:** the detection and the blur, the C2PA signature and its check, the consent rules.
- **Test or invented (labeled):** the signing certificate ("test certificate"), the lyrics ("Invented lyrics"). All 30
  clips left out for consent are simulated ones ("Simulated").

### Known issues
- **No detector finds every face.** Very dark, tiny or turned-away faces can be missed, and now and then a hand or a drum is
  blurred and counted. The number is for all clips used, not only for the seconds shown.
- **A fan filmed from a front zone at the artist's size and height, while the artist is out of the picture, is taken for the
  artist.** Moment Scan's flag covers this in `claude` mode; `mock` never sets it.
- **Frames in Brand View's report and the Venue Plan are not blurred.** Clips with a flagged face stay out of them, but
  `mock` never flags one.
- C2PA readers show the signer as not trusted. A launch needs a certificate from a C2PA authority.
- The names of the video and music tools in the manifest are placeholders until `CONTENT_AI_TOOLS` (`config.py`) and
  `assets/AI_TOOLS.md` are filled in.
- If an AI-generated track has vocals, they do not sing the subtitles' words.

## Stage 8: The fan page: onboarding, points with reasons, leaderboard, recap, rewards (2026-12-12)

### Done
- **Onboarding in three screens** (ticket, Clip Passport, first challenge) with a View Transition between them, one title
  and one primary button each. The Passport is two sentences and large radio rows, with the leaderboard choice below; the
  full rules are one tap away.
- **Film tab**: a 152 px round "Film" button ("Upload" on a laptop), challenges as rows, points as a sentence, clips with a
  status word, the recap. The other tabs are Leaderboard, Rewards and You.
- **Points with a reason** (`rewards.py`): up to 15 for a steady camera, 15 for a sharp image, 20 for an intense moment,
  times the length factor. One line per clip, with the challenge it completed: "+71: sharp but shaky shot during the Low
  Orbit Love chorus, challenge completed".
- **Leaderboard** (`backend/app/leaderboard.py`): public, anonymous (default) or hidden.
  - A handle like "Fan 4821" is an HMAC of the account's internal number with a key that stays on the server. It never
    changes, no two fans share one, and the ticket is not in it.
  - Ranks count listed fans only, so a hidden fan leaves no gap. The hidden fan sees their own rank, marked "Only you see this".
  - Under 16 is refused when choosing Public, and checked again when the list is made.
  - A display name is deleted when the fan stops being public. Emails, ticket codes, phone numbers and other fans'
    handles are refused as names.
  - The 30 simulated fans: 15 anonymous, 10 public, 5 hidden. Each row says "Simulated".
- **Fan Highlight** (`backend/app/highlight.py`): 15 to 20 s from the fan's own clips, best moments first, through the same safe
  step as every edit (crowd blurred, AI label, C2PA). Recaps are in their own table, so the Artist Studio never lists one.
  The video address is signed and works for an hour.
- **Rewards store**: four invented rewards as rows. "Get it" asks once more, then spends the points that expire first.
- **Upload**: "62% - 4.1 of 6.6 MB", and "Connection back, resuming at 4.1 MB".
- **Faster first load**: the page's files are compressed, 859 KB became 345 KB.
- `db.py` schema v10: `fans.leaderboard_visibility`, `fans.display_name`, tables `fan_highlights` and `reward_claims`.
  `scripts/smoke_flow.py` has two new steps, `board` and `recap`.

### Where this differs from the brief, and why
- **The main screen is split into tabs.** The brief's order (film, challenges, points, history) is the first tab. Everything
  on one page would have been about seven phone screens long.
- **A recap can be shorter than 15 s** when the fan has less video than that. The page says so. Nothing is repeated to fill.
- **Moved, not removed:** the program and the system status are now under You; a clip's analysis and permissions are behind
  one line; "Simulate a signal drop" appears on a running upload.
- **Removed:** the two buttons that filled in AG-DEMO-0001 and AG-DEMO-0002. They work once each, so "Use a demo ticket" gives
  every judge a fresh one. The two codes can still be typed.

### Fixed on the way
- When the analysis finished very quickly, the page still said "No points yet" although the points were there.
- Buttons on a running upload were rebuilt many times a second, so a tap on "Cancel" could be lost.
- A signal drop inside the first 2 MB resumed without saying so.

### Verified
- `pytest -q`: 327 passed (53 new). `scripts/smoke_flow.py`: 16 OK, 0 FAIL, 0 SKIP.
- Headless Edge at 390x844 with touch, on a copy of the demo data: sign-up, refused names, first challenge, an 11 MB upload
  with a drop and a resume, points, recap playing, leaderboard, buying a reward, hidden, reload, offline, log out. No script
  errors, no request outside the server.
- Design check: pass. `design_lint.py`: 0 problems in 21 files. Every screen at 390x844 and 1440x900, and the tabs also at
  360 and 320 px: no sideways scroll, controls at least 44 px, one title, at most one primary button, visible focus, text
  contrast at least 4.5:1, instant changes with reduced motion.
  Fixed: two tabs were under 44 px wide; digits with gaps before periods; a cut-off moment picker; double lines.
- A copy of the demo database from stage 5c (schema v7) was updated to v10 with all 231 point entries kept.

### Real vs simulated
- **Real:** the points, ranks, handles, visibility rules, the recap and its privacy steps, spending points.
- **Simulated (labeled):** the 30 other fans and their names, the rewards (nothing is handed out), the demo tickets, the
  filming time of a clip made for a challenge.

### Known issues
- **Not tested on a real iPhone or Android phone.** Everything was checked in Edge with phone emulation. Safari below 18 has no View
  Transitions, so screens change instantly there. Try it once on the judges' kind of phones.
- **A repeated video earns no clip points but still completes a challenge** and gets its reward. This is from stage 4 and
  matters more now that there is a ranking. It was left as it is, because rehearsing with the same file relies on it.
- Display names are checked for format and personal data, not for bad words.
- Clips from before this stage keep their points, and their line says "clip quality 0.62" instead of a reason.
- Making a new recap deletes the old one before the new one is ready.

## Stage 9: Four role dashboards that read as one product (2026-12-12)

### Done
- **Four tabs: Fan, Artist, Sponsor, Organizer.** Each opens with one display sentence holding the number that matters
  (the one coral number on the tab), then its main chart, then the details as tables. No hero-metric row anywhere.
  - Fan: "35 fans joined with their tickets and filmed 227 clips, earning 7,546 points."
  - Artist: "15 edits are ready to post, cut from 26 fan clips." Before any is ready: "26 fan clips can go into
    your edits; no edit is ready to post yet."
  - Sponsor: "Zentrix was on screen for 13 min 3 s, worth 588 adjusted points, mostly during Low Orbit Love."
  - Organizer: "225 clips cover 82% of the show; 9 gaps left, 3 of them in Back-Left."
- **Fan tab**, open by default:
  - a 320 px QR code made on this computer (qrcode-generator) of `http://<LAN IP>:<port>/app/` from `/api/connect`,
    with the address written under it;
  - "Open the fan page" as the one primary button;
  - the challenges fans can take now, the most important first;
  - the leaderboard as fans see it, simulated rows labeled.
  - If the server listens only on this computer, the sentence under the code says so and what to do.
- **Artist tab**:
  - Clip Review with its preference sentence, plus "Swipe on a phone": a small QR code of `/app/review.html`.
  - Studio and Style DNA, unchanged.
  - **Ready to post**, which replaces "Edits":
    - the edits with every Privacy Guard step on the file (crowd blur, AI label, provenance), closest to the
      Style DNA first once 3 choices exist (Bradley-Terry: chance the edit beats a neutral one), otherwise newest;
    - the player shows the edit's Privacy Guard list;
    - views and likes are labeled "Simulated, not posted": invented per edit, the same every time, nothing posted;
    - older edits sit behind "19 older edits not ready to post", each with what it lacks.
- **Organizer tab**, reordered so the story reads top-down:
  - Show Pulse chart, then the gaps, then the live demo that closes them, then coverage;
  - **From ticket to challenge** (new): tickets, accounts, fans who filmed, fans who took a challenge. Each step has
    the share of the step before and how many are simulated; one sentence names the biggest drop;
  - Venue Plan (Stage 6b), Challenge Matcher, matcher vs random;
  - **Moment Scan** (new):
    - real AI or simulated, and clips per kind (Claude, simulated after Claude failed, simulated, seeded with no
      video), each with its average time and cost;
    - in mock mode: "about $0.043 per clip, about $1.12 for the 26 clips with video", with the tokens and the price;
    - once Claude has answered: measured from Claude's own token counts.
- **Sponsor tab**: Brand View and "Open the report" unchanged; the sponsor picker now sits under the lead sentence.
- **Backend** (`backend/app/dashboards.py`, new, one file for the role dashboards):
  - `GET /api/dashboard/funnel`, `GET /api/dashboard/scan`, `GET /api/dashboard/posts`;
  - Moment Scan now keeps the tokens Claude billed (`_meta.input_tokens`, `_meta.output_tokens`), over every attempt
    that got an answer, failed ones included;
  - a small price table in `moment_scan.py` (USD per million tokens, list price November 2026; a model not in it
    gets no cost, never a guess);
  - the estimate is images `ceil(w/28) x ceil(h/28)` per frame at the 768 px sent, plus text at 3.5 characters per
    token, plus 1,000 output tokens.
- **Errors**, one helper for every page (`UI.request`, `UI.problem` in `ui.js`):
  - a failed request becomes one sentence, what happened and what to do ("Could not load the funnel: the server
    did not answer, so check that it is still running and try again.");
  - the API's own sentences are shown as they are; FastAPI's validation lists become "Reward points: input should
    be less than or equal to 100.";
  - nothing shows a status code, an address or an exception's text any more. Before, it was "/api/pulse returned
    500", "The server answered 500.", "Something went wrong (500)", ffprobe's stderr on a bad upload, ffmpeg's
    stderr after a failed render, and Python exception text in the Style DNA progress line. Those details now go
    to the server log.
- **Moved, not removed:**
  - The "Open on a phone" button and panel in the top bar: its fan-page code is now the Fan tab, its Clip Review
    code is on the Artist tab.
  - The long data note above the tabs is now "What is real here" at the end of the page, so every tab starts with
    its sentence. Refresh moved next to the show line.
- `test_dashboards.py` (6 tests), a token test in `test_moment_scan.py`, two tests in `test_design.py` (the four tabs,
  no raw error text in any page script). The upload test now checks the exact sentence.
- Service worker cache `afterglow-shell-v12`.

### Where this differs from the brief, and why
- **Item 1 needed no color change.** No second accent was left (no cyan, yellow or purple in CSS, JS, SVG or the backend's
  drawings). The sponsor colors appear only on their own series, swatches and banners.
- **The API's own error sentences are not rewritten into one.** Many are two short sentences ("Someone already filmed this.
  Pick another challenge."), which already say what happened and what to do. Turning about 60 of them into one sentence each
  would change messages the tests and the fan page rely on.
- **The funnel counts fans, not clips**, so the step-to-step shares mean something (a fan who filmed 10 clips is one step).
  The clip and challenge counts are in a second line under the step.
- **The Fan tab is the first tab and opens by default**, in the order of CLAUDE.md (fan, artist, sponsor, organizer), so the
  judges see the code first. `#artist`, `#sponsor` and `#organizer` links still open their tab.

### Fixed on the way
- `test_leaderboard` failed now and then: it checked that the hidden fan's points ("70") were nowhere in the rows' text, and a
  random handle like "Fan 8708" contains "70". It now compares the points values.
- Decimals and thousands in number columns looked like monospace ("0 . 69", "7 ,546"): Schibsted Grotesk's tabular figures make
  the period, comma and colon as wide as a digit. A number cell with one of them is now right-aligned with proportional figures,
  in the dashboard tables and in Brand View's tables (also the printed report). Plain digits keep tabular figures.
- Plain text links (the QR address, "See it on the venue plan", "Read the provenance manifest") had no focus outline of their own,
  and tables that scroll in their own box took keyboard focus without one. Both have the 2 px outline now.
- On a phone the four tabs did not fit ("Organizer" was cut off); below 480 px they are 17 px and at least 44 px wide.
- Five-column tables squeezed on a phone ("Back-" / "Right"); they keep a minimum width and scroll in their box, like wider ones.
- The Fan tab's challenge table repeated the zone that every gap challenge already has in its title; the zone is now a second
  line only when the title does not name it (sponsored challenges).
- Show Pulse failing showed the same sentence in five blocks; it is said once, and the blocks that depend on it point to it.
- Two blocks said "Could not load the edits"; the Style DNA one says "the edits to compare".

### Verified
- `pytest -q`: **336 passed** (the final full run, after every change; 327 before this stage, 9 new).
- `scripts/smoke_flow.py` against a server on a copy of the demo data: **16 OK, 0 FAIL, 0 SKIP**.
- `python scripts/design_lint.py`: **0 problems in 21 files**.
- On the copy (the real `data/` was never touched): "Prepare for demo" made 15 edits, all ready to post; 4 Style DNA choices
  switched the list to "closest to your Style DNA first" (86%, 79%, 72% ... 16%).
- Errors, in the browser: with every request failing (the server gone mid-session) and Refresh pressed, every block on the Fan,
  Artist and Organizer tabs said what happened in one sentence, with "Try again"; no blank block, no raw text, no script error.
  Real refusals from the API (a 422 list, a 404, a venue rule) showed their own words.
- Moment Scan in `claude` mode with the fake API: a bad answer and a cut-off answer are billed and counted (2,400 / 600 tokens
  for one bad answer plus one good one).

### Design check (headless Edge over the DevTools protocol; `docs/DESIGN-CHECK.md` item by item)
Pages: the dashboard's four tabs, the fan page signed out and signed in, Clip Review, the report (also with print media at
A4 width). Sizes: 1440x900 and 390x844 for all of them; the fan page and the Fan tab also at 360 and 320 px wide.
- **Pass.** On every page and size:
  - one display title, one coral number and at most one primary button (Open the fan page, Review clips, Launch challenge,
    Simulate one step, Create account / Film, Like, Print);
  - no sideways scroll (wide tables scroll in their own box);
  - Tab reaches every control with a visible 2 px outline;
  - no console error, and no request left the machine;
  - both fonts loaded; with "reduce motion" on, nothing animates.
- On the fan page every control is at least 44x44 px at 390, 360 and 320 px.
- Labels present: "Simulated show", "Mostly simulated fans", "Simulated" per leaderboard row, "Views and likes simulated",
  "Simulated, not posted", "AI-generated - Afterglow" on every edit, "Simulated analysis" on Moment Scan, "Simulated estimate"
  on the venue plan and the banner suggestions, "Simulation" on matcher vs random.
- Fixed during the check: everything under "Fixed on the way" above, plus:
  - the data note pushed every lead sentence down (moved to the end);
  - the QR address touched the next rule;
  - short tables spread over 1,100 px (now at most 760 px);
  - a not-ready edit showed simulated views;
  - "Fan credits: ... posts.." and "$0.000";
  - "225 of the clips are useful" when all are;
  - the sponsor picker came before the sponsor's sentence.

### Real vs simulated
- **Real:**
  - the funnel's counts (they include the simulated fans, and say how many);
  - Moment Scan's kinds, times and token counts;
  - the Privacy Guard steps behind "ready to post", and the Style DNA match;
  - the QR address.
- **Simulated (labeled):** the views and likes; 30 of the fans in the funnel; the leaderboard's simulated rows.
- **Estimated (said so):** the Claude cost while no clip has gone through Claude: text tokens from the request's length,
  1,000 output tokens assumed, list prices typed in by hand.

### Known issues
- **Press "Prepare for demo" before the pitch.** The 19 edits in the current demo data were made before the crowd blur, so the
  Artist tab says "no edit is ready to post yet" until new ones are rendered (about 30 s for 15 edits).
- The cost estimate is rough until Claude has analyzed clips: the output-token guess (1,000) is the weakest part. The prices are
  a table in `moment_scan.py` and must be updated by hand.
- `claude` mode, and so the measured cost, is still tested only against a fake API, never with a real key.
- The Fan tab says fans "filmed 227 clips" (every clip) and the Organizer tab "225 clips cover" (the ones that count after the
  Clip Passport); "What is real here" explains the 2.
- If the laptop has several networks (a VPN, a phone hotspot), `/api/connect` may pick an address phones cannot reach. The
  address is written under the code, so it can be checked before the judges scan it.
- The printed report was checked with print media in the browser at A4 width; the PDF file itself was made (Edge,
  `--print-to-pdf`) but not rendered page by page here.
- Still not tried on a real iPhone or Android phone.

## UI fix round 1 (2026-12-12)

Layout, copy and visuals after hands-on testing. No endpoint was removed and no scoring changed; the one data change is the
test-clip mark below, which the brief asked for.

### Everywhere
- Every "What is real here" / real-vs-simulated block is gone (dashboard, fan page, report). Small labels stay next to the thing
  they describe: "Simulated", "AI-generated", "Simulated estimate", "Mostly simulated clips".
- Helper text under titles, charts and numbers is gone. Sentences are about 10 words at most, except on the Clip Passport.
- README rewritten where it described the old pages.

### Fan page
- Film opens on the coral "Upload a clip" button. It started as a full-width block; after feedback it is a 240x135 video-shaped
  rectangle, centered, with a play mark in the middle. The "or drop a video here" line is gone, dropping a video still works.
- Challenges are a list with 1 px lines: verb-first title, "20 s" and "+60 points" on one line, "Accept", the sponsor in muted
  text. 3 show, then "Show all". Accepted ones sit on top under "Your challenge" with "Upload for this".
- Rewards are their own section: the points as one 72 px number, then rows with name, cost and "Redeem". A reward the fan cannot
  afford is muted and its button is off.
- The leaderboard is unchanged.
- You: tonight's program, the ticket with the fan's choices (leaderboard visibility and Clip Passport) and log out.
- Bottom tab bar with 4 items: Film, Clips, Leaderboard, You. Clips holds "My clips" and the recap.

### Artist
- One headline, a large coral "Review N clips" button, then Studio and Preferences. The A/B choice is kept. Nothing renders by itself.

### Sponsor
- "Zentrix earned 588 adjusted points, mostly during Low Orbit Love.", two bar charts in the sponsor's color (by song, by zone),
  one placement sentence, and "Open the report" as the primary button.
- The sponsored challenges table stays, because budgets need exact numbers; the launch form is folded under it.

### Organizer
- Centered 1040 px column (all four tabs), one headline, sections with a short title and one visual.
- Energy: one line, top 3 moments numbered, gaps shaded. Coverage per zone, the funnel and wall exposure (beside the plan):
  horizontal bars with the value on each bar. Matcher vs random: two lines and one sentence.
- Tables show 5 rows, then "Show all". The plan keeps its layer toggles and its tips are one short line each.

### Synthetic test clips (schema v11)
- New source `synthetic_test` for the ffmpeg test clips. The migration runs once at the next server start: it marks the seeded
  clips, and the uploads whose video file carries the test-clip title (the smoke flow's). New ones are marked on upload.
- Counted on a copy of the current `data/`: **14 clips hidden** (10 seeded, 4 left by earlier smoke runs). With them, 15 of the 19
  existing edits are hidden, because they were cut from those clips, and 7 past decisions no longer show in the review history.
- Hidden from: the review queue, history and best clips; Studio songs, clips, A/B pairs and edits; Ready to post; the fan recap; the
  sponsor report's top clips and frames.
- **Still counted** in Show Pulse, Brand View totals, the venue plan, the funnel, the points and the leaderboard, so no number
  on those pages changed. The 7 decisions still count in the learned taste.
- The tests and `smoke_flow.py` ask for them with `include_test=true`. `AFTERGLOW_HIDE_TEST_CLIPS=0` shows them everywhere.

### Removed from the screen (the API still has the data)
- Fan: "Not for me" on a challenge; the separate record button (the phone's own picker offers the camera); singer, zones and
  sponsors under the program; the API status block and its links.
- Organizer: clips per second and the sound line; the song and moment tables; the zone x song heat table (now bars per zone); the
  matcher's offers and learned-families table; the simulation's bands and table; venue tips with nothing to apply; the wall table.
- Sponsor: the exposure timeline, top clips, sponsor comparison and frame grid. They are in the printable report.
- Report: the "What is simulated" section. The method section stays.

### Verified
- `pytest -q`: **339 passed**.
- `scripts/smoke_flow.py` against a server on a copy of the demo data: **16 OK, 0 FAIL, 0 SKIP**. Its test clip and edit did not appear
  in the artist's lists afterwards.
- `python scripts/design_lint.py`: **0 problems in 21 files**.
- Migration, on the copy: `synthetic` 10 + `upload` 4 became `synthetic_test` 14; `ai_generated` 12 and `simulated` 201 unchanged.
  The real `data/` was not touched.

### Design check (headless Edge, `docs/DESIGN-CHECK.md`)
- **Pass** for the fan page (4 tabs, also during an upload) at 390x844 and 320 px wide, and the four dashboard tabs at 1440x900 and
  390x844: one title, one primary button, labels present, no sideways scroll, no console error.
- Fixed during the check: double lines under the last row of a list; "Leaderboard" touching "You" at 320 px; a "Covered" column
  repeating its own heading; a sixth covered gap that could not be reached; three 40-word venue tips.

### Still rough
- **The A/B choice is empty until "Prepare for demo" is pressed.** The edits it used were cut from the test clips.
  The same press fills "Ready to post".
- Paper Comets and Low Orbit Love have no AI-generated clips, so the artist cannot make variants for them. Two or three clips per song
  in `assets/clips/` would fix it.
- The Studio section is the longest on the Artist tab: the A/B pair, eight Style DNA sliders, the song table and Ready to post.
- Some sentences written by the server are still longer than 10 words: Style DNA, the Clip Review page and the report.
- With 5 charts and 3 tables, the Organizer tab is still about 4.5 screens tall at 1440x900.
- Not tried on a real phone. What the upload button offers (camera or gallery) depends on the phone's browser.

## Live crowd on the Organizer tab (2026-12-12)

### Done
- **Live crowd**, the first section of the Organizer tab: the venue from above with one dot per person, moving in real time.
  - Every zone shows how many people are in it now. The bars beside the plan add the walkways.
  - Pick a place on the plan, on the bars or with the keyboard: its dots turn coral and one sentence says "Front-Left: 120 people now,
    10 more than a minute ago."
  - "Pause" freezes the dots and the numbers.
- `backend/app/live_crowd.py`, `GET /api/crowd/plan` and `GET /api/crowd/live`. The page asks once a second and the dots glide in between.
  Every open screen shows the same crowd. Nothing is asked while the tab is hidden, scrolled away or paused.
- How people move: the louder songs draw them to the front (most in the encore), the calm one to the stands. They keep walking speed
  and go around the stands, not through the wall.
- Upload button on the fan page: smaller, centered, with a play mark (see UI fix round 1).

### Real vs simulated
- **All of it is simulated** and labeled "Simulated people": 600 invented people. The module never opens the database, so no ticket, fan
  or phone can be a dot. The show clock starts with the server and replays the 19 minutes over and over.
- Real in the sense of exact: each count is the number of dots inside that zone.

### Decisions to know about
- CLAUDE.md keeps "crowd density (safety alert)" as future work. This view counts people per location; it has no density level, no
  threshold and no alert.
- CLAUDE.md says nothing moves on its own. The dots do, because that is what was asked for. They can be paused, and with "reduce
  motion" on they are redrawn every 5 s without gliding. `docs/DESIGN-CHECK.md` names the exception.
- With a real crowd the source should be counts per zone (gates, Wi-Fi), never one person's position; the dots would be drawn from them.

### Verified
- `pytest -q`: **345 passed** (6 new in `test_live_crowd.py`). Smoke flow: **16 OK, 0 FAIL, 0 SKIP**. Design lint: **0 problems in 22 files**.
- In the browser at 1440x900 and 390x844, also with "reduce motion": the dots move, the counts change, picking works with mouse and keyboard,
  Pause stops both, no request while hidden, no sideways scroll, no script error. With the server gone it says so and recovers by itself.

### Still rough
- At 1440x900 the lowest row of the stands is just below the fold until you scroll a little.
- The 600 people are not the 40 demo tickets in the funnel further down.
- Not tried on a real phone.

## One bar for the four roles (2026-12-12)

### Done
- **The bar.** Fan, Artist, Brand, Organizer, at the very top of every page (also Clip Review). The open role is a filled block in its
  color with dark text. Fan opens the real fan page. It replaces the old top bar and the dashboard's Fan / Artist / Sponsor / Organizer tabs.
- **A color per role**, as tokens in `css/tokens.css`, picked by `<html data-role>`: fan coral #ff6b57, artist green #63cf83, brand white,
  organizer purple #c08cf7. Contrast on the background is 6.7:1 or more. Buttons, key numbers, chart highlights and focus follow the role.
- **Brand** is white; each brand keeps its own color on its name, its number and its charts (#ff5a1f, #6c5cff, #00b3a4).
- **Tabs inside each role**, grouped by what they are:
  - Fan: Film, Clips, Leaderboard, You. On a laptop they sit under the bar, the rewards are next to the challenges, and there is a fifth
    tab, Join by phone. On a phone they stay at the bottom.
  - Artist: Review, Style DNA, Make edits, Posts.
  - Brand: Exposure, In frame, Placement, Challenges.
  - Organizer: Live, Show, Gaps, Fans, Venue, Scan.
- Every tab has its own address (`#organizer/gaps`), so Back, reload and links work. The old `#sponsor` and `#fan` links still work.

### Moved
- The QR code for phones: from the dashboard's Fan tab to the fan page, beside the sign-up and under Join by phone (laptops only).
- The fans' numbers, open challenges and leaderboard: to Organizer, Fans.
- Show line, last update and Refresh: to the foot of the page. "Install app": to the fan's You tab.

### Back on the page (they were only in the report since UI fix round 1)
- Brand: exposure over the show, next to the other brands, and the top clips (hidden while no clip may be shown).
- New for Brand, from data the API already had: seconds by position in the frame and by logo size.

### Changed
- Brand, Challenges lists the chosen brand's challenges only, and the form launches for that brand. Before, one table had all three.
- The report's accent is ink instead of coral, to match the Brand role.

### Where this differs from CLAUDE.md
- "One accent color: coral" is now one accent per role. `docs/DESIGN-CHECK.md` has the new rule; CLAUDE.md was not edited.

### Verified
- `pytest -q`: **346 passed**. Smoke flow: **16 OK, 0 FAIL, 0 SKIP**. Design lint: **0 problems in 22 files**.
- In the browser (headless Edge): 39 checks of the navigation and of the tools in every role (launching a challenge for the chosen brand,
  making variants and choosing one, simulating a step, the links between roles, Back, reload, arrow keys).
- Every tab at 1440x900 and 390x844, the bar also at 360 and 320 px: no sideways scroll, no script error, at most one primary button.
- Found and fixed on the way: Back did nothing after changing tabs; the matcher simulation said "could not load" while it was running.

### Still rough
- On a phone, Artist, Style DNA is long (two videos and eight sliders).
- Opened directly, the Live tab needs 2 to 3 s the first time, while the server computes the other numbers.
- There is no login per role: anyone with the address can open every role, fans included.
- Not tried on a real phone.

## Product document for the judges (2026-12-12)

### Done
- `docs/presentation/Afterglow-presentation.pdf`: 16 pages A4, 6.0 MB, text can be selected. Cover, the loop, Fan (3 pages), Artist (2), Brand (2),
  Organizer (3), what is new, privacy, real vs simulated, how it is built and what comes next.
- HTML and CSS (`docs/presentation/index.html`, `print.css`, `fill.js`) printed by Playwright's Chromium, with the app's own fonts and the paper tokens.
  Coral marks one arrow in the loop diagram and nothing else.
- `scripts/build_presentation.py` makes everything again from a clean state in about 4 minutes:
  - `presentation_state.py`: `reset_demo.sh --mock`, then variants, 10 simulated review decisions, 5 scripted Style DNA choices, 4 live demo steps;
  - `capture_screens.py`: 47 screens in `docs/presentation/shots/`, twice the pixels. It stops on an error text, "Loading", "null", an empty block, a
    blank chart or a video without a frame;
  - `presentation_data.py`: every number, in `docs/presentation/data.json`;
  - the build stops when a number is typed into the text, something does not fit its page, the page count is not 12 to 16, or the file is over 15 MB.
- The demo state lives in its own folder (system temp, port 8020). **`data/` and a running server are never touched.**
- `scripts/design_lint.py` also reads `docs/presentation/`. `test_presentation.py` (3 tests). Playwright, pypdfium2 and Pillow are in `LIBRARIES.md` as
  development only.

### Differs from the brief
- "Sponsor tab" is the Brand role now, and the coverage heatmap is a bar chart since UI fix round 1, so the document shows what the app has.
- The venue plan close-ups were taken in a 560 px wide window, because at 1440 px their labels were too small on paper.
- The Placement tab is not in the document (see the first known issue).

### Known issues
- **Found in the app, not changed** (the brief said not to touch it):
  - Brand, Placement: the column "Clips there without the logo" says "null" for a zone hidden by k-anonymity. It should say "hidden".
  - Clip Review, "Why not?": a picked reason is unreadable while the mouse is over it (dark text on dark). Phones are not affected.
- **To fill in before handing it out:** the names of the video and music generators (`assets/AI_TOOLS.md`; page 16 says they are not recorded yet) and the
  team's name (`--team "..."` adds it to the cover).
- With 5 choices Style DNA says "No clear style after 5 choices yet." A sixth consistent choice makes it "Mira prefers fast cuts in the loud parts."
  (`CHOICES` in `presentation_state.py`; the captions on pages 7 and 13 would need a new sentence).
- The QR code in the document points at the computer that made it.

### Verified
- Every page looked at as a picture: no cut text or image, no page with a hole, numbers the same in the text and on the screens.
- `pytest -q`: **349 passed**. Design lint: **0 problems in 25 files**.

## First visit and closed uploads (2026-12-13)

- **The opening** (`frontend/js/welcome.js`), 5 seconds, on the first visit: two spotlights come on over the stage, then phones light up one by one in the four role colors, fly together and become
  the word Afterglow. Any tap or key skips it. With "reduce motion" on it is left out. `/app/#welcome` plays it again.
- A version with one light and a singer in silhouette was tried and set aside; it is in the checkpoint `stage-welcome`.
- **Then "Who are you tonight?"**: Fan, Artist, Brand or Organizer. Remembered in the browser once a role is picked. A link to one tab
  (`dashboard.html#brand`) or to Clip Review is not interrupted.
- **Uploading is closed for now.** The button stays; a tap, a dropped video or "Upload for this" says "Uploads are closed for now." To open it again:
  `UPLOADS_OPEN` in `frontend/js/fan.js`. Only the page is closed; the upload API still works, because the tests, the demo reset and the product document use it.
- Known issue: the product document (PDF) shows the app before this change, with uploads open and without the opening.
- `pytest -q`: **351 passed**. Design lint: 0 problems in 26 files. 20 browser checks of the opening and the choice at 1440, 390 and 320 px.

## Future work
- Highlight Reel with AI transitions between clips (future improvement of the editing module)
- Venue Plan in 3D: import the venue's real model (glTF/OBJ, or its BIM/IFC file) with exact geometry, banner heights
  and ceiling screens; line of sight past the stage rig and the crowd; the camera pose of each clip estimated from
  the video itself.
