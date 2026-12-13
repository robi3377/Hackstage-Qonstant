// Clip Review: one vertical clip at a time; swipe right (or Like) to keep it, left (or No) to skip it.
// Every decision goes to the server at once; the queue is re-ranked by what the artist just taught it.
// After a "No", a sheet asks why (one tap, never blocking: the next swipe closes it and keeps what was picked).
// Swipe: native Pointer Events; fly-out and spring-back with Motion springs (critically damped, no bounce).
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const { el, plural } = window.UI;
  const REASONS = ["Shaky", "Too dark", "Bad sound", "Stage blocked", "Wrong moment", "Not our look"];
  const MAX_ROT = 8;               // degrees, at the most
  const SHOWN = 3;                 // the clip on screen plus the next 2, preloaded
  const NOTE_MAX = 140;

  const state = { cards: [], els: new Map(), reviewed: 0, total: 0, busy: false, muted: true,
    sheet: null, canUndo: false, loaded: false };

  // ------------------------------------------------------------------ helpers
  const request = window.UI.request;
  const problem = window.UI.problem;

  function status(text, tone) {
    const line = $("#review-status");
    line.dataset.tone = tone || "";
    line.textContent = text || "";
  }

  // A critically damped spring from 0 to 1 (no overshoot), driving onUpdate; instant with reduced motion.
  function spring(onUpdate, opts) {
    const o = Object.assign({ stiffness: 320, damping: 36, velocity: 0 }, opts || {});
    if (!window.Motion || window.UI.reduceMotion.matches) { onUpdate(1); return Promise.resolve(); }
    return new Promise((resolve) => {
      window.Motion.animate(0, 1, { type: "spring", stiffness: o.stiffness, damping: o.damping, velocity: o.velocity,
        restDelta: 0.001, onUpdate, onComplete: resolve });
    });
  }

  // ------------------------------------------------------------------- cards
  function dataLine(c) {
    return [c.song || "Outside the setlist", c.zone || "no zone", c.filmed_clock].filter(Boolean).join(" - ");
  }

  function makeCard(c) {
    const video = el("video", { muted: true, loop: true, playsinline: true, preload: "auto", src: c.video_url,
      "aria-label": `Clip: ${dataLine(c)}` });
    video.muted = true;
    const sound = el("span", { class: "label sound", text: "Tap for sound" });
    const card = el("article", { class: "review-card", "data-clip": c.clip_id }, [
      el("div", { class: "media" }, [video]),
      el("span", { class: "verdict verdict-like", "aria-hidden": "true", text: "Like" }),
      el("span", { class: "verdict verdict-nope", "aria-hidden": "true", text: "No" }),
      el("div", { class: "card-data" }, [
        el("p", { class: "card-line", text: dataLine(c) }),
        el("p", { class: "card-labels" }, [
          c.source_label ? window.UI.label("ai-demo", c.source_label) : null,
          c.pick === "explore" ? window.UI.label("explore", "Picked to learn your taste", { class: "label after" }) : null,
          sound,
        ]),
      ]),
    ]);
    attachDrag(card);
    return card;
  }

  function cardEl(c) {
    let node = state.els.get(c.clip_id);
    if (!node) { node = makeCard(c); state.els.set(c.clip_id, node); }
    return node;
  }

  function setTransform(card, x, y, rot) {
    card.style.transform = `translate3d(${x}px, ${y}px, 0) rotate(${rot}deg)`;
  }

  function showVerdict(card, dx) {
    const w = card.offsetWidth || 1;
    const amount = Math.min(1, Math.abs(dx) / (w / 3));
    card.querySelector(".verdict-like").style.opacity = dx > 0 ? amount : 0;
    card.querySelector(".verdict-nope").style.opacity = dx < 0 ? amount : 0;
  }

  function renderDeck() {
    const deck = $("#deck");
    const shown = state.cards.slice(0, SHOWN);
    const keep = new Set(shown.map((c) => c.clip_id));
    state.els.forEach((node, id) => { if (!keep.has(id)) { const v = node.querySelector("video"); v.pause(); v.removeAttribute("src"); v.load(); node.remove(); state.els.delete(id); } });
    if (!shown.length) {
      deck.replaceChildren(empty());
      $("#actions").hidden = true;
      return;
    }
    $("#actions").hidden = false;
    shown.forEach((c, i) => {
      const node = cardEl(c);
      node.dataset.pos = String(i);
      node.style.zIndex = String(SHOWN - i);
      if (node.parentNode !== deck) deck.appendChild(node);
      const video = node.querySelector("video");
      if (i === 0) {
        node.setAttribute("aria-hidden", "false");
        video.muted = state.muted;
        node.querySelector(".sound").textContent = state.muted ? "Tap for sound" : "Sound on";
        video.play().catch(() => {});
      } else {
        node.setAttribute("aria-hidden", "true");
        video.pause();
      }
    });
    Array.from(deck.children).forEach((n) => { if (!n.classList.contains("review-card")) n.remove(); });
  }

  function empty() {
    const text = state.total
      ? `You have reviewed all ${plural(state.total, "clip")}. New ones appear here when fans allow artist use.`
      : "No clips to review yet: no fan has allowed artist use for a clip with video.";
    return el("p", { class: "empty deck-empty" }, [text, " ",
      el("a", { class: "link", href: "dashboard.html#artist", text: "Back to Artist Studio" })]);
  }

  function renderHead(data) {
    if (data) {
      state.reviewed = data.reviewed;
      state.total = data.total;
      if (data.sentence) $("#taste").textContent = data.sentence;
      if (data.left_out) window.UI.leftOut($("#left-out"), data.left_out.count, data.left_out.simulated);
      state.canUndo = data.can_undo != null ? data.can_undo : state.canUndo;
    }
    $("#progress").textContent = state.total ? `${state.reviewed} of ${plural(state.total, "clip")} reviewed` : "No clips yet";
    $("#undo").disabled = !state.canUndo || state.busy;
    $("#like").disabled = $("#nope").disabled = state.busy || !state.cards.length;
  }

  // ------------------------------------------------------------------- queue
  async function refill(keepTop) {
    const data = await request("GET", `/api/artist/review/queue?n=${SHOWN + 3}`);
    const top = keepTop && state.cards[0];
    state.cards = top ? [top, ...data.cards.filter((c) => c.clip_id !== top.clip_id)] : data.cards;
    renderHead(data);
    renderDeck();
    return data;
  }

  // -------------------------------------------------------------- decisions
  async function decide(decision, from) {
    if (state.busy || !state.cards.length) return;
    const c = state.cards[0];
    const card = cardEl(c);
    state.busy = true;
    renderHead();
    status("");
    await closeSheet(true);                        // the next decision closes the sheet and keeps what was picked
    const sign = decision === "like" ? 1 : -1;
    const w = card.offsetWidth || 360;
    const start = from || { x: 0, y: 0, rot: 0 };
    const end = { x: sign * (w + 120), y: start.y + 40, rot: sign * MAX_ROT };
    card.classList.remove("dragging");
    const fly = spring((t) => {
      setTransform(card, start.x + (end.x - start.x) * t, start.y + (end.y - start.y) * t, start.rot + (end.rot - start.rot) * t);
      showVerdict(card, start.x + (end.x - start.x) * t);
      card.style.opacity = String(1 - Math.max(0, (t - 0.6) / 0.4));
    }, { stiffness: 260, damping: 32, velocity: from && from.v ? Math.min(6, Math.abs(from.v) / w) : 0 });
    // Show the next clip at once; the server call runs while the card flies.
    const call = request("POST", "/api/artist/review", { clip_id: c.clip_id, decision });
    try {
      const res = await call;
      await fly;
      state.cards.shift();
      state.reviewed += 1;
      state.canUndo = true;
      $("#taste").textContent = res.sentence;
      renderDeck();
      renderHead();
      if (decision === "nope") openSheet(c);
      state.busy = false;
      renderHead();
      refill(true).catch(() => {});
    } catch (err) {
      await fly;
      state.busy = false;
      await springBack(card, end);
      card.style.opacity = "1";
      status(problem("Could not save that", err), "error");
      if (err.status === 409 || err.status === 404) refill(false).catch(() => {});
      renderHead();
    }
  }

  function springBack(card, from) {
    return spring((t) => {
      const k = 1 - t;
      setTransform(card, from.x * k, from.y * k, from.rot * k);
      showVerdict(card, from.x * k);
    }, { stiffness: 420, damping: 41 }).then(() => { card.style.transform = ""; showVerdict(card, 0); });
  }

  async function undo() {
    if (state.busy || !state.canUndo) return;
    state.busy = true;
    renderHead();
    await closeSheet(true);
    try {
      const res = await request("POST", "/api/artist/review/undo");
      const back = res.undone;
      const data = await request("GET", `/api/artist/review/queue?n=${SHOWN + 3}`);
      const again = data.cards.find((c) => c.clip_id === back.clip_id);
      state.cards = again ? [again, ...data.cards.filter((c) => c !== again)] : data.cards;
      const old = state.els.get(back.clip_id);
      if (old) { old.style.transform = ""; old.style.opacity = "1"; showVerdict(old, 0); }
      renderHead(data);
      renderDeck();
      status(back.simulated ? "Undid a simulated decision." : `Undid the "${back.decision === "like" ? "Like" : "No"}".`, "ok");
    } catch (err) {
      status(problem("Could not undo it", err), "error");
    } finally {
      state.busy = false;
      renderHead();
    }
  }

  // ------------------------------------------------------------------ sheet
  function openSheet(c) {
    state.sheet = { clip: c, reasons: new Set() };
    $("#reasons").replaceChildren(...REASONS.map((r) => el("button", { type: "button", class: "btn btn-secondary btn-sm",
      "aria-pressed": "false", text: r, onclick: (e) => {
        const on = !state.sheet.reasons.has(r);
        if (on) state.sheet.reasons.add(r); else state.sheet.reasons.delete(r);
        e.currentTarget.setAttribute("aria-pressed", String(on));
      } })));
    $("#note").value = "";
    $("#note-count").textContent = `0 of ${NOTE_MAX}`;
    $("#sheet-title").textContent = `Why not? ${c.song || "This clip"}, ${c.zone || ""}`.replace(/, $/, "");
    const sheet = $("#sheet");
    sheet.hidden = false;
    sheet.classList.remove("open");
    void sheet.offsetWidth;                         // start the slide from below
    sheet.classList.add("open");
  }

  // Save what was picked (if anything) and close. Returns once the server has it, so the order is kept.
  async function closeSheet(keep) {
    const s = state.sheet;
    if (!s) return;
    state.sheet = null;
    const sheet = $("#sheet");
    sheet.classList.remove("open");
    sheet.hidden = true;
    const note = $("#note").value.trim().slice(0, NOTE_MAX);
    if (!keep || (!s.reasons.size && !note)) return;
    try {
      const res = await request("POST", "/api/artist/review", { clip_id: s.clip.clip_id, decision: "nope",
        reasons: Array.from(s.reasons), note: note || null });
      $("#taste").textContent = res.sentence;
      status(s.reasons.size ? `Saved: ${window.UI.list(Array.from(s.reasons).map((r) => r.toLowerCase()))}.` : "Saved the note.", "ok");
    } catch (err) {
      status(problem("Could not save the reasons", err), "error");
    }
  }

  // ------------------------------------------------------------------ swipe
  function attachDrag(card) {
    let start = null;
    card.addEventListener("pointerdown", (e) => {
      if (state.busy || e.button !== 0 || card.dataset.pos !== "0") return;
      start = { x: e.clientX, y: e.clientY, t: performance.now(), dx: 0, dy: 0, moved: false, id: e.pointerId };
      card.setPointerCapture(e.pointerId);
    });
    card.addEventListener("pointermove", (e) => {
      if (!start || e.pointerId !== start.id) return;
      start.dx = e.clientX - start.x;
      start.dy = e.clientY - start.y;
      if (!start.moved && Math.abs(start.dx) < 6) return;
      if (!start.moved) { start.moved = true; card.classList.add("dragging"); }
      const w = card.offsetWidth || 1;
      const rot = Math.max(-MAX_ROT, Math.min(MAX_ROT, (start.dx / (w / 2)) * MAX_ROT));
      setTransform(card, start.dx, start.dy * 0.15, rot);
      showVerdict(card, start.dx);
    });
    const end = (e, cancelled) => {
      if (!start || e.pointerId !== start.id) return;
      const s = start;
      start = null;
      card.classList.remove("dragging");
      if (!s.moved) {
        if (!cancelled) toggleSound(card);
        return;
      }
      const w = card.offsetWidth || 1;
      const rot = Math.max(-MAX_ROT, Math.min(MAX_ROT, (s.dx / (w / 2)) * MAX_ROT));
      const v = s.dx / Math.max(1, performance.now() - s.t) * 1000;          // px per second
      if (!cancelled && Math.abs(s.dx) > w / 3) {
        decide(s.dx > 0 ? "like" : "nope", { x: s.dx, y: s.dy * 0.15, rot, v });
      } else {
        springBack(card, { x: s.dx, y: s.dy * 0.15, rot });
      }
    };
    card.addEventListener("pointerup", (e) => end(e, false));
    card.addEventListener("pointercancel", (e) => end(e, true));
  }

  function toggleSound(card) {
    const video = card.querySelector("video");
    state.muted = !state.muted;
    video.muted = state.muted;
    if (!state.muted) video.play().catch(() => {});
    card.querySelector(".sound").textContent = state.muted ? "Tap for sound" : "Sound on";
  }

  // --------------------------------------------------------------------- boot
  function boot() {
    window.UI.icons();
    $("#like").addEventListener("click", () => decide("like"));
    $("#nope").addEventListener("click", () => decide("nope"));
    $("#undo").addEventListener("click", undo);
    $("#sheet-save").addEventListener("click", () => closeSheet(true));
    $("#sheet-skip").addEventListener("click", () => closeSheet(false));
    $("#note").addEventListener("input", (e) => { $("#note-count").textContent = `${e.target.value.length} of ${NOTE_MAX}`; });
    $("#note").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); closeSheet(true); } });
    document.addEventListener("keydown", (e) => {
      if (e.altKey || e.ctrlKey || e.metaKey) return;
      if (e.key === "Escape" && state.sheet) { closeSheet(false); return; }
      const typing = e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement;
      if (typing) return;
      if (e.key === "ArrowRight") { e.preventDefault(); decide("like"); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); decide("nope"); }
      else if (e.key === "z" || e.key === "Z") { e.preventDefault(); undo(); }
    });
    refill(false)
      .then(() => { state.loaded = true; })
      .catch((err) => {
        $("#deck").replaceChildren(el("p", { class: "empty" }, [`${problem("Could not load the clips", err)} `,
          el("button", { type: "button", class: "link", text: "Try again", onclick: () => location.reload() })]));
        $("#progress").textContent = "Not loaded";
      });
  }

  boot();
})();
