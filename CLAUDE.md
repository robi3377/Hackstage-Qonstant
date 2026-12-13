# Afterglow: context for Claude Code

## What we are building
Afterglow is a platform for live concerts, built for an "AI/ML in entertainment" hackathon.
Fans film at concerts anyway. Afterglow takes their clips and turns them into:
- content for the artist (edits in the artist's preferred style),
- proof of visibility for sponsors (logo exposure by zone and song),
- show data for organizers (energy peaks, coverage gaps),
- challenges and points for fans, which send them exactly where clips are missing.
The loop: clips -> one AI analysis per clip (Moment Scan) -> content + data -> challenges -> more clips.

## Modules (all get built, equal emphasis)
- Fan Link: account tied to a ticket (one ticket = one account), password hashed with PBKDF2, permissions.
- Resumable upload: 2 MB chunks, resumes from the last received byte after the signal drops; queued while the phone is offline.
- Clip Passport: consent, age (<16 needs a parent, <18 never licensed), music rights (only songs from the label catalog are licensable).
- Moment Scan: one Claude analysis per clip (max 12 timestamped frames + per-second audio loudness and motion computed locally), validated JSON record. The song is inferred from filming time vs the setlist, not from audio recognition.
- Privacy Guard: face blur (detection, NOT recognition), "AI-generated" label + provenance manifest (C2PA if feasible), subtitles.
- Artist Studio + Style DNA: 3 edit variants, the artist picks between pairs, the model learns their taste (Bradley-Terry over an interpretable style vector + Thompson-sampling exploration).
- Show Pulse: per-second signals, peaks, coverage gaps, zones with k-anonymity (k=5).
- Challenge Matcher: turns Show Pulse gaps into fan challenges (TF-IDF + Thompson sampling + caps, sponsored challenges).
- Brand View: exposure = seconds x size x position x peak, ADJUSTED for coverage (how many clips existed at that moment/zone), placement suggestions, printable report.
- Fan Rewards: points by quality, cap of 500 points per ticket, expiry after 90 days. Fan Highlight: each fan gets a short personal recap made only from their own clips.
- Role dashboards: fan, artist, sponsor, organizer.

## Fictional show data (use exactly this; everything is invented)
- Show: "Mira Vale - Afterglow Night (demo)", artist "Mira Vale", start 2026-12-10T20:00:00+02:00.
- Zones: Front-Left, Front-Right, Back-Left, Back-Right, Stands.
- Setlist (seconds from show start): Neon Ferry 0-210, Glass Tide 210-430, Paper Comets 430-650, Low Orbit Love 650-900, Afterglow (encore) 900-1140. All are in the artist's label catalog.
- Sponsors: Zentrix Energy (#ff5a1f), Lunora Mobile (#6c5cff), Quilla Water (#00b3a4).
- Demo tickets: AG-DEMO-0001, AG-DEMO-0002 (for the judges), plus generated tickets for 30 simulated fans.

## Fixed decisions (don't change them without asking)
- NO credits or mentions of the fans who filmed on the clips the artist posts. Fans get points and a personal highlight, not their name on posts.
- All demo content is generated or invented. The music is AI-generated, the video clips are AI-generated (or synthetic via ffmpeg). No real music, brands, names or faces.
- All AI-generated content is labeled visibly ("AI-generated - Afterglow") and in metadata.
- No real personal data reaches Claude: only frames + numbers.
- No face recognition. Only face detection for blurring, and aggregates.
- Crowd density (safety alert) is "future work" in the pitch only; don't build it.
- Web app (installable PWA), not a native app. Native background upload is "future work".

## Stack (don't add heavy frameworks)
- Backend: Python 3.11+, FastAPI, Uvicorn, SQLite (stdlib sqlite3), Pydantic, NumPy, FFmpeg/ffprobe via subprocess. Code in `backend/app/`, one file per module.
- AI: Claude via the `anthropic` Python SDK, model from env `AFTERGLOW_MODEL` (default `claude-opus-5-5`), structured outputs validated with Pydantic.
- `AFTERGLOW_SCAN_MODE=mock|claude` (default mock): mock must always work offline, as the demo fallback.
- Frontend: plain HTML + JS + Chart.js and the other frontend libraries vendored in frontend/vendor/ (see ## Design), no build step. Code in `frontend/`, served by FastAPI under `/app/`. The fan page is a PWA and must work on phones.
- Data in `data/` (database, uploads, chunks, frames, renders). Config from env / `.env` (never hardcode keys).
- New dependencies only if small and pip-installable; add them to `backend/requirements.txt` AND to `LIBRARIES.md` with their license.

## Judging criteria (1-4 scale, prize needs >= 2.5)
Impact 30%, Functionality 25%, Originality 20%, Applicability 15%, Presentation 10%.
Our priority: Functionality (complete live flow, no empty screens or errors) and Originality (Style DNA, Show Pulse -> Challenge Matcher, the difference from competitors like swsh, which only collects and sells fan clips; we close the loop and learn each artist's taste).
Hackathon rules: no third-party music/brands/names without permission, no real personal data in AI tools, AI content labeled, list of AI tools published (`LIBRARIES.md`).

## How you work
- No git: don't run git commands, don't create a repository, don't push anywhere.
- Work in small steps. After each step: run the tests and start the server to check nothing else broke.
- Every module has at least one test in `backend/tests/`.
- Don't remove existing functionality without saying so. Don't rewrite whole files when an edit is enough.
- UI text is in English.
- Everything simulated is shown as simulated in the UI ("simulated" label). The judges must know what is real.
- At the end of each stage: update `docs/PROGRESS.md` (what was done, real vs simulated, known issues), then run `scripts/checkpoint.sh <stage-number>`.
- If a requirement is unclear or would change a fixed decision above, ask first.

## Design (read before any UI work)
Afterglow must look like an editorial product made by people (a concert program, a good music magazine), not like a generated template. Simple, human, confident. When unsure, remove something.

### Direction
- One accent color: coral `#ff6b57`. It marks the one main action or the one number that matters on a screen. Everything else is neutral.
- Warm near-black background, not navy and not pure black. Tokens (in `frontend/css/tokens.css`): `--bg #141112`, `--surface #1c1819`, `--line #2e2829`, `--text #f3eee9`, `--muted #a39a94`, `--accent #ff6b57`, `--accent-ink #1a0f0d` (text on accent). Printable reports use a light paper variant (`--bg #f6f2ec`, `--text #1d1a18`), same accent.
- Sponsor colors (#ff5a1f, #6c5cff, #00b3a4) are data: only on that sponsor's own chart series or logo spot, never as UI decoration.
- Strong typography and clear hierarchy: one large display title per screen, then plain text. Left-aligned. Sizes 13/15/17/22/32/48/72 px. Body 15-17 px, line-height 1.45.
- White space instead of boxes. Group with spacing, type weight and thin 1px lines; a container only when it is a real object (a video, a clip row, a form).
- Corners slightly rounded: 6 px for controls, 10 px for video/media. Never fully round (no 999px) except the record button and avatars.
- Real data instead of decoration: real counts, song names, zones, times. If there is nothing real to show, show a short empty-state sentence with one action.
- Copy is short and concrete, verb first: "Approve", "Reject", "Upload clip", "Film the chorus from Back-Left". Numbers beat adjectives ("38 clips from Back-Left", not "Great coverage!"). No bullet points in UI text: write one sentence, or use a table.
- AI is mentioned only as a factual label: "AI-generated - Afterglow", "Analyzed by Claude", "Simulated analysis". Labels are small muted text next to the thing they describe, not badges.
- Motion is quiet: 150-250 ms, ease-out `cubic-bezier(.2,.7,.2,1)`, only `transform` and `opacity`, respects `prefers-reduced-motion`. Things move because the user did something, never on their own in a loop.
- Buttons have a hierarchy: one primary (accent fill) per screen, secondary (1px outline), ghost (text only). Every control has hover, focus-visible, active and disabled states.

### Libraries (all vendored into `frontend/vendor/` and `frontend/fonts/`, no CDN at runtime because the demo must work offline, no build step)
- Fonts, self-hosted woff2 from Fontsource (OFL-1.1): **Bricolage Grotesque** (variable, display: titles and big numbers; its optical sizes give a concert-poster feel) and **Schibsted Grotesk** (variable, UI and body; designed for a news publisher, reads like editorial product). Numbers use `font-variant-numeric: tabular-nums`. Do not use Inter, Roboto, Arial, Open Sans, Space Grotesk, or monospace (except ticket codes).
- **Motion 15** (`motion`, MIT): UMD build `dist/motion.js`, global `Motion`. `animate()` with springs for the swipe card and small state changes. GSAP is not needed (only a fraction of it would be used, and its license is a custom "standard" one).
- **View Transitions API** (native, no library): same-document transitions are Baseline since Oct 2025 (Chrome, Edge, Safari, Firefox 144+). Use `document.startViewTransition()` for screen and tab changes, behind a feature check that falls back to an instant swap.
- **Lucide 1.x** (`lucide`, ISC): UMD `dist/umd/lucide.min.js`, `lucide.createIcons()`. One icon family only, outline, stroke 1.75, 18-20 px, only where an icon helps an action (upload, play, approve, reject, undo, back). Never an icon above a heading, never an icon in a colored circle.
- **Chart.js 4.6** (`chart.js`, MIT): `dist/chart.umd.min.js`, styled through one shared `frontend/js/chart-theme.js` (no default rainbow palette, no legend when a direct label works, light horizontal grid only, neutral gray series plus the accent for the series that matters, tabular-number ticks).
- **Swipe**: native Pointer Events (`pointerdown/move/up`, `setPointerCapture`, `touch-action: pan-y`) plus Motion for the fly-out and spring-back. No Hammer.js (unmaintained since 2016).
- **qrcode-generator 2** (MIT): QR code for the judges, generated locally.
- Own CSS with custom properties (`tokens.css`, `base.css`). No CSS framework, no Tailwind, no Open Props (we need about 20 tokens; a token library brings generic shadows and gradients we would then have to fight).
- Download each file once (e.g. `curl -L https://cdn.jsdelivr.net/npm/<pkg>@<version>/<path>`), pin the exact version, and record it with its license in `LIBRARIES.md`.

### Banned (AI-slop patterns)
- Pills and badges everywhere: no fully rounded tags, chips or status capsules. Status is a word in muted or accent text.
- Decorative horizontal progress bars (skill bars, "quality 80%" bars, points-to-cap bars). The only allowed progress line is a 2 px one during an actual upload, next to the numbers ("62% - 4.1 of 6.6 MB").
- Bullet points or dot separators used as decoration in UI text.
- Gradients of any kind in the UI, especially purple-blue, and gradient text on titles or numbers. Neon colors, cyan-on-dark.
- Glassmorphism (`backdrop-filter` blur panels), glow, colored shadows, `text-shadow`. At most one neutral shadow, on the swipe card while it is being dragged.
- Grids of identical cards, "3 equal cards with an icon in a circle", cards nested in cards, borders inside borders.
- The hero-metric row (three big numbers with tiny labels). Lead with one sentence that contains the number that matters.
- Emoji anywhere in the UI (including toasts, buttons, empty states).
- Marketing copy: "magic", "AI-powered", "seamless", "unlock", "elevate", "supercharge", "revolutionize", "effortless", "empower", sparkle icons, "Let's get started!".
- Generic illustrations, stock imagery, blobs, floating decorative shapes, animated rainbow borders.
- Title Case Everywhere, all-caps paragraphs, everything centered.
- Fade-up-on-scroll for every element, bounce/elastic easing, spinners where a skeleton or a status sentence works, generic toasts (show the result inline where it happened), modals where an inline panel or a bottom sheet works.
- Default Chart.js look (rainbow series, legends with colored boxes, heavy grids).

### End-of-stage design check (every stage that touches UI)
1. Run `python scripts/design_lint.py` (greps `frontend/` for gradients, `backdrop-filter`, `text-shadow`, colored `box-shadow`, `border-radius` of 999px/50% outside allowed classes, emoji, banned words, CDN URLs, fonts not in the allowed list). It must print 0 problems.
2. Open every page touched at 390x844 and 1440x900 and go through `docs/DESIGN-CHECK.md` item by item: one accent and one primary button per screen; one clear title; no banned pattern from the list above; real data or an honest empty state on every block; labels for simulated and AI content present; no horizontal scroll on the phone; keyboard focus visible; contrast at least 4.5:1 for text.
3. Write the result (pass, or what you fixed) in `docs/PROGRESS.md`.
