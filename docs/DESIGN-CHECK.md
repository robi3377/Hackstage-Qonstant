# Design check

Run this at the end of every stage that touches the UI. The rules are in "## Design" in `CLAUDE.md`.

## 1. Automated

- [ ] `python scripts/design_lint.py` prints `0 problems`.

## 2. By hand, on every page touched, at 390x844 (phone) and 1440x900 (laptop)

Pages: `/app/` (the three onboarding screens, then the tabs Film, Clips, Leaderboard and You, and Join by phone on a laptop), `/app/dashboard.html` (every tab of Artist, Brand and Organizer), `/app/review.html`,
`/app/report.html?sponsor=zentrix` (also printed to PDF).

- [ ] One accent per role, from `css/tokens.css`: fan coral, artist green, brand white, organizer purple. It marks only the main action
  or the one number that matters. The four colors are together only in the bar at the top.
- [ ] The same bar with the four roles at the top of every page (not the printable report), the open role filled with its color.
- [ ] One primary button (coral fill) per screen; the rest are outline (secondary) or text (ghost).
- [ ] One clear display title per screen, then plain text; left-aligned. On the dashboards it comes right after the
  tabs: one sentence with the number that matters, then the main chart, then tables.
- [ ] No pills, badges or status capsules: status is a word in muted or accent text.
- [ ] No progress bars except the 2px line during an actual upload, next to the numbers.
- [ ] No gradients, glass blur, glow, colored shadows or text shadows.
- [ ] No grids of identical cards, no cards inside cards, no hero-metric row.
- [ ] No emoji, bullet or dot separators, sparkle icons or marketing words.
- [ ] Icons only on actions (and the check or x in an edit's safety list), outline, 18-20px; never above a heading or
  in a colored circle.
- [ ] Sponsor colors appear only on that sponsor's own chart series, swatch or logo spot.
- [ ] Charts: no legend box when a direct label works, light horizontal grid only, neutral series plus the accent.
- [ ] Every block shows real data or one honest empty-state sentence with one action.
- [ ] Errors are one sentence: what happened and what to do. No status code, address or exception text (try it with
  the network off: every block says so, nothing is blank).
- [ ] Simulated content says "Simulated"; AI content says "AI-generated - Afterglow" (or "Analyzed by Claude", "Written by Claude").
- [ ] No horizontal scroll on the phone (wide tables scroll inside their own box).
- [ ] Fan page: every control is at least 44x44 px, also at 360 and 320 px wide.
- [ ] Keyboard: every control is reachable with Tab and shows a visible focus outline.
- [ ] Text contrast at least 4.5:1 (muted #a39a94 on #141112 is 6.8:1; coral text on #141112 is 6.7:1).
- [ ] Venue plan: every layer combination, one coral hue on the walls, estimate labels next to every predicted number.
- [ ] Motion: 150-250 ms, only after a user action, nothing loops; with "reduce motion" on, changes are instant.
  Two exceptions, asked for: the dots in Live crowd move by themselves, with a Pause button; the opening on the first visit plays for
  5 seconds, once, and any tap or key skips it (`/app/#welcome` plays it again).
  Its two spotlights fade with the distance: the only gradient in the app.
- [ ] Works with the network off: no request leaves the machine for fonts, icons or libraries.

## 3. Record

Write the result in `docs/PROGRESS.md` under the stage: pass, or what was fixed.
