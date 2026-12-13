// Afterglow for the artist, the brands and the organizer: one role at a time, in the role's color, with its tools and
// data in tabs. The bar at the top of the page picks the role (its links are "#artist", "#brand", "#organizer"; Fan is the
// fan page), the tabs pick the view ("#organizer/gaps"). The address is the only state, so Back and reload work.
//   Artist: Review, Style DNA, Make edits, Posts.  Brand: Exposure, In frame, Placement, Challenges (one brand at a time).
//   Organizer: Live, Show, Gaps, Fans, Venue, Scan.
// Charts: Chart.js, vendored in vendor/chart.js and styled by js/chart-theme.js. Every chart has a table
// with the same numbers, so the page stays readable if the chart library fails to load.
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const { el, num, pct, plural, mmss, clock } = window.UI;
  const T = window.ChartTheme;
  let C = T.colors();                // the role's colors: read again when the role changes

  const POLL_MS = 4000;
  const TICK_MS = 5000;
  const ROWS_SHOWN = 5;              // a table shows at most 5 rows, then "Show all"
  const Y_AXIS_WIDTH = 42;          // both Show Pulse charts share the time axis: same left edge
  const END_LABEL_ROOM = 64;        // right padding for the direct labels at the end of the lines
  const FONT = T.FONT;

  const VIEWS = { artist: ["review", "style", "make", "posts"], brand: ["exposure", "frame", "placement", "challenges"],
    organizer: ["live", "show", "gaps", "fans", "venue", "scan"] };
  const state = { role: null, views: { artist: "review", brand: "exposure", organizer: "live" }, loaded: false, show: null, pulse: null, brand: null, challenges: null, songs: null, edits: [],
    prefs: null, review: null, funnel: null, scan: null, posts: null, board: null, connect: null,
    summary: null, sim: null, errors: {}, charts: {}, current: null,
    version: null, pollTimer: null, live: true, liveBusy: false, feed: [], flash: new Set(),
    autoTick: null, ticking: false };

  // ------------------------------------------------------------------ helpers
  const request = window.UI.request;
  const problem = window.UI.problem;

  function table(head, rows, opts) {
    const o = opts || {};
    return el("table", { class: "data" + (o.cls ? " " + o.cls : "") }, [
      o.caption ? el("caption", { class: "sr-only", text: o.caption }) : null,
      el("thead", {}, [el("tr", {}, head.map((h, i) => el("th", { scope: "col", class: align(o, i), text: h })))]),
      el("tbody", {}, rows.map((r, ri) => el("tr", o.rowAttrs ? o.rowAttrs(ri) : {}, r.map((cell, i) => {
        const tag = i === 0 && o.rowHeads ? "th" : "td";
        const attrs = { class: align(o, i, cell) };
        if (tag === "th") attrs.scope = "row";
        return el(tag, attrs, [cell instanceof Node ? cell : String(cell)]);
      })))),
    ]);
  }

  // opts.num: columns of single numbers (tabular figures); opts.right: right-aligned mixed cells.
  // A number cell with a period, comma or colon ("0.69", "7,546") is right-aligned with proportional figures.
  function align(o, i, cell) {
    if ((o.num || []).includes(i)) return window.UI.numClass(cell);
    return (o.right || []).includes(i) ? "r" : null;
  }

  function tableView(summary, tbl) {
    return el("details", { class: "disclosure table-view" }, [
      el("summary", {}, [summary, el("i", { "data-lucide": "chevron-down" })]),
      el("div", { class: "table-wrap" }, [tbl])]);
  }

  // A display sentence with the one number that matters in the role's color: lead("#x", "13 gaps", " left.").
  // The first part is the key number.
  function lead(target, key, rest) {
    $(target).replaceChildren(el("span", { class: "key tabular", text: key }), rest);
  }

  // The same with the key anywhere: sentence("#x", ["312 clips cover 81% of the show; ", { key: "6 gaps left" }, "."]).
  function sentence(target, parts) {
    $(target).replaceChildren(...parts.filter((x) => x != null && x !== "").map((x) =>
      (typeof x === "string" ? x : el("span", { class: "key tabular", text: x.key }))));
  }

  const usd = (x) => (x == null ? "–" : x === 0 ? "$0" : `$${x < 1 ? x.toFixed(3) : x.toFixed(2)}`);

  function swatch(color) {
    return el("span", { class: "swatch", style: `background:${color}`, "aria-hidden": "true" });
  }

  // An empty block that says why in one sentence and offers one action.
  function failed(target, what) {
    const box = typeof target === "string" ? $(target) : target;
    box.replaceChildren(el("p", { class: "empty" }, [problem(`Could not load ${what}`, state.errors[what]) + " ",
      el("button", { type: "button", class: "link", text: "Try again", onclick: load })]));
  }

  // "Show all 12" / "Show fewer" under a table cut to ROWS_SHOWN rows; flag is the state key that remembers it.
  function showAll(flag, total, rerender) {
    return el("button", { type: "button", class: "btn btn-ghost btn-sm more", "aria-expanded": String(!!state[flag]),
      text: state[flag] ? "Show fewer" : `Show all ${total}`, onclick: () => { state[flag] = !state[flag]; rerender(); } });
  }

  // ------------------------------------------------------------------- charts
  const hasChart = () => typeof window.Chart === "function";

  function chartIn(boxId, key, config) {
    const box = $("#" + boxId);
    const existing = state.charts[key];
    if (existing && hasChart() && box.contains(existing.canvas)) {   // live refresh: new data, same canvas, no flash
      existing.data = config.data;
      existing.options = config.options;
      existing.update("none");
      return existing;
    }
    if (existing) { existing.destroy(); delete state.charts[key]; }
    if (!hasChart()) {
      box.classList.add("no-chart");
      box.replaceChildren(el("p", { class: "empty", text: "The chart library did not load. The table below has the same numbers." }));
      return null;
    }
    box.classList.remove("no-chart");
    const canvas = el("canvas", { role: "img", "aria-label": config.label || "" });
    box.replaceChildren(canvas);
    state.charts[key] = new window.Chart(canvas, config);
    return state.charts[key];
  }

  const songBands = T.songBands;

  // A vertical hairline at the hovered second.
  const crosshair = {
    id: "crosshair",
    afterDatasetsDraw(chart) {
      const active = chart.tooltip && chart.tooltip.getActiveElements();
      if (!active || !active.length) return;
      const { ctx, chartArea: a } = chart;
      const x = Math.round(active[0].element.x) + 0.5;
      ctx.save(); ctx.strokeStyle = C.lineStrong; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, a.top); ctx.lineTo(x, a.bottom); ctx.stroke(); ctx.restore();
    },
  };

  // "1", "2", "3" above the three highest peaks (selective direct labels).
  const peakLabels = {
    id: "peakLabels",
    afterDatasetsDraw(chart, args, opts) {
      if (!opts || opts.dataset == null) return;
      const meta = chart.getDatasetMeta(opts.dataset);
      const data = chart.data.datasets[opts.dataset].data;
      const { ctx } = chart;
      ctx.save(); ctx.font = `600 13px ${FONT}`; ctx.fillStyle = C.text; ctx.textAlign = "center"; ctx.textBaseline = "bottom";
      meta.data.forEach((pt, i) => { if (data[i].rank <= 3) ctx.fillText(String(data[i].rank), pt.x, pt.y - 8); });
      ctx.restore();
    },
  };

  // Open gaps shaded behind the energy line: one light band per gap window (the gap table names each one).
  const gapShade = {
    id: "gapShade",
    beforeDatasetsDraw(chart, args, opts) {
      const gaps = (opts && opts.gaps) || [];
      if (!gaps.length) return;
      const { ctx, chartArea: a, scales: { x } } = chart;
      ctx.save();
      ctx.fillStyle = C.accentBand;
      const seen = new Set();
      gaps.forEach((g) => {
        const k = `${g.focus_start_s}-${g.focus_end_s}`;
        if (seen.has(k)) return;
        seen.add(k);
        const x0 = x.getPixelForValue(g.focus_start_s), x1 = x.getPixelForValue(g.focus_end_s);
        ctx.fillRect(x0, a.top, Math.max(3, x1 - x0), a.bottom - a.top);
      });
      ctx.restore();
    },
  };

  function timeAxis(duration) {
    return T.axisX({ type: "linear", min: 0, max: duration,
      ticks: { color: C.muted, stepSize: 120, maxRotation: 0, autoSkipPadding: 14, callback: (v) => mmss(v),
        font: { family: FONT, size: 13 } } });
  }

  // ---------------------------------------------------------------- data note
  function renderShowLine() {
    const s = state.show;
    if (!s) return;
    const title = (s.name.split(" - ")[1] || s.name).replace(/\s*\(demo\)\s*$/i, "");
    $("#show-line").textContent = `${title}, ${s.artist}, ${s.start.slice(0, 10)} at ${s.start.slice(11, 16)}, ` +
      `${Math.round(s.duration_s / 60)} minutes.`;
  }

  // ------------------------------------------------------------------- artist
  function renderArtist() {
    renderSongs();
    renderPosts();
    renderReview();
  }

  function renderSongs() {
    const box = $("#studio-songs");
    renderArtistLead();
    if (!state.songs) failed(box, "Artist Studio"); else {
      const rows = state.songs.map((s) => {
        const btn = el("button", { type: "button", class: "btn btn-secondary btn-sm", disabled: !s.usable_clips,
          text: "Make 3 variants", "aria-label": `Make 3 variants of ${s.song}`, onclick: () => makeVariants(s.song) });
        return [s.song, s.usable_clips, s.multi_angle_moments, s.edits, btn];
      });
      box.replaceChildren(table(["Song", "Clips", "Multi-angle", "Edits", ""], rows,
        { num: [1, 2, 3], rowHeads: true, caption: "Clips the artist may use, per song" }));
      if (!state.songs.some((s) => s.usable_clips)) {
        box.appendChild(el("p", { class: "empty", text: "No usable clips yet." }));
      }
    }
    window.Studio.setSongs(state.songs ? state.songs.filter((s) => s.usable_clips).map((s) => s.song) : []);
  }

  // The artist's titles, one per tab, each with its number.
  function renderArtistLead() {
    const p = state.posts, songs = state.songs, q = state.review;
    const word = $("#review-word"), go = $("#review-go");
    if (q) {
      word.textContent = q.remaining ? `Review ${plural(q.remaining, "clip")}` : q.total ? "Every clip reviewed" : "No clips to review";
      go.classList.toggle("done", !q.remaining);
    }
    $("#artist-lead").textContent = !q ? "Clip Review could not load." : q.total ? `${num(q.reviewed)} of ${plural(q.total, "clip")} reviewed.`
      : "No clips to review yet.";
    const clips = songs ? songs.reduce((a, s) => a + s.usable_clips, 0) : 0;
    $("#make-lead").textContent = !songs ? "Artist Studio could not load." : clips ? `${plural(clips, "fan clip")} can go into your edits.`
      : "No fan clip can go into an edit yet.";
    $("#posts-lead").textContent = !p ? "The edits could not load." : p.ready ? `${plural(p.ready, "edit")} ${p.ready === 1 ? "is" : "are"} ready to post.`
      : "No edit is ready to post yet.";
  }

  // ------------------------------------------------------------ clip review
  const DECISION_TEXT = { like: "Liked", nope: "Skipped" };

  function renderReview() {
    const p = state.prefs, q = state.review;
    renderArtistLead();
    if (!p || !q) { failed("#review-top", "Clip Review"); $("#review-taste").textContent = ""; return; }
    const taste = p.sentence.replace(/^Ranked by your [^:]*: /, "");      // the count is already in the label beside the title
    $("#review-taste").textContent = taste.charAt(0).toUpperCase() + taste.slice(1);
    $("#review-count").textContent = p.n_decisions
      ? `${plural(p.n_decisions, "decision")}${p.n_simulated ? `, ${p.n_simulated} simulated` : ""}` : "";
    if (!p.top_clips.length) {
      $("#review-top").replaceChildren(el("p", { class: "empty", text: "No clips to review yet." }));
    } else {
      $("#review-top").replaceChildren(table(["Song", "Zone", "Filmed", "Like chance", "Your call"],
        p.top_clips.map((c) => [c.song || "–", c.zone || "–", c.filmed_clock || "–", pct(c.score),
          c.decision ? DECISION_TEXT[c.decision] : el("span", { class: "muted", text: "Not reviewed" })]),
        { num: [3], rowHeads: true, caption: "The clips the model expects you to like most" }));
    }
    const box = $("#review-history");
    if (!p.history.length) { box.replaceChildren(); return; }
    box.replaceChildren(tableView(`History (last ${plural(p.history.length, "decision")})`, el("ul", { class: "rows plain history" },
      p.history.map((h) => el("li", {}, [
        el("strong", { text: DECISION_TEXT[h.decision] }), ` ${h.song || "a clip"} from ${h.zone || "no zone"}`,
        h.reasons.length ? `: ${window.UI.list(h.reasons.map((r) => r.toLowerCase()))}` : "", ".",
        h.note ? el("span", { class: "history-note" }, [` Note: “${h.note}”`]) : null,
        h.simulated ? window.UI.label("simulated", null, { class: "label after" }) : null,
      ])))));
    window.UI.icons(box);
  }

  async function loadReview() {
    const [prefs, review] = await Promise.allSettled([request("GET", "/api/artist/preferences"),
      request("GET", "/api/artist/review/queue?n=1")]);
    state.prefs = prefs.status === "fulfilled" ? prefs.value : null;
    state.review = review.status === "fulfilled" ? review.value : null;
    if (!state.prefs) state.errors["Clip Review"] = prefs.reason;
    renderReview();
  }

  async function simulateReview() {
    const button = $("#review-simulate"), status = $("#review-status");
    button.disabled = true;
    status.dataset.tone = "";
    status.textContent = "Simulating 10 decisions.";
    try {
      const r = await request("POST", "/api/demo/review/simulate?n=10");
      status.dataset.tone = "ok";
      status.textContent = `${r.made} simulated decisions: ${plural(r.likes, "like")}, ${plural(r.nopes, "skip")}.`;
      await loadReview();
    } catch (err) {
      status.dataset.tone = "error";
      status.textContent = problem("Could not simulate the decisions", err);
    } finally {
      button.disabled = false;
    }
  }

  // Two steps, inline: the first click asks, the second forgets.
  function resetReview(e) {
    const button = e.currentTarget, status = $("#review-status");
    if (button.dataset.armed !== "1") {
      button.dataset.armed = "1";
      button.textContent = `Forget all ${plural((state.prefs && state.prefs.n_decisions) || 0, "decision")}`;
      status.dataset.tone = "warn";
      status.textContent = "This deletes every like, skip, reason and note. Click again to confirm.";
      return;
    }
    button.dataset.armed = "";
    button.textContent = "Forget what was learned";
    request("POST", "/api/artist/preferences/reset")
      .then((r) => { status.dataset.tone = "ok"; status.textContent = `Forgot ${plural(r.deleted, "decision")}.`; return loadReview(); })
      .catch((err) => { status.dataset.tone = "error"; status.textContent = problem("Could not forget them", err); });
  }

  // ------------------------------------------------------------ ready to post
  // Edits with every Privacy Guard step on the file, closest to the artist's Style DNA first. Views and likes are
  // simulated (GET /api/dashboard/posts): nothing is posted anywhere.
  const POSTS_SHOWN = 5;
  const postOf = (id) => (state.posts ? state.posts.edits.find((e) => e.id === id) : null);

  function renderPosts() {
    const p = state.posts, box = $("#posts"), old = $("#posts-old");
    if (!p) { failed(box, "the edits"); $("#posts-line").textContent = ""; old.replaceChildren(); renderPlayer(); return; }
    const ready = p.edits.filter((e) => e.ready), notReady = p.edits.filter((e) => !e.ready);
    const byStyle = p.ordered_by === "style";
    $("#posts-line").replaceChildren(ready.length ? (byStyle ? "Closest to your taste first." : "Newest first.")
      : el("a", { href: "#artist/make", text: "Make new edits" }));
    if (ready.length) {
      const playing = state.current && state.current.id;
      const shown = state.postsAll ? ready : ready.slice(0, POSTS_SHOWN);
      const rows = shown.map((e) => [e.song, `${num(e.duration_s, 0)} s`,
        ...(byStyle ? [e.match == null ? "–" : pct(e.match)] : []), num(e.views), num(e.likes),
        el("button", { type: "button", class: "btn btn-ghost btn-sm", text: playing === e.id ? "Playing" : "Play",
          "aria-label": `Play the ${e.song} edit, ${num(e.duration_s, 0)} s`, onclick: () => play(e.id) })]);
      const head = ["Song", "Length", ...(byStyle ? ["Style match"] : []), "Views", "Likes", ""];
      const n = byStyle ? 1 : 0;
      box.replaceChildren(table(head, rows, { num: [2 + n, 3 + n, ...(byStyle ? [2] : [])], right: [1], rowHeads: true,
        cls: "posts", caption: "Edits ready to post, with simulated views and likes" }));
      if (ready.length > POSTS_SHOWN) {
        box.appendChild(el("button", { type: "button", class: "btn btn-ghost btn-sm more", "aria-expanded": String(!!state.postsAll),
          text: state.postsAll ? `Show the best ${POSTS_SHOWN}` : `Show all ${ready.length}`,
          onclick: () => { state.postsAll = !state.postsAll; renderPosts(); } }));
      }
    } else {
      box.replaceChildren();
    }
    const wasOpen = old.querySelector("details") && old.querySelector("details").open;
    old.replaceChildren(...(notReady.length && ready.length ? [tableView(`${plural(notReady.length, "older edit")} not ready to post`,
      table(["Song", "Length", "Missing"], notReady.map((e) => [e.song, `${num(e.duration_s, 0)} s`,
        window.UI.list(e.missing)]), { right: [1], rowHeads: true, caption: "Edits that are not ready to post" }))] : []));
    if (wasOpen) old.querySelector("details").open = true;
    window.UI.icons(old);
    renderPlayer();
  }

  function play(id) {
    state.current = state.edits.find((e) => e.id === id) || null;
    renderPosts();
    const v = $("#player video");
    if (v) v.play().catch(() => {});
  }

  // The edit being looked at: the one picked, else the first ready to post, else the newest rendered one.
  function renderPlayer() {
    const box = $("#player");
    const first = state.posts && state.posts.edits.find((e) => e.ready);
    const edit = state.current || (first && state.edits.find((e) => e.id === first.id)) ||
      state.edits.find((e) => e.status === "ready");
    if (!edit) { box.replaceChildren(); delete box.dataset.edit; return; }
    if (box.dataset.edit === edit.id && box.querySelector("video")) return;    // keep playing what plays
    box.dataset.edit = edit.id;
    const prov = edit.provenance || {};
    const segs = prov.segments || [];
    const post = postOf(edit.id);
    const video = el("video", { controls: true, playsinline: true, preload: "metadata", src: `${edit.video_url}#t=0.1`,
      "aria-label": `Edit of ${edit.song}` });
    box.replaceChildren(
      el("div", { class: "media" }, [video]),
      el("div", { class: "player-info stack" }, [
        el("h3", { class: "title", text: `${edit.song}, ${num(edit.duration_s, 1)} s` }),
        el("p", {}, [window.UI.label("ai-edit", edit.ai_label)]),
        el("h4", { text: post && post.ready ? "Privacy Guard: ready to post" : "Privacy Guard: not ready to post" }),
        window.UI.checks(edit.safety),
        post && post.ready ? el("p", { class: "small" }, [`${num(post.views)} views and ${num(post.likes)} likes.`,
          window.UI.label("simulated", "Simulated, not posted", { class: "label after" })]) : null,
        el("h4", { text: "How it was cut" }),
        edit.style ? el("p", { text: cutSentence(edit) }) : table(["Show time", "Cut"], segs.map((s) => [`${mmss(s.show_start_s)}–${mmss(s.show_end_s)}`, s.kind === "multi_angle"
          ? `${s.angles} angles of one moment, a cut every ${s.shots.length > 1 ? num((s.show_end_s - s.show_start_s) / s.shots.length, 2) : "–"} s, one continuous audio`
          : "One clip, its best part"]), { cls: "cuts", caption: "How the edit was cut" }),
        edit.safety.not_licensable_clips ? el("p", { class: "small muted", text: "Not for licensing." }) : null,
        edit.safety.provenance ? el("p", { class: "small" }, [el("a", { href: `/api/studio/edits/${edit.id}/provenance`, target: "_blank",
          rel: "noopener", text: "Read the provenance manifest" })]) : null,
      ]),
    );
    window.UI.icons(box);
  }

  function cutSentence(edit) {
    const f = edit.style.facts;
    return `${plural(f.shots, "shot")} from ${plural(f.clips, "clip")} (${window.UI.list(f.zones)}), ${num(f.average_shot_s, 1)} s each ` +
      `on average, over ${f.sound === "track" ? "the song's AI-generated track" : "the clips' own sound"}.`;
  }

  function makeVariants(song) {
    open("artist", "style");               // the new variants show up there, two at a time
    window.Studio.variants(song);
  }

  // New edits were rendered (studio.js): refresh the lists, keep what is playing.
  async function refreshEdits() {
    const [edits, songs, posts] = await Promise.allSettled([request("GET", "/api/studio/edits"),
      request("GET", "/api/studio/songs"), request("GET", "/api/dashboard/posts")]);
    if (edits.status === "fulfilled") state.edits = edits.value;
    if (songs.status === "fulfilled") state.songs = songs.value;
    if (posts.status === "fulfilled") state.posts = posts.value;
    renderSongs();
    renderPosts();
    renderArtistLead();
  }

  // -------------------------------------------------------------------- brand
  // Brand View for one brand at a time (js/brand.js has the blocks shared with the printable report). The role is white;
  // the chosen brand's own color is on its name, its number and its charts, nowhere else.
  const SPONSOR_KEY = "afterglow.sponsor";

  function chosenSponsor() {
    let saved = null;
    try { saved = localStorage.getItem(SPONSOR_KEY); } catch (_) { /* private mode: the first sponsor */ }
    return window.Brand.find(state.brand, state.sponsor || saved);
  }

  function pickSponsor(id) {
    state.sponsor = id;
    try { localStorage.setItem(SPONSOR_KEY, id); } catch (_) { /* not remembered */ }
    renderSponsor();
    renderSponsored();
  }

  function renderBrandPick(chosen) {
    const box = $("#brand-pick");
    if (box.childElementCount !== state.brand.sponsors.length) {
      box.replaceChildren(...state.brand.sponsors.map((x) => el("button", { type: "button", "data-brand": x.id, style: `--own:${x.color}`,
        onclick: () => pickSponsor(x.id) }, [swatch(x.color), el("span", {}, [x.short, el("span", { class: "rest", text: x.sponsor.slice(x.short.length) })])])));   // "Zentrix" on a phone
    }
    box.querySelectorAll("[data-brand]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.brand === chosen.id)));
  }

  const POSITION = (p) => p.replace("-", " ");                                     // "top-left" -> "top left"
  const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

  function renderSponsor() {
    const b = state.brand, B = window.Brand;
    if (!b) {
      ["#brand-time-chart", "#brand-song-chart", "#brand-zone-chart", "#brand-compare-chart", "#brand-position-chart", "#brand-size-chart",
        "#brand-places"].forEach((id) => failed(id, "Brand View"));
      ["#sponsor-lead", "#frame-lead", "#brand-place"].forEach((id) => { $(id).textContent = "Brand View could not load."; });
      return;
    }
    const s = chosenSponsor();
    renderBrandPick(s);
    $("#panel-brand").style.setProperty("--own", s.color);
    $("#brand-report").href = `report.html?sponsor=${s.id}`;

    // Exposure
    B.headline($("#sponsor-lead"), s);
    chartIn("brand-time-chart", "brandTime", { ...B.timelineConfig(b, s, { songs: state.pulse ? state.pulse.songs : [], labels: true }),
      plugins: [songBands, crosshair, T.endLabels] });
    exposureBars("brand-song-chart", "brandSongs", s, s.by_song, "song", "by song");
    const zones = s.by_zone.slice();
    if (s.hidden_zones) zones.push(Object.assign({}, s.hidden_zones, { zone: "Smaller zones, merged" }));
    exposureBars("brand-zone-chart", "brandZones", s, zones, "zone", "by zone");
    const all = b.sponsors.slice().sort((x, y) => y.adjusted - x.adjusted);
    $("#brand-compare-chart").style.height = T.hbarHeight(all.length);
    chartIn("brand-compare-chart", "brandCompare", T.hbar({
      labels: all.map((x) => x.short), values: all.map((x) => x.adjusted), colorOf: (i) => all[i].color,
      label: "Adjusted exposure of every brand, each in its own color",
      valueLabel: (v, i) => `${num(v)}, ${pct(all[i].adjusted_share)}`,
      tip: (item) => { const x = all[item.dataIndex]; return [`${num(x.adjusted)} adjusted points, ${num(x.seconds)} s on screen`]; },
    }));

    // In frame
    const places = Object.entries(s.by_position).sort((x, y) => y[1] - x[1]);
    if (places.length) {
      sentence("#frame-lead", [`Mostly ${places[0][0] === "center" ? "in the center" : `at the ${POSITION(places[0][0])}`}: `,
        { key: `${num(places[0][1])} s` }, " in view."]);
    } else $("#frame-lead").textContent = `${s.short} has not been seen in a clip yet.`;
    secondsBars("brand-position-chart", "brandPositions", s, places.map(([p, v]) => [capital(POSITION(p)), v]), "by position in the frame");
    secondsBars("brand-size-chart", "brandSizes", s, ["large", "medium", "small"].filter((z) => s.by_size[z] != null)
      .map((z) => [capital(z), s.by_size[z]]), "by logo size");
    $("#brand-clips-section").hidden = !s.top_clips.length;
    if (s.top_clips.length) $("#brand-clips").replaceChildren(B.topClips(s));

    // Placement
    const first = s.suggestions[0];
    if (first) {
      sentence("#brand-place", [`A banner facing ${first.zone} during ${first.song} would add about `, { key: `${num(first.gain)} points` }, "."]);
      $("#brand-places").replaceChildren(table(["Banner facing", "During", "Clips there without the logo", "Adjusted points"],
        s.suggestions.map((g) => [g.zone, g.song, g.clips, `+${num(g.gain)}`]),
        { num: [2], right: [3], rowHeads: true, cls: "compact", caption: `Where a ${s.short} banner would have been seen, best first` }));
    } else {
      $("#brand-place").textContent = s.clips ? `${s.short} was in view in every intense moment.` : `No clip shows ${s.short} yet.`;
      $("#brand-places").replaceChildren();
    }
    $("#brand-venue").hidden = !first;
    $("#brand-venue").onclick = () => window.VenuePlan.openBanner(s.id);        // the link itself opens the Venue tab
  }

  // Seconds in view, one bar per position or size.
  function secondsBars(boxId, key, s, rows, what) {
    const box = $("#" + boxId);
    if (!rows.length) { box.style.height = ""; box.replaceChildren(el("p", { class: "empty", text: "Nothing in view yet." })); return; }
    box.style.height = T.hbarHeight(rows.length);
    chartIn(boxId, key, T.hbar({ labels: rows.map((r) => r[0]), values: rows.map((r) => r[1]), color: s.color,
      label: `${s.sponsor}: seconds in view ${what}`, valueLabel: (v) => `${num(v)} s` }));
  }

  // Adjusted exposure per song or zone; k-anonymity hides small rows ("hidden" instead of a number).
  function exposureBars(boxId, key, s, rows, name, what) {
    const box = $("#" + boxId);
    if (!rows.length) { box.style.height = ""; box.replaceChildren(el("p", { class: "empty", text: `No exposure ${what} yet.` })); return; }
    box.style.height = T.hbarHeight(rows.length);
    chartIn(boxId, key, T.hbar({
      labels: rows.map((r) => r[name]),
      values: rows.map((r) => (r.hidden ? 0 : r.adjusted || 0)),
      color: s.color,
      label: `${s.sponsor}: adjusted exposure ${what}`,
      valueLabel: (v, i) => (rows[i].hidden ? "hidden" : num(v)),
      tip: (item) => { const r = rows[item.dataIndex]; return r.hidden ? "Hidden: fewer than 5 fans or clips"
        : `${num(r.adjusted)} adjusted, ${num(r.seconds)} s on screen, ${plural(r.clips, "clip")}`; },
    }));
  }

  // ---------------------------------------------------------------- organizer
  const momentAt = (p, t) => (p.moments || []).find((m) => t >= m.start_s && t < m.end_s) || null;
  const gapKeyOf = (c) => `${c.zone}|${c.song}|${c.section}`;

  function renderOrganizer() {
    const p = state.pulse;
    if (!p) {
      ["#energy-chart", "#coverage", "#gaps"].forEach((id) => failed(id, "Show Pulse"));
      ["#organizer-lead", "#gaps-title"].forEach((id) => { $(id).textContent = "Show Pulse could not load."; });
      return;
    }
    const t = p.totals;
    const ranked = p.peaks.filter((pk) => pk.energy != null).sort((a, b) => b.energy - a.energy).slice(0, 3);
    const byZone = {};
    p.gaps.forEach((g) => { byZone[g.zone] = (byZone[g.zone] || 0) + 1; });
    const [worst, most] = Object.entries(byZone).sort((a, b) => b[1] - a[1])[0] || [null, 0];
    if (!t.clips) $("#organizer-lead").textContent = "No clips count yet.";
    else sentence("#organizer-lead", [{ key: pct(t.covered_share) }, " of the show is filmed."]);
    // "9 gaps left, 3 in Back-Left."
    if (!t.gaps) $("#gaps-title").textContent = t.clips ? "No gaps left." : "No clips count yet.";
    else sentence("#gaps-title", [{ key: plural(t.gaps, "gap") }, " left", t.gaps === 1 ? `, in ${worst}.` : most > 1 ? `, ${most} in ${worst}.` : ", one per zone."]);

    // Energy over the show: one line, the three highest moments numbered, the open gaps shaded.
    const ranks = new Map(ranked.map((pk, i) => [pk.t_s, i + 1]));
    const tooltip = T.tooltip({
      title: (items) => { const s = Math.floor(items[0].parsed.x); const m = momentAt(p, s);
        return `${mmss(s)}, ${m ? m.label : "outside the setlist"}`; },
      label: (item) => {
        const s = Math.floor(item.parsed.x);
        const e = p.seconds.smooth[s], n = p.seconds.clips[s];
        const lines = [`Energy ${e == null ? "– (nobody filmed)" : num(e, 2)}`, `${plural(n, "clip")} filming`];
        if (ranks.has(s)) lines.unshift(`Top moment ${ranks.get(s)}`);
        p.gaps.filter((g) => s >= g.focus_start_s && s < g.focus_end_s)
          .forEach((g) => lines.push(`Gap: ${g.label} from ${g.zone}`));
        return lines;
      },
    });
    chartIn("energy-chart", "energy", {
      type: "line",
      label: "Crowd energy per second over the show, with the three top moments numbered and the open gaps shaded",
      data: { datasets: [
        { label: "Energy", data: p.seconds.smooth.map((v, s) => ({ x: s, y: v })),
          borderColor: C.text, borderWidth: 2, pointHoverRadius: 4, pointHitRadius: 6, spanGaps: false,
          borderCapStyle: "round", borderJoinStyle: "round" },
        { label: "Top moments", data: ranked.map((pk, i) => ({ x: pk.t_s, y: pk.energy, rank: i + 1 })),
          showLine: false, pointRadius: 4, pointHoverRadius: 6, pointHitRadius: 12, pointBackgroundColor: C.text,
          pointBorderColor: C.bg, pointBorderWidth: 2 },
      ] },
      options: {
        parsing: true, normalized: true,
        interaction: { mode: "nearest", axis: "x", intersect: false },
        scales: {
          x: timeAxis(p.duration_s),
          y: T.axisY({ min: 0, max: 1.15, afterFit: (axis) => { axis.width = Y_AXIS_WIDTH; },
            ticks: { stepSize: 0.25, callback: (v) => (v <= 1 ? v : "") } }),
        },
        plugins: { tooltip, songBands: { songs: p.songs, labels: true }, peakLabels: { dataset: 1 }, gapShade: { gaps: p.gaps } },
      },
      plugins: [songBands, gapShade, crosshair, peakLabels],
    });

    renderCoverage(p);
    renderGaps(p);
  }

  // Useful clips per zone (zones under k = 5 fans are merged), the zone with the most open gaps in the role's color.
  function renderCoverage(p) {
    const box = $("#coverage");
    const rows = p.zone_groups.map((grp) => {
      const cells = p.coverage.filter((x) => x.zone === grp.label);
      const gaps = p.gaps.filter((g) => grp.zones.includes(g.zone)).length;
      return { label: grp.label, clips: cells.reduce((a, c) => a + (c.useful_clips || 0), 0), gaps, grp };
    });
    if (!rows.length) { box.style.height = ""; box.replaceChildren(el("p", { class: "empty", text: "No useful clips yet." })); return; }
    const most = Math.max(...rows.map((r) => r.gaps));
    box.style.height = T.hbarHeight(rows.length);
    chartIn("coverage", "coverage", T.hbar({
      labels: rows.map((r) => r.label),
      values: rows.map((r) => r.clips),
      colorOf: (i, c) => (most > 0 && rows[i].gaps === most ? c.accent : c.neutral[1]),
      label: "Useful clips per zone, the zone with the most open gaps highlighted",
      valueLabel: (v, i) => `${num(v)}${rows[i].gaps ? `, ${plural(rows[i].gaps, "gap")}` : ""}`,
      tip: (item) => { const r = rows[item.dataIndex]; return [`${plural(r.clips, "useful clip")}, ${plural(r.gaps, "open gap")}`,
        ...(r.grp.merged ? [`Merged: fewer than ${p.k_anonymity} fans per zone`] : [])]; },
    }));
  }

  function challengeCell(c) {
    if (!c) return el("span", { class: "muted", text: "creating" });
    return el("span", {}, [el("strong", { text: `${c.reward_points} points` }), `, taken ${c.accepted_count}`]);
  }

  function renderGaps(p) {
    const box = $("#gaps");
    const chs = state.challenges || [];
    const open = new Map(chs.filter((c) => c.source === "show_pulse" && c.status === "active").map((c) => [gapKeyOf(c), c]));
    const covered = chs.filter((c) => c.source === "show_pulse" && c.closed_reason === "covered").sort((a, b) => b.id - a.id);
    const parts = [];
    if (p.gaps.length) {
      const shown = state.gapsAll ? p.gaps : p.gaps.slice(0, ROWS_SHOWN);
      parts.push(table(["", "Moment", "Zone", "Film this", "Importance", "Challenge"],
        shown.map((g) => [g.rank, g.label, g.zone, `${mmss(g.focus_start_s)}–${mmss(g.focus_end_s)}`, num(g.score, 2),
          challengeCell(open.get(g.key))]),
        { num: [0, 4], caption: "Open gaps, most important first, and their challenges" }));
      if (p.gaps.length > ROWS_SHOWN) parts.push(showAll("gapsAll", p.gaps.length, () => renderGaps(p)));
    } else {
      parts.push(el("p", { class: "empty" }, ["No open gaps: every zone filmed every intense moment. ",
        el("button", { type: "button", class: "link", text: "Simulate one step", onclick: tick })]));
    }
    if (covered.length) {
      parts.push(el("h3", { class: "table-head", text: "Covered" }));
      parts.push(table(["Challenge", "Film this", "Reward", "Filmed by"],
        (state.coveredAll ? covered : covered.slice(0, ROWS_SHOWN)).map((c) => {
          const now = state.flash.has(gapKeyOf(c));
          return [now ? el("span", {}, [c.title, " ", el("span", { class: "key", text: "Just now" })]) : c.title,
            c.window_label, `${c.reward_points} points`,
            plural(c.completed_count, "fan") + (c.completed_count ? "" : " (another clip covered it)")];
        }),
        { caption: "Gaps covered so far" }));
      if (covered.length > ROWS_SHOWN) parts.push(showAll("coveredAll", covered.length, () => renderGaps(p)));
    }
    box.replaceChildren(...parts);
  }

  // ---------------------------------------------------------------- matcher
  function renderMatcher() {
    renderSim();
  }

  // One sentence and two lines: gaps closed per round with the matcher and with random assignment (simulated).
  function renderSim() {
    const sim = state.sim;
    if (!sim) {
      const broken = state.errors["the simulation"] && !state.simLoading;
      $("#matcher-tiles").replaceChildren(...(broken ? [] : [el("p", { class: "hint", text: "Running the simulation." })]));
      if (broken) failed("#sim-chart", "the simulation"); else $("#sim-chart").replaceChildren();
      return;
    }
    const ts = sim.policies.thompson, rnd = sim.policies.random;
    const mid = Math.ceil(sim.rounds / 2) - 1;
    const lift = rnd.mean[mid] ? Math.round((ts.mean[mid] / rnd.mean[mid] - 1) * 100) : 0;
    $("#matcher-tiles").replaceChildren(el("p", {}, [
      `Halfway in, the matcher closed ${num(ts.mean[mid], 0)} gaps, random ${num(rnd.mean[mid], 0)} `,
      el("span", { class: "tabular", text: `(${lift >= 0 ? "+" : ""}${lift}%)` }), "."]));
    const pts = (arr) => arr.map((y, i) => ({ x: i + 1, y }));
    chartIn("sim-chart", "sim", {
      type: "line",
      label: "Gaps closed per round in the simulation: matcher vs random assignment",
      data: { datasets: [
        { label: ts.label, endLabel: "Matcher", data: pts(ts.mean), borderColor: C.accent, backgroundColor: C.accent,
          borderWidth: 2, pointRadius: 3, pointHoverRadius: 5, pointHitRadius: 12, tension: 0.3 },
        { label: rnd.label, endLabel: "Random", data: pts(rnd.mean), borderColor: C.neutral[1], backgroundColor: C.neutral[1],
          endLabelColor: C.muted, borderWidth: 2, pointRadius: 3, pointHoverRadius: 5, pointHitRadius: 12, tension: 0.3 },
      ] },
      options: {
        layout: { padding: { right: END_LABEL_ROOM } },
        interaction: { mode: "index", intersect: false },
        scales: {
          x: T.axisX({ type: "linear", min: 1, max: sim.rounds,
            title: { display: true, text: "Round", color: C.muted, font: { family: FONT, size: 13 } },
            ticks: { color: C.muted, stepSize: 1, font: { family: FONT, size: 13 } } }),
          y: T.axisY({ beginAtZero: true,
            title: { display: true, text: "Gaps closed", color: C.muted, font: { family: FONT, size: 13 } },
            ticks: { precision: 0 } }),
        },
        plugins: {
          tooltip: T.tooltip({
            title: (items) => `Round ${items[0].parsed.x} (simulated)`,
            label: (item) => `${item.dataset.label}: ${num(item.parsed.y, 1)} gaps closed`,
          }),
        },
      },
      plugins: [T.endLabels],
    });
  }

  // ----------------------------------------------- sponsored challenges (of the chosen brand)
  function renderSponsored() {
    const box = $("#sponsored");
    if (!state.summary || !state.brand) { failed(box, "the matcher summary"); $("#sponsored-lead").textContent = "The challenges could not load."; return; }
    const s = chosenSponsor(), mine = state.summary.sponsored.filter((c) => c.sponsor === s.sponsor);
    const running = mine.filter((c) => c.status === "active"), sum = (key) => running.reduce((a, c) => a + c[key], 0);
    if (running.length) {
      sentence("#sponsored-lead", [{ key: plural(running.length, "challenge") }, ` running, ${num(sum("spent"))} of ${num(sum("budget_points"))} points used.`]);
    } else $("#sponsored-lead").textContent = `No ${s.short} challenge is running.`;
    const shown = state.sponsoredAll ? mine : mine.slice(0, ROWS_SHOWN);
    box.replaceChildren(...(mine.length ? [table(["Challenge", "Moment", "Zone", "Per clip", "Budget used", "Clips", "Status"],
      shown.map((c) => [c.title, `${c.song || ""} ${c.section || ""}`.trim() || "Any time", c.zone || "Any zone", `${c.reward_points} points`,
        `${num(c.spent)} of ${num(c.budget_points)}`, c.completed,
        el("span", { class: c.status === "active" ? "" : "muted",
          text: c.status === "active" ? "Running" : c.closed_reason === "budget" ? "Budget used" : "Closed" })]),
      { num: [5], right: [4], rowHeads: true, caption: `${s.short}'s sponsored challenges and their budgets` })] : []));
    if (mine.length > ROWS_SHOWN) box.appendChild(showAll("sponsoredAll", mine.length, renderSponsored));
    $("#sponsored-form").title.placeholder = `${s.short}: film the confetti moment`;
    fillSponsorForm();
  }

  function fillSponsorForm() {
    const form = $("#sponsored-form");
    if (!form || form.dataset.ready || !state.show || !state.pulse) return;
    const opts = (select, values, keepFirst) => {
      if (!keepFirst) select.replaceChildren();
      values.forEach(([v, label]) => select.appendChild(el("option", { value: v, text: label })));
    };
    opts(form.song, state.show.setlist.map((s) => [s.title, s.title + (s.encore ? " (encore)" : "")]));
    opts(form.zone, state.show.zones.map((z) => [z, z]), true);
    const sections = () => {
      const moments = state.pulse.moments.filter((m) => m.song === form.song.value);
      form.section.replaceChildren(...moments.map((m) => el("option", { value: m.section,
        text: `${m.section} (${mmss(m.start_s)}–${mmss(m.end_s)})` })));
    };
    form.song.addEventListener("change", sections);
    sections();
    form.dataset.ready = "1";
  }

  async function launchSponsored(e) {
    e.preventDefault();
    const form = e.currentTarget, status = $("#sponsored-status");
    const body = { sponsor: chosenSponsor().sponsor, song: form.song.value, section: form.section.value,
      zone: form.zone.value || null, reward_points: Number(form.reward_points.value),
      budget_points: Number(form.budget_points.value), title: form.title.value.trim() || null };
    status.dataset.tone = "";
    status.textContent = "Launching.";
    try {
      const c = await request("POST", "/api/challenges/sponsored", body);
      status.dataset.tone = "ok";
      status.textContent = `Launched: “${c.title}”. The matcher can offer it to fans now.`;
      form.title.value = "";
      pushFeed(`Sponsored challenge launched: “${c.title}” (${c.reward_points} points per clip, budget ${c.budget_points}).`);
      await loadLive();
    } catch (err) {
      status.dataset.tone = "error";
      status.textContent = problem("Could not launch it", err);
    }
  }

  // ------------------------------------------------------------ live updates
  function pushFeed(text, cls) {
    state.feed.unshift({ at: new Date(), text, cls });
    state.feed = state.feed.slice(0, ROWS_SHOWN);
    renderFeed();
  }

  function renderFeed() {
    const list = $("#feed");
    list.hidden = !state.feed.length;
    list.replaceChildren(...state.feed.map((f) => el("li", { class: f.cls || null }, [
      el("span", { class: "feed-time", text: clock(f.at) }),
      el("span", { text: f.text })])));
  }

  function setLive(ok, why) {
    state.live = ok;
    $("#live-status").textContent = ok ? "Live." : problem("Live updates paused", why);
  }

  async function loadLive() {
    if (state.liveBusy) return;
    state.liveBusy = true;
    const prevGaps = state.pulse ? state.pulse.gaps : null;
    try {
      const names = ["version", "Show Pulse", "the challenges", "the matcher summary", "Brand View", "the funnel", "the Moment Scan status",
        "the leaderboard"];
      const results = await Promise.allSettled([request("GET", "/api/pulse/version"), request("GET", "/api/pulse"),
        request("GET", "/api/challenges?status=all"), request("GET", "/api/challenges/summary"), request("GET", "/api/brand"),
        request("GET", "/api/dashboard/funnel"), request("GET", "/api/dashboard/scan"), request("GET", "/api/leaderboard")]);
      const v = {};
      results.forEach((r, i) => { if (r.status === "fulfilled") v[names[i]] = r.value; else state.errors[names[i]] = r.reason; });
      if (v.version) state.version = v.version.version;
      if (v["Show Pulse"]) state.pulse = v["Show Pulse"];
      if (v["the challenges"]) state.challenges = v["the challenges"];
      if (v["the matcher summary"]) state.summary = v["the matcher summary"];
      if (v["Brand View"]) state.brand = v["Brand View"];
      if (v["the funnel"]) state.funnel = v["the funnel"];
      if (v["the Moment Scan status"]) state.scan = v["the Moment Scan status"];
      if (v["the leaderboard"]) state.board = v["the leaderboard"];
      if (prevGaps && state.pulse) {
        const now = new Set(state.pulse.gaps.map((g) => g.key));
        const was = new Set(prevGaps.map((g) => g.key));
        const closed = prevGaps.filter((g) => !now.has(g.key));
        state.flash = new Set(closed.map((g) => g.key));
        closed.forEach((g) => pushFeed(`Gap closed: ${g.label} from ${g.zone}. Its challenge is gone for every fan.`, "feed-closed"));
        state.pulse.gaps.filter((g) => !was.has(g.key)).forEach((g) => pushFeed(`New gap: ${g.label} from ${g.zone}.`));
      }
      renderOrganizer();
      renderMatcher();
      renderSponsor();
      renderSponsored();
      renderFan();
      renderFunnel();
      renderScan();
      if (window.VenuePlan.loaded()) window.VenuePlan.load();
      setLive(true);
      $("#updated").textContent = `Updated at ${clock()}.`;
    } finally {
      state.liveBusy = false;
    }
  }

  function schedulePoll() {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(poll, POLL_MS);
  }

  async function poll() {
    if (!document.hidden) {
      try {
        const v = await request("GET", "/api/pulse/version");
        if (!state.live) setLive(true);
        if (state.version && v.version !== state.version) await loadLive();
        else state.version = v.version;
      } catch (err) {
        setLive(false, err);
      }
    }
    schedulePoll();
  }

  async function tick() {
    if (state.ticking) return;
    state.ticking = true;
    $("#tick-once").disabled = true;
    const status = $("#tick-status");
    try {
      const r = await request("POST", "/api/demo/live-tick?fans=4");
      const count = (k) => r.events.filter((e) => e.kind === k).length;
      const passed = count("ignored") + count("not_for_me");
      pushFeed(`Step ${r.tick} (simulated): ${plural(r.fans.length, "fan")} looked, ${count("accepted")} took a challenge, ` +
        `${passed} passed` + (count("dropped") ? `, ${count("dropped")} gave up` : "") +
        (count("capped") ? `, ${count("capped")} already had ${state.summary ? state.summary.caps.max_open : "the most"} open` : "") + ".");
      r.events.filter((e) => e.kind === "completed").forEach((e) =>
        pushFeed(`${e.fan} filmed “${e.challenge}” (+${e.points} points). Simulated clip.`, "feed-done"));
      status.dataset.tone = "ok";
      status.textContent = `Step ${r.tick}: ${r.open_gaps_before} → ${r.open_gaps_after} open gaps.`;
      await loadLive();
    } catch (err) {
      status.dataset.tone = "error";
      status.textContent = problem("Could not simulate a step", err);
      stopAuto();
    } finally {
      state.ticking = false;
      $("#tick-once").disabled = false;
    }
  }

  function stopAuto() {
    clearInterval(state.autoTick);
    state.autoTick = null;
    const b = $("#tick-auto");
    b.setAttribute("aria-pressed", "false");
    b.textContent = `Auto: every ${TICK_MS / 1000} s`;
  }

  function toggleAuto() {
    if (state.autoTick) { stopAuto(); return; }
    const b = $("#tick-auto");
    b.setAttribute("aria-pressed", "true");
    b.textContent = "Auto is on: stop";
    tick();
    state.autoTick = setInterval(tick, TICK_MS);
  }

  // ------------------------------------------------------------------- fans
  // Clip Review's address for a phone on the same Wi-Fi (GET /api/connect), as a QR code made on this computer.
  // The fan page has its own code, for the fans (js/app.js).
  function renderReviewCode() {
    const review = `${(state.connect && state.connect.base_url) || location.origin}/app/review.html`, box = $("#review-qr");
    if (box.dataset.url === review) return;
    box.dataset.url = review;
    box.replaceChildren(window.UI.qr(review, "QR code that opens Clip Review"));
    $("#review-url").textContent = review;
  }

  // "35 fans filmed 227 clips and earned 7,546 points."
  function renderFan() {
    const f = state.funnel;
    if (!f) {
      $("#fan-lead").textContent = "The fans could not load.";
    } else {
      const fans = (f.steps.find((x) => x.key === "accounts") || { count: 0 }).count, clips = f.clips;
      if (!fans) $("#fan-lead").textContent = "No fan has joined yet.";
      else sentence("#fan-lead", [{ key: plural(fans, "fan") }, clips ? ` filmed ${plural(clips, "clip")} and earned ` +
        `${plural(f.points.earned, "point")}.` : " joined; nobody has filmed yet."]);
    }
    renderFanChallenges();
    renderBoard();
  }

  function renderFanChallenges() {
    const box = $("#fan-challenges");
    if (!state.challenges) { failed(box, "the challenges"); $("#fan-challenges-count").textContent = ""; return; }
    const weight = (c) => (c.sponsored ? 0 : c.gap_score);
    const open = state.challenges.filter((c) => c.status === "active")
      .sort((a, b) => weight(b) - weight(a) || b.reward_points - a.reward_points);
    $("#fan-challenges-count").textContent = open.length ? `${open.length} open` : "";
    if (!open.length) {
      box.replaceChildren(el("p", { class: "empty" }, ["No challenge is open: every intense moment is filmed from every zone. ",
        el("button", { type: "button", class: "link", text: "See the coverage", onclick: () => open("organizer", "show") })]));
      return;
    }
    // Gap challenges name their zone in the title; a sponsored one gets it on a second line.
    const shown = state.fanChallengesAll ? open : open.slice(0, ROWS_SHOWN);
    box.replaceChildren(table(["Challenge", "When", "Points"], shown.map((c) => [
      el("span", {}, [c.title, c.sponsored ? window.UI.label("sponsored", "Sponsored", { class: "label after" }) : null,
        c.zone && c.title.includes(c.zone) ? null : el("span", { class: "cell-sub muted", text: c.zone ? `From ${c.zone}` : "From any zone" })]),
      el("span", { class: "nowrap", text: c.window_label }), num(c.reward_points)]),
    { num: [2], right: [1], rowHeads: true, caption: "Open challenges, the most important first" }));
    if (open.length > ROWS_SHOWN) box.appendChild(showAll("fanChallengesAll", open.length, renderFanChallenges));
  }

  function renderBoard() {
    const box = $("#fan-board"), b = state.board;
    if (!b) { failed(box, "the leaderboard"); return; }
    const ranked = b.rows.filter((r) => r.rank != null);
    const rows = state.boardAll ? ranked.slice(0, 10) : ranked.slice(0, ROWS_SHOWN);
    if (!rows.length) {
      box.replaceChildren(el("p", { class: "empty", text: "Nobody has points yet: the first analyzed clip puts its fan on top." }));
      return;
    }
    box.replaceChildren(table(["Rank", "Fan", "Points", "Clips"], rows.map((r) => [r.rank,
      el("span", {}, [r.name, r.simulated ? window.UI.label("simulated", null, { class: "label after" }) : null]),
      num(r.points), num(r.clips)]), { num: [0, 2, 3], cls: "compact", caption: "Leaderboard, top 10" }));
    if (ranked.length > ROWS_SHOWN) box.appendChild(showAll("boardAll", Math.min(10, ranked.length), renderBoard));
  }

  // ---------------------------------------------------------------- funnel
  // Tickets -> accounts -> fans who filmed -> fans who took a challenge. Fans at each step (the first counts tickets), the biggest drop highlighted.
  function renderFunnel() {
    const f = state.funnel, box = $("#funnel");
    if (!f) { failed(box, "the funnel"); return; }
    const steps = f.steps;
    const drops = steps.slice(1).filter((x) => x.from_previous != null).sort((a, b) => a.from_previous - b.from_previous);
    const worst = drops[0];
    box.style.height = T.hbarHeight(steps.length);
    chartIn("funnel", "funnel", T.hbar({
      labels: steps.map((x) => x.label),
      values: steps.map((x) => x.count),
      colorOf: (i, c) => (steps[i] === worst ? c.accent : c.neutral[1]),
      label: "From ticket to challenge: fans at each step, the biggest drop highlighted",
      valueLabel: (v, i) => `${num(v)}${steps[i].from_previous == null ? "" : `, ${pct(steps[i].from_previous)}`}`,
      tip: (item) => { const x = steps[item.dataIndex]; return [`${num(x.count)}, ${num(x.simulated)} simulated`,
        ...(x.from_previous == null ? [] : [`${pct(x.from_previous)} of the step before`])]; },
    }));
  }

  // ----------------------------------------------------------- Moment Scan
  // Real AI or simulated, clips per kind, average time, and the cost (measured from Claude's token counts, or estimated).
  function renderScan() {
    const s = state.scan, box = $("#scan");
    if (!s) { failed(box, "the Moment Scan status"); $("#scan-cost").textContent = ""; $("#scan-title").textContent = "Moment Scan could not load."; return; }
    const done = s.kinds.filter((x) => x.key !== "virtual" && x.clips), clips = done.reduce((a, x) => a + x.clips, 0);
    const timed = done.filter((x) => x.avg_s != null), n = timed.reduce((a, x) => a + x.clips, 0);
    if (clips) {
      sentence("#scan-title", [{ key: plural(clips, "clip") }, " analyzed", n
        ? `, ${num(timed.reduce((a, x) => a + x.avg_s * x.clips, 0) / n, 1)} s each.` : "."]);
    } else $("#scan-title").textContent = "No clip analyzed yet.";
    const avg = (x) => (x && x.avg_s != null ? `${num(x.avg_s, 1)} s` : "–");
    $("#scan-label").textContent = s.real_ai ? "Analyzed by Claude" : "Simulated analysis";
    const rows = s.kinds.filter((x) => x.clips || x.key === "claude" || x.key === "mock").map((x) => [x.label, num(x.clips),
      x.key === "virtual" ? "not analyzed" : avg(x), x.cost_usd == null ? "–" : usd(x.cost_usd)]);
    if (s.failed) rows.push(["Not a playable video", num(s.failed), "–", "–"]);
    box.replaceChildren(table(["Clips", "How many", "Average time", "Cost"], rows,
      { num: [1], right: [2, 3], rowHeads: true, cls: "compact", caption: "Moment Scan: clips by kind of analysis" }));
    const c = s.cost, waiting = s.queue || s.waiting;
    const cost = c.per_clip_usd == null ? "" : `About ${usd(c.per_clip_usd)} per clip with Claude` +
      (c.basis === "measured" ? ", measured." : ", estimated.");
    $("#scan-cost").textContent = [cost, waiting ? `${plural(waiting, "clip")} waiting.` : ""].filter(Boolean).join(" ");
  }

  // --------------------------------------------------------------- navigation
  const at = (role, view) => state.role === role && state.views[role] === view;

  // "#organizer/gaps" -> that tab; "#brand" -> the brand tab that was open last; "#sponsor" is the old name of "#brand".
  function placeOf(hash) {
    const [first, view] = hash.replace(/^#/, "").split("/");
    const role = first === "sponsor" ? "brand" : VIEWS[first] ? first : "artist";
    return { role, view: VIEWS[role].includes(view) ? view : state.views[role] };
  }

  // Every way to a tab goes through the address; the hashchange event then shows it.
  function open(role, view) { location.hash = `#${role}/${view}`; }

  function showPlace({ role, view }) {
    const moved = state.role !== null && !at(role, view), recolor = state.role !== role;
    // The full address in the history, so Back from "#organizer/gaps" knows which tab "#organizer" was.
    if (location.hash !== `#${role}/${view}`) history.replaceState(null, "", `#${role}/${view}`);
    const swap = () => {
      state.role = role;
      state.views[role] = view;
      document.documentElement.dataset.role = role;
      document.querySelectorAll("[data-go]").forEach((a) => {
        if (a.dataset.go === role) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
      });
      Object.keys(VIEWS).forEach((r) => { $(`#panel-${r}`).hidden = r !== role; });
      VIEWS[role].forEach((v) => {
        const tab = $(`#tab-${role}-${v}`);
        $(`#view-${role}-${v}`).hidden = v !== view;
        tab.setAttribute("aria-selected", String(v === view));
        tab.tabIndex = v === view ? 0 : -1;
        if (v === view) tab.parentElement.scrollLeft = tab.offsetLeft - tab.parentElement.clientWidth / 2 + tab.offsetWidth / 2;   // in view on a phone
      });
      if (moved) window.scrollTo(0, 0);
      const said = $("#studio-status");                       // "Noted: you prefer A." belongs to the tab it was said on
      if (moved && said.dataset.tone === "ok") said.textContent = "";
      if (recolor) {
        C = T.colors();
        if (state.loaded) renderCharts();
      }
      Object.values(state.charts).forEach((c) => c.resize());
      window.LiveCrowd.show(at("organizer", "live"));
      if (at("organizer", "venue") && !window.VenuePlan.loaded()) window.VenuePlan.load();
      loadSim();
    };
    if (moved) window.UI.go(swap); else swap();
  }

  // The charts with an accent, in the color of the role that is open.
  function renderCharts() {
    if (state.role === "brand") renderSponsor();
    if (state.role === "organizer") { renderOrganizer(); renderMatcher(); renderFunnel(); }
  }

  // --------------------------------------------------------------------- load
  async function load() {
    const button = $("#refresh");
    button.disabled = true;
    document.body.classList.add("refreshing");          // the previous render stays, dimmed
    const jobs = {
      show: request("GET", "/api/show"), "Show Pulse": request("GET", "/api/pulse"),
      "Brand View": request("GET", "/api/brand"), "the challenges": request("GET", "/api/challenges?status=all"),
      "Artist Studio": request("GET", "/api/studio/songs"), edits: request("GET", "/api/studio/edits"),
      "the matcher summary": request("GET", "/api/challenges/summary"), version: request("GET", "/api/pulse/version"),
      "Clip Review": request("GET", "/api/artist/preferences"), review: request("GET", "/api/artist/review/queue?n=1"),
      "the funnel": request("GET", "/api/dashboard/funnel"), "the Moment Scan status": request("GET", "/api/dashboard/scan"),
      "the edits": request("GET", "/api/dashboard/posts"), "the leaderboard": request("GET", "/api/leaderboard"),
      connect: request("GET", "/api/connect"),
    };
    const names = Object.keys(jobs);
    const results = await Promise.allSettled(Object.values(jobs));
    const value = {};
    state.errors = {};
    results.forEach((r, i) => {
      if (r.status === "fulfilled") value[names[i]] = r.value;
      else state.errors[names[i]] = r.reason;
    });
    state.show = value.show || state.show;
    state.pulse = value["Show Pulse"] || null;
    state.brand = value["Brand View"] || null;
    state.challenges = value["the challenges"] || null;
    state.songs = value["Artist Studio"] || null;
    state.edits = value.edits || state.edits;
    state.summary = value["the matcher summary"] || null;
    state.prefs = value["Clip Review"] || null;
    state.review = value.review || null;
    state.funnel = value["the funnel"] || null;
    state.scan = value["the Moment Scan status"] || null;
    state.posts = value["the edits"] || null;
    state.board = value["the leaderboard"] || null;
    state.connect = value.connect || state.connect;
    if (value.version) state.version = value.version.version;
    if (state.current) state.current = state.edits.find((e) => e.id === state.current.id) || null;
    state.loaded = true;
    renderShowLine();
    renderReviewCode();
    renderFan();
    renderArtist();
    renderSponsor();
    renderSponsored();
    renderOrganizer();
    renderMatcher();
    renderFunnel();
    renderScan();
    renderFeed();
    window.Studio.load();
    if (window.VenuePlan.loaded()) window.VenuePlan.load();
    window.UI.icons();
    document.body.classList.remove("refreshing");
    button.disabled = false;
    $("#updated").textContent = `Updated at ${clock()}.`;
    loadSim();
  }

  // Computed once per server process and heavy on the CPU (a few seconds the first time), so it is asked
  // for only when the Gaps tab is open: the others never wait for it.
  function loadSim() {
    if (state.sim || state.simLoading || !at("organizer", "gaps")) return;
    state.simLoading = true;
    renderSim();
    request("GET", "/api/demo/bandit-simulation")
      .then((sim) => { state.sim = sim; })
      .catch((err) => { state.errors["the simulation"] = err; })
      .finally(() => { state.simLoading = false; renderSim(); });
  }

  function boot() {
    if (hasChart()) T.apply(window.Chart);
    window.UI.icons();
    if (location.hash === "#fan") { location.replace("./"); return; }                 // an old link: the fan page is the Fan role
    document.querySelectorAll("[data-view]").forEach((b) => b.addEventListener("click", () => open(...b.dataset.view.split("/"))));
    document.querySelectorAll(".view-tabs").forEach((list) => list.addEventListener("keydown", (e) => {    // arrow keys move between tabs
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      e.preventDefault();
      const views = VIEWS[state.role], next = views[(views.indexOf(state.views[state.role]) + step + views.length) % views.length];
      open(state.role, next);
      $(`#tab-${state.role}-${next}`).focus();
    }));
    window.addEventListener("hashchange", () => showPlace(placeOf(location.hash)));
    $("#refresh").addEventListener("click", load);
    document.addEventListener("afterglow:edits", refreshEdits);
    $("#tick-once").addEventListener("click", tick);
    $("#tick-auto").addEventListener("click", toggleAuto);
    $("#sponsored-form").addEventListener("submit", launchSponsored);
    $("#review-simulate").addEventListener("click", simulateReview);
    $("#review-reset").addEventListener("click", resetReview);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
    const banner = new URLSearchParams(location.search).get("banner");       // a link from Brand View
    if (banner) window.VenuePlan.openBanner(banner);
    showPlace(placeOf(banner && !location.hash ? "#organizer/venue" : location.hash));
    load().finally(schedulePoll);      // then live: poll the version, reload Show Pulse and the challenges on a change
  }

  boot();
})();
