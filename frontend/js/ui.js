// Afterglow UI helpers shared by every page: view transitions, icons, formatting, labels.
// Plain script (no build step); everything is on window.UI.
(function () {
  "use strict";

  const reduceMotion = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : { matches: false };

  // Screen and tab changes: a quiet cross-fade with the View Transitions API when the browser has it,
  // an instant swap otherwise (and when the user prefers less motion).
  function go(fn) {
    if (typeof document.startViewTransition === "function" && !reduceMotion.matches && !document.hidden) {
      try {
        const t = document.startViewTransition(fn);
        // A transition is skipped when another one starts first; the swap still happens, so that is not an error.
        [t.ready, t.finished, t.updateCallbackDone].forEach((p) => p && p.catch(() => {}));
        return t;
      } catch (_) { /* fall through to an instant swap */ }
    }
    fn();
    return null;
  }

  // Lucide icons: <i data-lucide="upload"></i> becomes an outline SVG, stroke 1.75, 18 px.
  function icons(root) {
    if (!window.lucide || typeof window.lucide.createIcons !== "function") return;
    window.lucide.createIcons({
      icons: window.lucide.icons,
      root: root || document,
      attrs: { "stroke-width": 1.75, width: 18, height: 18, "aria-hidden": "true", focusable: "false" },
    });
  }

  // Elements: el("p", { class: "muted", text: "..." }, [children]).
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v === undefined || v === null || v === false) return;
      if (k === "text") node.textContent = v;
      else if (k === "style") node.style.cssText = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    });
    (children || []).forEach((c) => c != null && node.appendChild(typeof c === "string" ? document.createTextNode(c) : c));
    return node;
  }

  // ------------------------------------------------------------ formatting
  const num = (x, digits) => (x == null || Number.isNaN(Number(x)) ? "–" : Number(x).toLocaleString("en-GB", {
    maximumFractionDigits: digits || 0, minimumFractionDigits: digits || 0 }));
  const pct = (x) => (x == null ? "–" : `${Math.round(x * 100)}%`);
  const plural = (n, word, many) => `${num(n)} ${n === 1 ? word : (many || word + "s")}`;
  // Show time: 76 -> "1:16".
  const mmss = (seconds) => {
    const s = Math.max(0, Math.floor(seconds || 0));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  };
  // Clip time with tenths: 3.5 -> "0:03.5".
  const mmssTenths = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, "0")}`;
  const clock = (d) => (d || new Date()).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const hhmm = (d) => (d || new Date()).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  const date = (iso) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" });
  const shortDate = (iso) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
  const bytes = (n) => {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  };
  // "a, b and c"
  const list = (items) => {
    const xs = items.filter(Boolean);
    if (xs.length <= 1) return xs.join("");
    return `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`;
  };

  // Table cells: "num" (tabular figures) for plain digits; "r" (right-aligned, proportional) when the text has a
  // period, comma or colon, which Schibsted Grotesk's tabular figures make as wide as a digit ("0 . 69").
  const numClass = (cell) => (typeof cell === "string" || typeof cell === "number") && /[.,:]/.test(String(cell)) ? "r" : "num";

  // --------------------------------------------------------------- labels
  // Small muted text next to the thing it describes. Never a badge.
  const LABELS = {
    simulated: "Simulated",
    "simulated-time": "Simulated time",
    "simulated-fans": "Simulated fans",
    "simulated-show": "Simulated show",
    simulation: "Simulation",
    ai: "AI-generated - Afterglow",
    "ai-edit": "AI-generated - Afterglow",
    "ai-demo": "AI-generated demo content",
    synthetic: "Synthetic demo clip (ffmpeg)",
    "sim-analysis": "Simulated analysis",
    claude: "Analyzed by Claude",
    "written-claude": "Written by Claude",
    demo: "Demo",
  };
  function label(kind, text, attrs) {
    return el("span", Object.assign({ class: "label", "data-label": kind, text: text || LABELS[kind] || kind }, attrs || {}));
  }

  // -------------------------------------------------------- safe to publish
  // What was done to an edit before it can leave the platform: two columns of plain text, a check or an x.
  // `safety` is what the server recorded after reading the finished file back.
  const PROVENANCE = { c2pa: "C2PA, test certificate", sidecar: "Sidecar JSON" };
  function checks(safety, without = []) {
    const s = safety || {};
    const lines = s.subtitles ? (s.subtitle_lines ? `On, ${plural(s.subtitle_lines, "line")}` : "On, nothing is sung here") : "Off";
    const rows = [
      ["Faces blurred", s.faces_blurred, s.faces_blurred ? (s.crowd_faces ? `Yes, ${num(s.crowd_faces)} in the crowd` : "Yes, none found") : "No"],
      ["AI label", s.ai_label, s.ai_label ? "Yes" : "No"],
      ["Provenance", !!s.provenance, PROVENANCE[s.provenance] || "None"],
      ["Subtitles", s.subtitles, lines],
    ].filter(([name]) => !without.includes(name));
    const dl = el("dl", { class: "checks" }, rows.flatMap(([name, ok, text]) => [el("dt", { text: name }),
      el("dd", {}, [el("i", { "data-lucide": ok ? "check" : "x" }), el("span", { text })])]));
    icons(dl);
    return dl;
  }

  // Clips the Clip Passport keeps out of edits and out of Clip Review: "4 clips left out: no consent."
  function leftOut(node, count, simulated) {
    node.hidden = !count;
    if (!count) { node.replaceChildren(); return; }
    node.replaceChildren(`${plural(count, "clip")} left out: no consent.`);
    if (simulated) node.appendChild(label("simulated", simulated === count ? null : `${num(simulated)} simulated`, { class: "label after" }));
  }

  // ------------------------------------------------------------ requests
  // A failed request becomes an Error with .status (0: no answer at all) and .human: the API's own sentence
  // ("Someone already filmed this. Pick another challenge."), or null. UI.problem() turns it into what people read.
  function httpError(status, data) {
    const human = humanDetail(data && data.detail);
    const err = new Error(human || `HTTP ${status}`);
    err.status = status;
    err.human = human;
    return err;
  }

  // FastAPI's validation errors are a list: "Budget points: input should be less than or equal to 20000."
  function humanDetail(detail) {
    if (typeof detail === "string" && detail.trim()) return detail.trim();
    if (!Array.isArray(detail) || !detail.length) return null;
    const d = detail[0] || {};
    const field = (d.loc || []).filter((x) => x !== "body" && x !== "query" && x !== "path").slice(-1)[0];
    const name = field == null ? "" : String(field).replace(/_/g, " ");
    const msg = String(d.msg || "this value was not accepted").replace(/^Value error, /, "");
    return `${name ? name[0].toUpperCase() + name.slice(1) + ": " : ""}${name ? msg[0].toLowerCase() + msg.slice(1) : msg}.`
      .replace(/\.\.$/, ".");
  }

  // JSON over fetch, for the pages without a fan login (dashboards, Clip Review, the report).
  async function request(method, url, body) {
    let res;
    try {
      res = await fetch(url, { method, headers: Object.assign({ Accept: "application/json" },
        body ? { "Content-Type": "application/json" } : {}), body: body ? JSON.stringify(body) : undefined });
    } catch (_) {
      throw httpError(0, null);
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw httpError(res.status, data);
    return data;
  }

  // One sentence: what happened and what to do, never a status code, an address or an exception's text.
  // `doing` starts it ("Could not load Show Pulse"); the API's own sentence is used as it is.
  // opts.fan: words for a fan on a phone (their signal, not the server).
  function problem(doing, err, opts) {
    const o = opts || {};
    if (err && err.human) {           // the API's own sentence; a bare "Edit not found." also says what to do
      return err.status === 404 && !/[.!?]\s+\S/.test(err.human) ? `${err.human} Reload the page.` : err.human;
    }
    const status = err && typeof err.status === "number" ? err.status : null;
    let rest;
    if (status === 0) {
      rest = o.fan ? "no connection, so check your signal and try again"
        : "the server did not answer, so check that it is still running and try again";
    } else if (status != null && status >= 500) {
      rest = "the server ran into a problem, so try again in a moment";
    } else if (status === 401 || status === 403) {
      rest = "you are not signed in any more, so log in again";
    } else if (status === 404) {
      rest = "the server does not have it, so reload the page";
    } else if (status != null) {
      rest = "the server did not accept it, so reload the page and try again";
    } else {
      rest = "something on this page went wrong, so reload it and try again";
    }
    return `${doing}: ${rest}.`;
  }

  // ------------------------------------------------------------------ QR
  // A QR code made on this computer (qrcode-generator), dark on white so every phone camera reads it.
  let qrCount = 0;
  function qr(url, alt) {
    const box = el("div", { class: "qr-code" });
    if (typeof window.qrcode !== "function") {
      box.appendChild(el("p", { class: "empty", text: "The QR library did not load. Type the address below instead." }));
      return box;
    }
    const q = window.qrcode(0, "M");
    q.addData(url);
    q.make();
    box.innerHTML = q.createSvgTag({ cellSize: 4, margin: 3, scalable: true, alt: { text: alt || `QR code for ${url}`, id: `qr-alt-${++qrCount}` } });
    return box;
  }

  window.UI = { go, icons, el, num, pct, plural, mmss, mmssTenths, clock, hhmm, date, shortDate, bytes, list, label, LABELS,
    checks, leftOut, reduceMotion, request, httpError, humanDetail, problem, qr, numClass };
})();
