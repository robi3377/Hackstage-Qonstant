// Live crowd (Organizer, Live): one dot per person in the venue, moving in real time, and how many people are in each
// location. The people are simulated by the server (GET /api/crowd/live, see backend/app/live_crowd.py).
//
// The server is asked once a second; between two answers every dot glides to its new place, so the dots are at most a
// second behind the counts. Nothing is asked or drawn while the tab is hidden, the view is scrolled away or paused.
// With "reduce motion" on, the dots are redrawn every few seconds instead of gliding.
(function () {
  "use strict";

  const { el, num, plural, mmss } = window.UI;
  const { request, reduceMotion } = window.UI;
  const $ = (id) => document.getElementById(id);
  const NS = "http://www.w3.org/2000/svg";
  const VIEW = { x: -1, y: -0.4, w: 42, h: 31 };     // meters, as in the venue plan
  const POLL_MS = 1000, CALM_POLL_MS = 5000;         // the second one with "reduce motion" on
  const RETRY_MS = 4000;
  const STALE_MS = 3000;                             // after a longer break the dots jump instead of gliding

  const state = { plan: null, live: null, picked: null, open: false, seen: true, paused: false, busy: false,
    from: null, to: null, shown: null, arrived: 0, glide: POLL_MS, timer: null, frame: null };
  let canvas = null, svg = null, chart = null;

  const running = () => state.open && state.seen && !state.paused && !document.hidden;

  function s(tag, attrs, text) {
    const node = document.createElementNS(NS, tag);
    Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
    if (text) node.textContent = text;
    return node;
  }

  // --------------------------------------------------------------------- plan
  function build() {
    const p = state.plan, path = (pts) => pts.map((q, i) => `${i ? "L" : "M"}${q[0]} ${q[1]}`).join(" ") + " Z";
    canvas = el("canvas", { "aria-hidden": "true" });
    svg = s("svg", { viewBox: `${VIEW.x} ${VIEW.y} ${VIEW.w} ${VIEW.h}`, role: "group", class: "venue-svg",
      "aria-label": `${p.name} from above, the stage at the top. Pick a location to see how many people are there.` });
    const place = (name, d) => {
      const node = s("path", { d, class: "c-place", role: "button", tabindex: 0, "data-place": name, "aria-pressed": "false" });
      node.addEventListener("click", () => pick(name));
      node.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(name); } });
      return node;
    };
    svg.append(place(p.walkways, path(p.outline)), s("path", { d: path(p.stage), class: "v-stage" }),
      ...p.zones.map((z) => place(z.name, path(z.polygon))), s("path", { class: "c-picked" }));    // its outline over the neighbours'
    const xs = p.stage.map((q) => q[0]), ys = p.stage.map((q) => q[1]);
    svg.append(s("text", { x: (Math.min(...xs) + Math.max(...xs)) / 2, y: (Math.min(...ys) + Math.max(...ys)) / 2,
      class: "v-text", "text-anchor": "middle" }, "Stage"));
    p.zones.forEach((z) => svg.append(
      s("text", { x: z.cx, y: z.cy, class: "v-text", "data-name": z.name, "text-anchor": "middle" }, z.name),
      s("text", { x: z.cx, y: z.cy, class: "v-text c-count", "data-count": z.name, "text-anchor": "middle" })));
    $("crowd-plan").replaceChildren(canvas, svg);
    if (typeof ResizeObserver === "function") new ResizeObserver(resize).observe($("crowd-plan"));
    if (typeof IntersectionObserver === "function") {
      new IntersectionObserver((entries) => { state.seen = entries[entries.length - 1].isIntersecting; wake(); },
        { rootMargin: "120px" }).observe($("crowd-plan"));
    }
    resize();
  }

  function resize() {
    const box = $("crowd-plan").getBoundingClientRect();
    if (!box.width) return;                                  // the tab is hidden: again when it opens
    const scale = window.devicePixelRatio || 1, u = VIEW.w / box.width;
    canvas.width = Math.round(box.width * scale);
    canvas.height = Math.round(box.height * scale);
    svg.style.setProperty("--u", u);
    state.plan.zones.forEach((z) => {                        // the name above, the count under it, at any size
      svg.querySelector(`[data-name="${z.name}"]`).setAttribute("y", z.cy - 4 * u);
      svg.querySelector(`[data-count="${z.name}"]`).setAttribute("y", z.cy + 18 * u);
    });
    draw();
  }

  // --------------------------------------------------------------------- dots
  function glideTo(dots) {
    const n = dots.length * 2, now = performance.now(), gap = now - state.arrived;
    const next = new Float32Array(n);
    dots.forEach((d, i) => { next[i * 2] = d[0]; next[i * 2 + 1] = d[1]; });
    const jump = !state.shown || state.shown.length !== n || gap > STALE_MS || reduceMotion.matches;
    state.from = jump ? next : Float32Array.from(state.shown);
    state.to = next;
    state.shown = Float32Array.from(state.from);
    state.glide = jump ? POLL_MS : Math.max(400, Math.min(1600, gap));       // as long as the last answer took to come
    state.arrived = now;
  }

  function draw() {
    if (!canvas || !state.live || !state.shown) return;
    const ctx = canvas.getContext("2d"), k = canvas.width / VIEW.w, scale = window.devicePixelRatio || 1;
    const t = Math.min(1, (performance.now() - state.arrived) / state.glide);
    for (let i = 0; i < state.to.length; i++) state.shown[i] = state.from[i] + (state.to[i] - state.from[i]) * t;
    const C = window.ChartTheme.colors(), names = state.live.locations.map((l) => l.name);
    const radius = Math.max(1.5, Math.min(2.6, canvas.width / scale / 250)) * scale;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    [false, true].forEach((picked) => {                      // the picked location's people last, in the role's color
      ctx.fillStyle = picked ? C.accent : C.neutral[1];
      ctx.beginPath();
      state.live.dots.forEach((d, i) => {
        if ((names[d[2]] === state.picked) !== picked) return;
        const x = (state.shown[i * 2] - VIEW.x) * k, y = (state.shown[i * 2 + 1] - VIEW.y) * k;
        ctx.moveTo(x + radius, y);
        ctx.arc(x, y, radius, 0, Math.PI * 2);
      });
      ctx.fill();
    });
  }

  function animate() {
    state.frame = null;
    draw();
    if (running() && !reduceMotion.matches) state.frame = requestAnimationFrame(animate);
  }

  // ------------------------------------------------------------------ numbers
  function pick(name) {
    state.picked = name;
    renderNumbers();
    draw();
  }

  function renderNumbers() {
    const live = state.live, at = live.locations.find((l) => l.name === state.picked), d = at.change_1m;
    $("crowd-lead").textContent = `${at.name}: ${plural(at.people, "person", "people")} now` + (d == null ? "."
      : d === 0 ? ", the same as a minute ago." : `, ${num(Math.abs(d))} ${d > 0 ? "more" : "fewer"} than a minute ago.`);
    $("crowd-title").replaceChildren(el("span", { class: "key tabular", text: plural(live.people, "person", "people") }), " in the venue now.");
    $("crowd-clock").textContent = `${live.song ? `${live.song}, ` : ""}${mmss(live.show_second)}.`;
    live.locations.forEach((l) => {
      const place = svg.querySelector(`[data-place="${l.name}"]`), count = svg.querySelector(`[data-count="${l.name}"]`);
      place.setAttribute("aria-pressed", String(l.name === state.picked));
      place.setAttribute("aria-label", `${l.name}, ${plural(l.people, "person", "people")}`);
      if (count) count.textContent = num(l.people);
    });
    svg.querySelector(".c-picked").setAttribute("d", svg.querySelector(`[data-place="${state.picked}"]`).getAttribute("d"));
    renderBars();
  }

  function renderBars() {
    const rows = state.live.locations, box = $("crowd-bars"), T = window.ChartTheme;
    if (typeof window.Chart !== "function") {                // the plan has the same numbers, except the walkways
      box.replaceChildren(el("p", { class: "empty", text: `${rows[rows.length - 1].name}: ${num(rows[rows.length - 1].people)} people.` }));
      return;
    }
    const config = T.hbar({
      labels: rows.map((l) => l.name), values: rows.map((l) => l.people), label: "People in each location now",
      colorOf: (i, c) => (rows[i].name === state.picked ? c.accent : c.neutral[1]), valueLabel: (v) => num(v),
      tip: (item) => [plural(item.raw, "person", "people")],
    });
    config.options.scales.x.max = Math.ceil((Math.max(...rows.map((l) => l.people)) + 10) / 50) * 50;   // bars move, not the scale
    config.options.onClick = (_e, hits) => { if (hits.length) pick(state.live.locations[hits[0].index].name); };
    if (chart && box.contains(chart.canvas)) {
      chart.data = config.data;
      chart.options.scales.x.max = config.options.scales.x.max;
      chart.update("none");
      return;
    }
    box.style.height = T.hbarHeight(rows.length);
    const node = el("canvas", { role: "img", "aria-label": config.label });
    box.replaceChildren(node);
    chart = new window.Chart(node, config);
  }

  // --------------------------------------------------------------------- live
  async function poll() {
    clearTimeout(state.timer);
    if (state.busy || !running()) return;
    state.busy = true;
    const asked = performance.now();
    let wait = reduceMotion.matches ? CALM_POLL_MS : POLL_MS;
    try {
      if (!state.plan) { state.plan = await request("GET", "/api/crowd/plan"); build(); }
      const live = await request("GET", "/api/crowd/live");
      if (!state.paused) {                                   // paused while the answer was on its way: keep the picture
        state.live = live;
        if (!state.picked) state.picked = live.locations.reduce((a, b) => (b.people > a.people ? b : a)).name;
        glideTo(live.dots);
        renderNumbers();
        $("crowd-pause").disabled = false;
        if (!state.frame) animate();
      }
    } catch (_) {
      if (!state.live) $("crowd-title").textContent = "Live crowd";
      $("crowd-lead").textContent = "Could not load the live crowd; it tries again by itself.";
      wait = RETRY_MS;
    } finally {
      state.busy = false;
    }
    state.timer = setTimeout(poll, Math.max(100, wait - (performance.now() - asked)));
  }

  function wake() {
    if (!running()) return;
    if (!state.frame && state.live) animate();
    poll();
  }

  // Called by dashboard.js on every tab change.
  function show(open) {
    state.open = open;
    if (open && canvas) resize();
    wake();
  }

  $("crowd-pause").addEventListener("click", () => {
    state.paused = !state.paused;
    $("crowd-pause").textContent = state.paused ? "Resume" : "Pause";
    wake();
  });
  document.addEventListener("visibilitychange", wake);

  window.LiveCrowd = { show };
})();
