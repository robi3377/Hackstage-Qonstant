// Artist Studio with Style DNA (Artist: Style DNA, Make edits): choose between two edits, watch the taste move.
// The dot plot is built once and then only its dots' transform changes (200 ms), so a choice is visible.
// dashboard.js calls Studio.load() and Studio.variants(song); this file announces new edits with the
// "afterglow:edits" event.
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const { el, num, plural } = window.UI;
  const POLL_MS = 2000;
  const state = { dna: null, pair: null, busy: false, timer: null, wasRendering: false, seq: 0 };

  const request = window.UI.request;
  const problem = window.UI.problem;

  function status(text, tone) {
    const line = $("#studio-status");
    line.dataset.tone = tone || "";
    line.textContent = text || "";
  }

  const song = () => $("#pair-song").value;
  const explore = () => Number($("#explore").value) / 100;
  const options = () => ({ blur_crowd: $("#blur-crowd").checked, subtitles: $("#subtitles").checked });

  // -------------------------------------------------------------- dot plot
  // A round mark drawn as SVG: gray for the value before the last choice, coral for the value now.
  function dot(cls) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 12 12");
    const c = document.createElementNS(ns, "circle");
    c.setAttribute("cx", "6"); c.setAttribute("cy", "6"); c.setAttribute("r", cls === "now" ? "6" : "4");
    svg.appendChild(c);
    return el("span", { class: `dna-dot ${cls}` }, [svg]);
  }

  function renderDna() {
    const d = state.dna, list = $("#dna");
    $("#dna-sentence").textContent = d.sentence;
    $("#forget-style").hidden = !d.n_choices;
    $("#dna-count").textContent = d.n_choices ? plural(d.n_choices, "choice") : "No choices yet";
    if (list.children.length !== d.dims.length) {
      list.replaceChildren(...d.dims.map((m) => el("li", { "data-key": m.key }, [
        el("span", { class: "dna-name", text: m.name }),
        el("span", { class: "dna-low", text: m.low }),
        el("span", { class: "dna-axis", "aria-hidden": "true" }, [dot("previous"), dot("now")]),
        el("span", { class: "dna-high", text: m.high }),
      ])));
      void list.offsetWidth;                       // later changes animate, the first paint does not
    }
    d.dims.forEach((m, i) => {
      const li = list.children[i];
      const was = m.previous == null ? m.value : m.previous;
      li.querySelector(".now").style.transform = `translateX(${(m.value * 100).toFixed(1)}%)`;
      li.querySelector(".previous").style.transform = `translateX(${(was * 100).toFixed(1)}%)`;
      li.setAttribute("aria-label", `${m.name}: ${Math.round(m.value * 100)} of 100 from ${m.low} to ${m.high}` +
        (m.previous == null ? "" : `, was ${Math.round(was * 100)}`));
    });
  }

  // ------------------------------------------------------------------ pair
  function player(side, edit) {
    const letter = side.toUpperCase(), f = (edit.style && edit.style.facts) || {};
    const video = el("video", { controls: true, playsinline: true, preload: "metadata", src: `${edit.video_url}#t=0.1`,
      "aria-label": `Edit ${letter} of ${edit.song}` });
    video.addEventListener("play", () => document.querySelectorAll("#pair video").forEach((v) => { if (v !== video) v.pause(); }));
    return el("figure", { class: "pair-side" }, [
      el("div", { class: "media" }, [video]),
      el("figcaption", {}, [el("strong", { text: letter }), ` ${num(edit.duration_s, 0)} s, ${plural(f.shots || edit.segments, "shot")}`,
        window.UI.label("ai-edit", edit.ai_label)]),
      window.UI.checks(edit.safety),
      el("button", { type: "button", class: "btn btn-secondary btn-block", text: `Prefer ${letter}`, onclick: () => choose(side) }),
    ]);
  }

  function renderPair() {
    const box = $("#pair"), p = state.pair, rendering = state.dna && state.dna.rendering.active;
    $("#tie").hidden = !p;
    $("#pair-title").textContent = p ? `${p.a.song}: which edit is closer to you?` : "Which edit is closer to you?";
    if (p) { box.className = "pair"; box.replaceChildren(player("a", p.a), player("b", p.b)); return; }
    box.className = "";
    const where = song() ? ` of ${song()}` : "";
    box.replaceChildren(el("p", { class: "empty" }, rendering
      ? ["The first two edits show up here as soon as they are rendered."]
      : [state.dna && state.dna.ready ? `You have compared every pair${where}. ` : "There are no edits to compare yet. ",
        song() ? el("button", { type: "button", class: "link", text: "Make 3 new variants", onclick: () => variants(song()) })
          : el("button", { type: "button", class: "link", text: "Render variants for every song", onclick: prepare })]));
  }

  async function loadPair() {
    const seq = ++state.seq;
    const data = await request("GET", `/api/studio/pair?explore=${explore()}${song() ? `&song=${encodeURIComponent(song())}` : ""}`);
    if (seq !== state.seq) return;                 // a newer request answered first
    state.pair = data.pair;
    renderPair();
  }

  async function choose(winner) {
    if (state.busy || !state.pair) return;
    state.busy = true;
    const p = state.pair;
    document.querySelectorAll("#pair button, #tie").forEach((b) => { b.disabled = true; });
    try {
      state.dna = await request("POST", "/api/studio/choices", { a: p.a.id, b: p.b.id, winner });
      renderDna();
      status(winner === "tie" ? "Noted: no difference between the two." : `Noted: you prefer ${winner.toUpperCase()}.`, "ok");
      await loadPair();
    } catch (err) {
      status(problem("Could not save that", err), "error");
      document.querySelectorAll("#pair button").forEach((b) => { b.disabled = false; });
    } finally {
      state.busy = false;
      $("#tie").disabled = false;
    }
  }

  // ------------------------------------------------------------- rendering
  function renderProgress() {
    const r = state.dna.rendering;
    $("#prepare").disabled = r.active;
    if (r.active) status(`Rendering edit ${r.done + 1} of ${r.total}${r.song ? `: ${r.song}` : ""}.`);
    else if (state.wasRendering) {
      status(r.error ? `Some edits could not be rendered. ${r.error}` : `${plural(r.total, "edit")} ready.`, r.error ? "error" : "ok");
    }
    state.wasRendering = r.active;
    clearTimeout(state.timer);
    if (r.active) state.timer = setTimeout(poll, POLL_MS);
  }

  async function poll() {
    const before = state.dna.ready;
    try { state.dna = await request("GET", "/api/studio/style"); }
    catch (_) { state.timer = setTimeout(poll, POLL_MS * 2); return; }
    renderProgress();
    if (state.dna.ready !== before) {
      document.dispatchEvent(new CustomEvent("afterglow:edits"));
      if (!state.pair) loadPair().catch(() => {});
    }
  }

  async function start(url, body, waiting) {
    status(waiting);
    try {
      const r = await request("POST", url, body);
      state.dna = await request("GET", "/api/studio/style");
      renderProgress();
      if (r.queued && !r.queued.length) status("Every song with usable clips already has its variants.", "ok");
      if (!state.pair) renderPair();
    } catch (err) {
      status(problem("Could not start the variants", err), "error");
    }
  }

  function variants(title) {
    if ([...$("#pair-song").options].some((o) => o.value === title)) $("#pair-song").value = title;
    state.pair = null;                             // the new variants come first
    renderPair();
    return start("/api/studio/variants", { song: title, explore: explore(), ...options() }, `Planning 3 variants of ${title}.`);
  }
  const prepare = () => start("/api/studio/prepare", options(), "Planning variants for every song.");

  // Blurring is on every time the page opens; switching it off says what that means.
  function optionsNote() {
    $("#options-note").textContent = $("#blur-crowd").checked ? "" : "Crowd faces stay visible.";
  }

  async function writePlan() {
    const box = $("#plan-text"), button = $("#write-plan");
    button.disabled = true;
    box.replaceChildren(el("p", { class: "hint", text: "Writing the plan." }));
    try {
      const title = song() || (state.pair && state.pair.a.song) || $("#pair-song").options[1].value;
      const r = await request("POST", "/api/studio/plan", { song: title });
      box.replaceChildren(el("p", { text: r.text }), el("p", {}, [window.UI.label(r.simulated ? "simulated" : "written-claude", r.label),
        r.reason ? el("span", { class: "label after", text: `Claude was not available: ${r.reason}` }) : null]));
    } catch (err) {
      box.replaceChildren(el("p", { class: "status-line", "data-tone": "error", text: problem("Could not write the plan", err) }));
    } finally {
      button.disabled = false;
    }
  }

  // Two steps, inline: the first click asks, the second forgets. The edits stay.
  async function forget(e) {
    const button = e.currentTarget;
    if (button.dataset.armed !== "1") {
      button.dataset.armed = "1";
      button.textContent = `Forget all ${plural(state.dna.n_choices, "choice")}`;
      return;
    }
    button.dataset.armed = "";
    button.textContent = "Forget these choices";
    try {
      state.dna = await request("POST", "/api/studio/style/reset");
      renderDna();
      status("The style starts from zero. The edits are still here.", "ok");
      await loadPair();
    } catch (err) {
      status(problem("Could not forget them", err), "error");
    }
  }

  // ------------------------------------------------------------------ boot
  async function load() {
    try {
      state.dna = await request("GET", "/api/studio/style");
      renderDna();
      renderProgress();
      await loadPair();
    } catch (err) {
      $("#pair").replaceChildren(el("p", { class: "empty" }, [`${problem("Could not load the edits to compare", err)} `,
        el("button", { type: "button", class: "link", text: "Try again", onclick: load })]));
    }
  }

  function setSongs(titles) {
    const select = $("#pair-song"), chosen = select.value;
    if (select.options.length === titles.length + 1) return;
    select.replaceChildren(el("option", { value: "", text: "Any song" }), ...titles.map((t) => el("option", { value: t, text: t })));
    select.value = titles.includes(chosen) ? chosen : "";
  }

  $("#pair-song").addEventListener("change", () => loadPair().catch((e) => status(problem("Could not load a pair", e), "error")));
  $("#explore").addEventListener("change", () => loadPair().catch((e) => status(problem("Could not load a pair", e), "error")));
  $("#tie").addEventListener("click", () => choose("tie"));
  $("#blur-crowd").addEventListener("change", optionsNote);
  $("#prepare").addEventListener("click", prepare);
  $("#write-plan").addEventListener("click", writePlan);
  $("#forget-style").addEventListener("click", forget);

  window.Studio = { load, variants, setSongs };
})();
