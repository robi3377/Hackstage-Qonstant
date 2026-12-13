// Venue plan (Organizer, Venue): the venue from above as an SVG built from GET /api/venue. No image, no library.
//
// Everything is drawn once: the zones, the walls shaded by exposure, the banners, one dot per clip. The layer
// checkboxes only show or hide groups that are already there; they never fetch and never change a number.
// Banners can be dragged (Pointer Events) or moved with the arrow keys; only "planned" positions are saved.
// Units in the SVG are meters. Sizes that must stay constant on screen (text, dots) are set from --u, the
// meters per pixel, whenever the plan changes width.
(function () {
  "use strict";

  const { el, num, plural } = window.UI;
  const $ = (id) => document.getElementById(id);
  const NS = "http://www.w3.org/2000/svg";
  const LAYERS_KEY = "afterglow.venue.layers";
  const VIEW = { x: -1, y: -0.4, w: 42, h: 31 };
  const SNAP_M = 2;             // a dragged banner jumps to a mount point this close
  const STEP_M = 0.5;           // arrow keys
  const THROTTLE_MS = 100;      // estimates while dragging
  const WEDGE_M = 2.6;          // how far the field-of-view wedges are drawn
  const MANY_CLIPS = 300;       // above this, wedges only for the zone under the pointer
  const TAP_PX = 22;            // a tap picks the nearest dot this close (a 44 px target)
  const FOV = 66;
  const TOP_WALLS = 8;
  const SOURCES = { synthetic: "synthetic", synthetic_test: "synthetic", ai_generated: "ai-demo" };

  const state = { venue: null, points: null, tips: null, layers: readLayers(), selected: null, clip: null, clipData: null,
    allWalls: false, drag: null, loading: false, again: false, pending: null, px: 1 };
  let svg = null, groups = {}, observer = null;

  // ------------------------------------------------------------------ helpers
  const request = window.UI.request;
  const problem = window.UI.problem;

  function s(tag, attrs, children) {
    const node = document.createElementNS(NS, tag);
    Object.entries(attrs || {}).forEach(([k, v]) => { if (v !== null && v !== undefined && v !== false) node.setAttribute(k, v); });
    (children || []).forEach((c) => c && node.appendChild(typeof c === "string" ? document.createTextNode(c) : c));
    return node;
  }

  const path = (pts, close) => pts.map((p, i) => `${i ? "L" : "M"}${p[0]} ${p[1]}`).join(" ") + (close ? " Z" : "");
  const rad = (deg) => (deg * Math.PI) / 180;
  const wrap = (deg) => ((deg + 180) % 360 + 360) % 360 - 180;
  const bearing = (x0, y0, x1, y1) => (Math.atan2(x1 - x0, -(y1 - y0)) * 180) / Math.PI;
  const signed = (x) => `${Math.round(x) < 0 ? "−" : "+"}${num(Math.abs(Math.round(x)))}`;

  function readLayers() {
    const base = { walls: true, positions: false, saw: false };
    try { return Object.assign(base, JSON.parse(localStorage.getItem(LAYERS_KEY) || "{}")); } catch (_) { return base; }
  }

  // The banner that counts now for a sponsor: the planned one if there is one.
  function bannerOf(id, kind) {
    const mine = state.venue.banners.filter((b) => b.sponsor_id === id);
    return kind ? mine.find((b) => b.kind === kind) : mine.find((b) => b.kind === "planned") || mine.find((b) => b.kind === "actual");
  }

  // ------------------------------------------------------------------ layers
  function applyLayers() {
    const l = state.layers;
    $("layer-walls").checked = l.walls;
    $("layer-positions").checked = l.positions;
    $("layer-saw").checked = l.positions && l.saw;
    $("layer-saw").disabled = !l.positions;
    $("layer-saw-label").classList.toggle("off", !l.positions);
    $("venue-legend").hidden = !l.positions;
    $("venue-panel").hidden = !(l.positions && l.saw);
    $("venue-layout").classList.toggle("with-panel", l.positions && l.saw);
    if (!svg) return;
    show(groups.heat, l.walls);
    show(groups.clips, l.positions);
    show(groups.rays, l.positions && l.saw);
  }

  const show = (g, on) => (on ? g.removeAttribute("display") : g.setAttribute("display", "none"));

  function setLayer(name, on) {
    state.layers[name] = on;
    try { localStorage.setItem(LAYERS_KEY, JSON.stringify(state.layers)); } catch (_) { /* not remembered */ }
    applyLayers();
  }

  // --------------------------------------------------------------------- draw
  function build() {
    const v = state.venue;
    svg = s("svg", { viewBox: `${VIEW.x} ${VIEW.y} ${VIEW.w} ${VIEW.h}`, role: "group", class: "venue-svg",
      "aria-label": `${v.name} from above, the stage at the top` });
    groups = {};
    ["zones", "stage", "walls", "heat", "mounts", "clips", "rays", "labels", "ghosts", "banners"].forEach((name) => {
      groups[name] = s("g", { class: `v-${name}` });
      svg.appendChild(groups[name]);
    });
    groups.zones.appendChild(s("path", { d: path(v.outline, true), class: "v-outline" }));
    v.zones.forEach((z) => groups.zones.appendChild(s("path", { d: path(z.polygon, true), class: "v-zone" + (z.gaps ? " gap" : ""),
      "data-zone": z.zone, style: `fill-opacity:${(0.16 * z.shade).toFixed(3)}` })));
    groups.stage.appendChild(s("path", { d: path(v.stage, true), class: "v-stage" }));
    const top = Math.max(1e-9, ...v.walls.map((w) => w.adjusted_hits));
    v.walls.forEach((w) => {
      const line = { x1: w.x1, y1: w.y1, x2: w.x2, y2: w.y2, "data-segment": w.id };
      groups.walls.appendChild(s("line", Object.assign({ class: "v-wall" }, line)));
      if (w.adjusted_hits > 0) {
        groups.heat.appendChild(s("line", Object.assign({ class: "v-heat", style: `stroke-opacity:${(w.adjusted_hits / top).toFixed(3)}` }, line),
          [s("title", {}, [`${w.label}: ${plural(w.clips, "clip")}, ${num(w.adjusted_hits, 1)} adjusted hits`])]));
      }
    });
    v.mounts.forEach((m) => groups.mounts.appendChild(s("circle", { cx: m.x, cy: m.y, class: "v-mount", "data-px": 2.5 })));
    buildClips();
    buildLabels();
    buildBanners();
    $("venue-plan").replaceChildren(svg);
    svg.addEventListener("click", onTap);
    svg.addEventListener("pointermove", onHover);
    svg.addEventListener("pointerleave", () => activeZone(null));
    if (observer) observer.disconnect();
    if (typeof ResizeObserver === "function") { observer = new ResizeObserver(rescale); observer.observe(svg); }
    rescale();
    applyLayers();
    drawRays();
  }

  function buildClips() {
    const many = state.points.viewpoints.length > MANY_CLIPS;
    groups.clips.classList.toggle("many", many);
    const wedges = {}, dots = s("g", { class: "v-dots" });
    state.venue.zones.forEach((z) => { wedges[z.zone] = groups.clips.appendChild(s("g", { class: "v-wedges", "data-zone": z.zone })); });
    const half = FOV / 2;
    state.points.viewpoints.forEach((p, i) => {
      const a = [p.heading_deg - half, p.heading_deg + half].map((d) => [p.x + WEDGE_M * Math.sin(rad(d)), p.y - WEDGE_M * Math.cos(rad(d))]);
      p.wedge = s("path", { class: "v-wedge", d: `M${p.x} ${p.y} L${a[0][0].toFixed(2)} ${a[0][1].toFixed(2)} A${WEDGE_M} ${WEDGE_M} 0 0 1 ` +
        `${a[1][0].toFixed(2)} ${a[1][1].toFixed(2)} Z` });
      (wedges[p.zone] || groups.clips).appendChild(p.wedge);
      // One dot in the tab order; the arrow keys walk through the others in show order.
      p.dot = s("circle", { cx: p.x, cy: p.y, class: `v-dot ${p.method === "triangulated" ? "sure" : "guess"}`, "data-px": 3.5,
        tabindex: i === 0 ? 0 : -1, role: "button", "data-i": i,
        "aria-label": `Clip from ${p.zone}${p.song ? `, ${p.song}` : ""} at ${window.UI.mmss(p.time_s)}` });
      p.dot.addEventListener("keydown", (e) => onDotKey(e, i));
      p.dot.addEventListener("focus", () => { if (state.layers.saw) showClip(p, 200); });
      dots.appendChild(p.dot);
    });
    groups.clips.appendChild(dots);
  }

  function buildLabels() {
    const v = state.venue;
    const xs = v.stage.map((p) => p[0]), ys = v.stage.map((p) => p[1]);
    groups.labels.appendChild(s("text", { x: Math.min(...xs) + 0.6, y: Math.max(...ys) - 0.6, class: "v-text" }, ["Stage"]));
    v.zones.forEach((z) => groups.labels.appendChild(s("text", { x: z.cx, y: z.cy, class: "v-text v-zone-label",
      "data-zone": z.zone, "text-anchor": "middle" })));
  }

  // "Back-Left, 42 clips, 3 gaps", over as many lines as the zone is wide enough for.
  function layoutLabels() {
    const line = 16 * state.px;
    state.venue.zones.forEach((z) => {
      const text = groups.labels.querySelector(`.v-zone-label[data-zone="${z.zone}"]`);
      const w = z.polygon.map((p) => p[0]);
      const room = Math.min(...[0, 1].map(() => Math.max(...w) - Math.min(...w))) * 0.86;
      const gaps = z.gaps ? plural(z.gaps, "gap") : null;
      const tries = [[[z.zone, z.count_text, gaps].filter(Boolean).join(", ")], [z.zone, [z.count_text, gaps].filter(Boolean).join(", ")],
        [z.zone, z.count_text, gaps].filter(Boolean)];
      for (const lines of tries) {
        text.replaceChildren(...lines.map((t, i) => s("tspan", { x: z.cx, dy: i ? line : -((lines.length - 1) / 2) * line + line * 0.3 }, [t])));
        if ([...text.childNodes].every((n) => n.getComputedTextLength() <= room)) break;
      }
    });
  }

  // ------------------------------------------------------------------ banners
  function buildBanners() {
    groups.ghosts.replaceChildren();
    groups.banners.replaceChildren();
    const ids = [...new Set(state.venue.banners.map((b) => b.sponsor_id))];
    ids.forEach((id) => {
      const actual = bannerOf(id, "actual"), now = bannerOf(id);
      if (now.kind === "planned") {
        const ghost = s("g", { class: "v-ghost", style: place(actual) }, [bannerShape(actual)]);
        groups.ghosts.appendChild(ghost);
      }
      const g = s("g", { class: "v-banner", tabindex: 0, role: "button", "data-sponsor": id, "aria-describedby": "venue-keys",
        "aria-pressed": String(state.selected === id), style: place(now) });
      g.setAttribute("aria-label", bannerLabel(now));
      g.append(s("rect", { class: "v-grab" }), bannerShape(now), s("text", { class: "v-text v-name" }, [now.short]));
      g.addEventListener("pointerdown", (e) => grab(e, g, id));
      g.addEventListener("touchstart", (e) => e.preventDefault(), { passive: false });    // the page must not scroll instead
      g.addEventListener("keydown", (e) => onBannerKey(e, g, id));
      g.addEventListener("focus", () => { if (!state.drag) select(id); });
      groups.banners.appendChild(g);
    });
    rescaleBanners();
  }

  const place = (b) => `transform: translate(${b.x}px, ${b.y}px)`;
  const bannerLabel = (b) => `${b.short} banner, ${b.place}${b.kind === "planned" ? ", planned" : ""}`;

  function bannerShape(b) {
    const g = s("g", { class: "v-shape", transform: `rotate(${b.facing_deg - 180})` });
    g.append(s("line", { x1: -b.width_m / 2, x2: b.width_m / 2, y1: 0, y2: 0, class: "v-cloth", stroke: b.color }),
      s("line", { x1: 0, x2: 0, y1: 0, y2: 1, class: "v-tick", stroke: b.color }));
    return g;
  }

  // The name sits on the back of the banner, outside the room; on the side walls next to it.
  function rescaleBanners() {
    const u = state.px;
    groups.banners.querySelectorAll(".v-banner").forEach((g) => {
      const shape = g.querySelector(".v-shape"), text = g.querySelector(".v-name"), grabbed = g.querySelector(".v-grab");
      const facing = (Number(/rotate\((.*)\)/.exec(shape.getAttribute("transform"))[1]) + 180 + 360) % 360;
      const side = Math.abs(Math.sin(rad(facing))) > 0.7;
      text.setAttribute("text-anchor", !side ? "middle" : facing < 180 ? "start" : "end");
      text.setAttribute("x", !side ? 0 : (facing < 180 ? 14 : -14) * u);
      text.setAttribute("y", !side ? (facing > 90 && facing < 270 ? -8 : 20) * u : 4 * u);
      const size = Math.max(44 * u, 3.4);
      Object.entries({ x: -size / 2, y: -size / 2, width: size, height: size }).forEach(([k, x]) => grabbed.setAttribute(k, x));
    });
    svg.querySelectorAll(".v-tick").forEach((t) => t.setAttribute("y2", 9 * u));
  }

  function rescale() {
    const width = svg.getBoundingClientRect().width;
    if (!width) return;                                   // the tab is hidden: again when it opens
    state.px = VIEW.w / width;
    svg.style.setProperty("--u", state.px);
    svg.querySelectorAll("[data-px]").forEach((c) => c.setAttribute("r", Number(c.dataset.px) * state.px));
    layoutLabels();
    rescaleBanners();
  }

  // ---------------------------------------------------------- moving a banner
  // The spot on a wall for a point: the nearest free mount within reach, else the nearest wall.
  function spot(x, y, id, reach) {
    const v = state.venue;
    let mount = null, best = reach;
    v.mounts.forEach((m) => {
      const d = Math.hypot(m.x - x, m.y - y);
      if (d <= best && !taken(m.x, m.y, id)) { best = d; mount = m; }
    });
    if (mount) return { x: mount.x, y: mount.y, facing_deg: mount.facing_deg, mount_point: mount.id, place: mount.label };
    let out = null, near = Infinity;
    v.walls.forEach((w) => {
      const ex = w.x2 - w.x1, ey = w.y2 - w.y1;
      const t = Math.min(1, Math.max(0, ((x - w.x1) * ex + (y - w.y1) * ey) / (ex * ex + ey * ey)));
      const px = w.x1 + t * ex, py = w.y1 + t * ey, d = Math.hypot(px - x, py - y);
      if (d < near - 1e-9) {
        near = d;
        out = { x: Math.round(px * 100) / 100, y: Math.round(py * 100) / 100, facing_deg: w.facing_deg, mount_point: null, place: w.label };
      }
    });
    return out;
  }

  function taken(x, y, id) {
    const width = bannerOf(id, "actual").width_m;
    const other = state.venue.banners.find((b) => b.sponsor_id !== id && Math.hypot(b.x - x, b.y - y) < (b.width_m + width) / 2 - 1e-6);
    return other ? other.short : null;
  }

  function toMeters(e) {
    const p = new DOMPoint(e.clientX, e.clientY).matrixTransform(svg.getScreenCTM().inverse());
    return [p.x, p.y];
  }

  function moveTo(g, to) {
    const d = state.drag;
    const jumped = to.mount_point !== d.at.mount_point;          // it snapped to a mount, or left one
    d.at = to;
    g.classList.toggle("snapping", jumped || d.keys);
    g.style.transform = `translate(${to.x}px, ${to.y}px)`;
    g.querySelector(".v-shape").setAttribute("transform", `rotate(${to.facing_deg - 180})`);
    rescaleBanners();
    lightWedges(to);
    ask(d.id, to);
  }

  function begin(id, keys) {
    const b = bannerOf(id);
    select(id);
    state.drag = { id, keys, free: [b.x, b.y], at: { x: b.x, y: b.y, facing_deg: b.facing_deg, mount_point: b.mount_point, place: b.place }, moved: false };
  }

  function grab(e, g, id) {
    if (e.button > 0 || state.drag) return;
    e.preventDefault();
    g.focus({ preventScroll: true });
    begin(id, false);
    state.drag.pointer = e.pointerId;
    g.setPointerCapture(e.pointerId);
    g.classList.add("dragging");
    const [x0, y0] = toMeters(e), [bx, by] = state.drag.free;
    const move = (ev) => {
      if (ev.pointerId !== e.pointerId || !state.drag) return;
      const [x, y] = toMeters(ev);
      if (!state.drag.moved && Math.hypot(x - x0, y - y0) < 4 * state.px) return;      // a click, not a drag
      state.drag.moved = true;
      moveTo(g, spot(bx + x - x0, by + y - y0, id, SNAP_M));
    };
    const stop = (save) => () => {
      g.removeEventListener("pointermove", move);
      g.removeEventListener("pointerup", up);
      g.removeEventListener("pointercancel", cancel);
      g.classList.remove("dragging");
      if (state.drag && state.drag.moved && save) commit();
      else putBack();
    };
    const up = stop(true), cancel = stop(false);
    g.addEventListener("pointermove", move);
    g.addEventListener("pointerup", up);
    g.addEventListener("pointercancel", cancel);
  }

  function onBannerKey(e, g, id) {
    const step = { ArrowLeft: [-STEP_M, 0], ArrowRight: [STEP_M, 0], ArrowUp: [0, -STEP_M], ArrowDown: [0, STEP_M] }[e.key];
    if (step) {
      e.preventDefault();
      if (!state.drag) begin(id, true);
      const d = state.drag;
      d.moved = true;
      d.free = [Math.min(40, Math.max(0, d.free[0] + step[0])), Math.min(30, Math.max(0, d.free[1] + step[1]))];
      const to = spot(d.free[0], d.free[1], id, 0.05);          // no jumping to mounts: half a meter at a time
      if (step[0] ? Math.abs(to.y - d.at.y) < 0.01 : Math.abs(to.x - d.at.x) < 0.01) d.free[step[0] ? 1 : 0] = step[0] ? to.y : to.x;
      moveTo(g, to);
    } else if (e.key === "Enter" && state.drag) {
      e.preventDefault();
      commit();
    } else if (e.key === "Escape" && state.drag) {
      e.preventDefault();
      putBack();
    }
  }

  // Save the planned position (the actual one never changes).
  async function commit() {
    const d = state.drag;
    const blocker = taken(d.at.x, d.at.y, d.id);
    if (blocker) { putBack(); say(d.id, null, `The ${blocker} banner hangs there. Pick another spot.`); return; }
    state.drag = null;
    await plan(d.id, d.at);
  }

  async function plan(id, at) {
    const focused = document.activeElement && document.activeElement.closest && document.activeElement.closest(".v-banner");
    try {
      const b = await request("PUT", `/api/venue/planned/${id}`, { x: at.x, y: at.y, facing_deg: at.facing_deg, mount_point: at.mount_point });
      state.venue.banners = state.venue.banners.filter((x) => !(x.sponsor_id === id && x.kind === "planned")).concat(b);
      state.selected = id;
      buildBanners();
      lightWedges(null);
      await ask(id, b, true);
      state.tips = await request("GET", "/api/venue/suggestions");
      renderTips();
    } catch (err) {
      buildBanners();
      say(id, null, problem("Could not move the banner", err));
    }
    if (focused) focusBanner(id);
  }

  function putBack() {
    const d = state.drag;
    state.drag = null;
    lightWedges(null);
    if (!d || !d.moved) return;
    const g = groups.banners.querySelector(`[data-sponsor="${d.id}"]`), b = bannerOf(d.id);
    g.classList.add("snapping");
    g.style.transform = `translate(${b.x}px, ${b.y}px)`;
    g.querySelector(".v-shape").setAttribute("transform", `rotate(${b.facing_deg - 180})`);
    rescaleBanners();
    describe();
  }

  function focusBanner(id) {
    const g = groups.banners.querySelector(`[data-sponsor="${id}"]`);
    if (g) g.focus({ preventScroll: true });
  }

  // ---------------------------------------------------------------- estimates
  const asking = { last: 0, timer: null, seq: 0 };

  // At most one estimate every 100 ms, and always one for the last position.
  function ask(id, at, now) {
    clearTimeout(asking.timer);
    const wait = now ? 0 : Math.max(0, asking.last + THROTTLE_MS - performance.now());
    return new Promise((done) => {
      asking.timer = setTimeout(async () => {
        asking.last = performance.now();
        const seq = ++asking.seq;
        try {
          const e = await request("POST", "/api/venue/estimate", { sponsor_id: id, x: at.x, y: at.y, facing_deg: at.facing_deg });
          if (seq === asking.seq) say(id, e, e.taken_by ? `The ${bannerOf(e.taken_by).short} banner hangs there.` : null);
        } catch (err) {
          if (seq === asking.seq) say(id, null, problem("Could not estimate this spot", err));
        }
        done();
      }, wait);
    });
  }

  // "Lunora here: about 433 adjusted points, -496 vs now, mostly from Front-Right."
  function say(id, e, problem) {
    const line = $("venue-live");
    if (problem) { line.replaceChildren(problem); return; }
    const b = bannerOf(id);
    line.replaceChildren(`${b.short} here: about ${num(e.points)} adjusted points, `, el("span", { class: "key tabular", text: signed(e.delta) }),
      ` vs now${e.main_zone ? `, mostly from ${e.main_zone}` : ""}.`);
  }

  // The line under the plan for the selected banner when nothing moves.
  function describe() {
    const line = $("venue-live"), b = state.selected && bannerOf(state.selected);
    if (!b) { line.textContent = "Select a banner to see what it gets."; return; }
    if (b.kind === "planned") {
      say(b.sponsor_id, b);
    } else {
      line.textContent = `${b.short} hangs on ${b.place}: about ${num(b.points)} adjusted points` +
        `${b.main_zone ? `, mostly from ${b.main_zone}` : ""}.`;
    }
  }

  function select(id) {
    if (!state.venue || !bannerOf(id)) return;
    state.selected = id;
    groups.banners.querySelectorAll(".v-banner").forEach((g) => g.setAttribute("aria-pressed", String(g.dataset.sponsor === id)));
    describe();
  }

  // The wedges that would have the banner in view.
  function lightWedges(at) {
    if (!state.layers.positions && at) return;
    state.points.viewpoints.forEach((p) => {
      const on = Boolean(at) && Math.abs(wrap(bearing(p.x, p.y, at.x, at.y) - p.heading_deg)) <= FOV / 2 &&
        Math.cos(rad(bearing(at.x, at.y, p.x, p.y) - at.facing_deg)) > 0;
      p.wedge.classList.toggle("lit", on);
    });
  }

  // --------------------------------------------------------------- clip dots
  function activeZone(zone) {
    groups.clips.querySelectorAll(".v-wedges").forEach((g) => g.classList.toggle("active", g.dataset.zone === zone));
  }

  function onHover(e) {
    if (!groups.clips.classList.contains("many") || !e.target.dataset) return;
    if (e.target.dataset.zone) activeZone(e.target.dataset.zone);
  }

  // A tap picks the nearest dot within 22 px; tapping the same place again picks the next one of a stack.
  function onTap(e) {
    if (!state.layers.positions || e.target.closest(".v-banner")) return;
    const [x, y] = toMeters(e), reach = TAP_PX * state.px;
    const near = state.points.viewpoints.map((p) => [Math.hypot(p.x - x, p.y - y), p]).filter(([d]) => d <= reach).sort((a, b) => a[0] - b[0]);
    if (!near.length) return;
    const stack = near.filter(([d]) => d <= near[0][0] + 3 * state.px).map(([, p]) => p);
    const at = stack.findIndex((p) => p.clip_id === state.clip);
    openClip(stack[(at + 1) % stack.length]);
  }

  function openClip(p) {
    if (!state.layers.saw) setLayer("saw", true);
    p.dot.focus({ preventScroll: true });
    showClip(p, 0);
  }

  function onDotKey(e, i) {
    const dots = state.points.viewpoints;
    const go = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (go) {
      e.preventDefault();
      focusDot((i + go + dots.length) % dots.length);
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openClip(dots[i]);
    }
  }

  function focusDot(i) {
    state.points.viewpoints.forEach((p, k) => p.dot.setAttribute("tabindex", k === i ? 0 : -1));
    state.points.viewpoints[i].dot.focus();
  }

  let clipTimer = null;
  function showClip(p, wait) {
    if (state.clip === p.clip_id && state.clipData) return;
    clearTimeout(clipTimer);
    clipTimer = setTimeout(async () => {
      state.clip = p.clip_id;
      try {
        const data = await request("GET", `/api/venue/clips/${p.clip_id}/hits`);
        if (state.clip !== p.clip_id) return;
        state.clipData = data;
      } catch (err) {
        state.clipData = null;
        $("venue-panel").replaceChildren(el("p", { class: "empty", text: problem("Could not load that clip", err) }));
        return;
      }
      drawRays();
    }, wait);
  }

  function drawRays() {
    const d = state.clipData, box = $("venue-panel");
    groups.rays.replaceChildren();
    state.points.viewpoints.forEach((p) => p.dot.classList.toggle("picked", Boolean(d) && p.clip_id === d.clip_id));
    if (!d) {
      box.replaceChildren(el("p", { class: "empty", text: "Pick a dot on the plan to see what that clip filmed." }));
      return;
    }
    const hit = new Set(d.hits.map((h) => h.segment_id));
    d.rays.forEach((r) => groups.rays.append(s("line", { x1: d.x, y1: d.y, x2: r.x, y2: r.y, class: "v-ray" })));
    state.venue.walls.filter((w) => hit.has(w.id)).forEach((w) => groups.rays.appendChild(s("line",
      { x1: w.x1, y1: w.y1, x2: w.x2, y2: w.y2, class: "v-hit" })));
    groups.rays.append(s("circle", { cx: d.x, cy: d.y, class: "v-here", "data-px": 6, r: 6 * state.px }));
    const picture = d.thumb_url
      ? el("div", { class: "media" }, [el("img", { src: d.thumb_url, alt: "A frame of the clip" })])
      : el("p", { class: "venue-nopic small muted", text: d.source === "simulated" ? "A simulated clip: there is no video."
        : "No picture for this clip." });
    box.replaceChildren(picture, el("div", { class: "venue-clip" }, [
      el("p", { text: d.saw }), el("p", { class: "small muted", text: d.position }),
      window.UI.label("estimate", "Estimated positions"), SOURCES[d.source] ? window.UI.label(SOURCES[d.source]) : null]));
  }

  // ------------------------------------------------------------ text and table
  function renderTips() {
    const t = state.tips, best = t.suggestions.find((x) => x.move), lead = $("venue-lead");
    lead.textContent = best ? `Moving the ${bannerOf(best.sponsor_id).short} banner would add about ` +
      `${num(best.delta)} adjusted points.` : "No banner would gain 15% or more by moving.";
    const rows = t.suggestions.filter((x) => x.move).map((x) => {      // only the tips that can be applied
      const planned = bannerOf(x.sponsor_id, "planned");
      const applied = Boolean(planned && x.mount_point && planned.mount_point === x.mount_point);
      const button = x.move ? el("button", { type: "button", class: "btn btn-ghost btn-sm", disabled: applied,
        "aria-label": `Apply: move the ${bannerOf(x.sponsor_id).short} banner to ${x.mount_label}`, text: applied ? "Applied" : "Apply",
        onclick: () => apply(x) }) : null;
      return el("li", {}, [el("p", { text: `Move ${bannerOf(x.sponsor_id).short} to ${x.mount_label}, about ${signed(x.delta)} points.` }), button]);
    });
    if (t.challenge) {
      rows.push(el("li", {}, [el("p", { text: `Film ${t.challenge.zone} for ${bannerOf(t.challenge.sponsor_id).short}, about ${signed(t.challenge.gain)} points.` }),
        el("a", { class: "btn btn-ghost btn-sm", href: "#organizer/gaps", text: "See the gaps" })]));
    }
    $("venue-tips").replaceChildren(...rows);
    $("venue-reset").disabled = !state.venue.banners.some((b) => b.kind === "planned");
  }

  function apply(x) {
    const g = groups.banners.querySelector(`[data-sponsor="${x.sponsor_id}"]`);
    select(x.sponsor_id);
    g.classList.add("snapping");
    g.style.transform = `translate(${x.x}px, ${x.y}px)`;
    const wait = window.UI.reduceMotion.matches ? 0 : 200;
    setTimeout(() => plan(x.sponsor_id, x), wait);
    $("venue-plan").scrollIntoView({ block: "nearest" });
  }

  // Where the cameras point: adjusted hits per wall segment as bars next to the plan (top 8, then "Show all").
  let wallChart = null;
  function renderWalls() {
    const walls = state.venue.walls.filter((w) => w.clips > 0).sort((a, b) => b.adjusted_hits - a.adjusted_hits);
    const box = $("venue-walls"), more = $("venue-walls-more"), T = window.ChartTheme;
    if (!walls.length || typeof window.Chart !== "function") {
      if (wallChart) { wallChart.destroy(); wallChart = null; }
      box.style.height = "";
      box.replaceChildren(el("p", { class: "empty", text: walls.length ? "The chart library did not load." : "No clip points at a wall yet." }));
      more.hidden = true;
      return;
    }
    const rows = state.allWalls ? walls : walls.slice(0, TOP_WALLS);
    const config = T.hbar({
      labels: rows.map((w) => w.label),
      values: rows.map((w) => Math.round(w.adjusted_hits * 10) / 10),
      label: "Adjusted camera hits per wall segment",
      valueLabel: (v) => num(v, 1),
      tip: (item) => { const w = rows[item.dataIndex]; return [`${num(w.adjusted_hits, 1)} adjusted hits, ${plural(w.clips, "clip")}`,
        `${num(w.detected_hits, 1)} from a banner seen in the clip`]; },
    });
    box.style.height = T.hbarHeight(rows.length);
    if (wallChart && box.contains(wallChart.canvas)) {
      wallChart.data = config.data;
      wallChart.update("none");
    } else {
      if (wallChart) wallChart.destroy();
      const canvas = el("canvas", { role: "img", "aria-label": config.label });
      box.replaceChildren(canvas);
      wallChart = new window.Chart(canvas, config);
    }
    more.hidden = walls.length <= TOP_WALLS;
    more.textContent = state.allWalls ? `Show the top ${TOP_WALLS}` : `Show all ${walls.length}`;
    more.setAttribute("aria-expanded", String(state.allWalls));
  }

  function renderText() {
    const v = state.venue, p = state.points;
    $("venue-name").textContent = `${v.name}, fictional`;
    document.querySelectorAll("[data-venue-note]").forEach((n) => { n.textContent = v.note; });
    $("venue-fit").textContent = v.banners.filter((b) => b.kind === "actual").map((b) => b.fit.sentence).join(" ");
    const count = p.viewpoints.length;
    $("venue-legend").textContent = "A filled dot was placed from a sponsor banner seen in the clip, a hollow one is a guess inside its zone. " +
      `${plural(count, "clip")} shown, ${num(p.hidden)} hidden for privacy.`;
  }

  // --------------------------------------------------------------------- load
  // Called when the Venue tab opens and whenever a clip changed (dashboard.js polls the version).
  async function load() {
    if (state.loading) { state.again = true; return; }
    state.loading = true;
    try {
      const [venue, points, tips] = await Promise.all([request("GET", "/api/venue"), request("GET", "/api/venue/viewpoints"),
        request("GET", "/api/venue/suggestions")]);
      if (state.drag) { state.again = true; return; }                // never redraw under a moving banner
      const active = document.activeElement, banner = active && active.closest && active.closest(".v-banner");
      const dot = active && active.classList && active.classList.contains("v-dot") ? state.clip : null;
      Object.assign(state, { venue, points, tips });
      if (!state.selected) state.selected = (tips.suggestions.find((x) => x.move) || tips.suggestions[0] || {}).sponsor_id || null;
      build();
      renderText();
      renderTips();
      renderWalls();
      describe();
      $("venue-problem").textContent = "";
      if (banner) focusBanner(banner.dataset.sponsor);
      if (dot) { const i = points.viewpoints.findIndex((p) => p.clip_id === dot); if (i >= 0) focusDot(i); }
      if (state.pending) { const id = state.pending; state.pending = null; openBanner(id); }
    } catch (err) {
      $("venue-problem").textContent = problem("Could not load the venue plan", err) + " It tries again with the next change.";
    } finally {
      state.loading = false;
      if (state.again) { state.again = false; setTimeout(load, 400); }
    }
  }

  // From Brand View: "See it on the venue plan".
  function openBanner(id, tries) {
    if (!state.venue) { state.pending = id; return; }
    if (!bannerOf(id)) return;
    if (!$("venue-section").offsetParent && (tries || 0) < 40) {       // the tab is still changing
      setTimeout(() => openBanner(id, (tries || 0) + 1), 50);
      return;
    }
    select(id);
    $("venue-lead").scrollIntoView({ block: "start" });
    focusBanner(id);
  }

  async function reset() {
    try {
      await request("DELETE", "/api/venue/planned");
      state.venue.banners = state.venue.banners.filter((b) => b.kind === "actual");
      state.tips = await request("GET", "/api/venue/suggestions");
      buildBanners();
      renderTips();
      describe();
    } catch (err) {
      $("venue-problem").textContent = problem("Could not go back to the actual layout", err);
    }
  }

  function boot() {
    $("layer-walls").addEventListener("change", (e) => setLayer("walls", e.target.checked));
    $("layer-positions").addEventListener("change", (e) => setLayer("positions", e.target.checked));
    $("layer-saw").addEventListener("change", (e) => setLayer("saw", e.target.checked));
    $("venue-reset").addEventListener("click", reset);
    $("venue-walls-more").addEventListener("click", () => { state.allWalls = !state.allWalls; renderWalls(); });
    applyLayers();
  }

  boot();
  window.VenuePlan = { load, openBanner, loaded: () => Boolean(state.venue) };
})();
