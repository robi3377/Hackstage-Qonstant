// Afterglow fan page.
//
// First visit, three screens: the ticket, the Clip Passport (with the leaderboard choice), the first challenge.
// After that, four tabs (at the bottom on a phone, under the roles on a laptop): Film (the upload, the fan's challenge,
// challenges, rewards), Clips (the fan's clips and recap), Leaderboard, You (tonight's program, the ticket, log out).
// A laptop has a fifth one, Join by phone: the QR code of this page (js/app.js).
// Uploads are in js/uploader.js; the leaderboard, the rewards and the recap are in js/fan-more.js.
(function () {
  "use strict";

  const TOKEN_KEY = "afterglow.token";
  const ME_KEY = "afterglow.me";
  const SHOW_KEY = "afterglow.show";
  const RULES_KEY = "afterglow.passportRules";
  const DROP_MS = 5000;
  // Uploading is closed for now: the button stays, and says so when it is tapped. To open it again, return true here.
  // (One browser only, as scripts/capture_screens.py does: localStorage "afterglow.uploads" = "open".)
  const UPLOADS_OPEN = (() => { try { return localStorage.getItem("afterglow.uploads") === "open"; } catch (_) { return false; } })();
  const POLL_MS = 1500;
  const POLL_OFFLINE_MS = 5000;
  const DONE = ["available", "failed", "rejected"];
  const STEPS = [
    ["uploaded", "Uploaded"], ["analyzing", "Analyzing"], ["analyzed", "Analyzed"],
    ["passport_checked", "Passport checked"], ["available", "Available"],
  ];

  const { el, shortDate, plural } = window.UI;
  const $ = (sel, root) => (root || document).querySelector(sel);

  function readJSON(key) {
    try { return JSON.parse(localStorage.getItem(key) || "null"); } catch (_) { return null; }
  }
  function writeJSON(key, value) {
    try {
      if (value == null) localStorage.removeItem(key);
      else localStorage.setItem(key, JSON.stringify(value));
    } catch (_) { /* storage full or disabled */ }
  }

  const state = {
    token: localStorage.getItem(TOKEN_KEY),
    me: null,
    show: readJSON(SHOW_KEY),
    rules: readJSON(RULES_KEY),
    clips: [],
    doneClips: null,            // ids of the clips that were finished at the last look; null before the first one
    points: null,
    challenges: null,           // null until the first answer, so the page never says "none" too early
    firstChallenge: null,       // the challenge on the third onboarding screen, until the fan answers
    useChallenge: null,         // a challenge just taken there: the next clip counts for it
    uploader: null,
    editingPassport: false,
    tab: "film",
    openDetails: new Set(),     // <details> the fan opened stay open when the list is redrawn
    pollTimer: null,
    challengeTimer: null,       // the challenges list refreshes by itself
    polling: false,
  };

  // ---------------------------------------------------------------------- API
  class ApiError extends Error {
    constructor(status, message) { super(message); this.status = status; }
  }

  const FIELD_NAMES = { password: "Password", birth_year: "Birth year", zone: "Zone", ticket_code: "Ticket code",
    display_name: "Display name" };

  function messageFrom(data, status) {
    const d = data && data.detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d) && d.length) {
      return d.map((e) => {
        const field = (e.loc || []).slice(-1)[0];
        return `${FIELD_NAMES[field] || field}: ${String(e.msg || "").replace(/^Value error, /, "")}.`;
      }).join(" ");
    }
    if (status >= 500) return "The server ran into a problem. Try again in a moment.";
    if (status === 404) return "The server does not have that any more. Reload the page.";
    return "The server did not accept that. Reload the page and try again.";
  }

  async function api(method, url, body) {
    let res;
    try {
      res = await fetch(url, {
        method,
        headers: Object.assign({ Accept: "application/json" },
          body ? { "Content-Type": "application/json" } : {},
          state.token ? { Authorization: `Bearer ${state.token}` } : {}),
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch (_) {
      throw new ApiError(0, "No connection. Check your signal and try again.");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new ApiError(res.status, messageFrom(data, res.status));
    return data;
  }

  // --------------------------------------------------------------- formatting
  const inMB = (n) => (n / (1024 * 1024)).toFixed(1);
  function fmtDuration(seconds) {
    const t = Math.round(seconds || 0);
    return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
  }
  // filmed_at comes in show time (+02:00), so the clock time is in the string itself.
  const showClock = (iso) => (iso ? iso.slice(11, 16) : "?");
  const showYear = () => (state.show ? parseInt(state.show.start.slice(0, 4), 10) : 2026);

  const SOURCE_TEXT = {
    file_metadata: "time read from the video file",
    device_clock: "time from your phone's clock",
    upload_time: "upload time (the video had no time in it)",
    simulated: "simulated time",
  };

  // -------------------------------------------------------------------- views
  const VIEWS = ["view-auth", "view-passport", "view-first", "view-home"];
  const STEP_OF = { "view-auth": 1, "view-passport": 2, "view-first": 3 };
  const PANELS = ["film", "clips", "board", "you", "join"];
  const LAPTOP = window.matchMedia("(min-width: 900px)");
  const panels = () => (LAPTOP.matches ? PANELS : PANELS.filter((p) => p !== "join"));
  const OLD_PANELS = { rewards: "film" };          // links from before the rewards moved onto the Film tab

  // A screen change: the new screen starts at the top, and a screen reader starts at its title.
  function showView(id) {
    const step = state.editingPassport ? null : STEP_OF[id];
    if (!$("#" + id).hidden && VIEWS.every((v) => v === id || $("#" + v).hidden)) return;   // already there
    const first = VIEWS.every((v) => $("#" + v).hidden);
    const swap = () => {
      VIEWS.forEach((v) => { $("#" + v).hidden = v !== id; });
      $("#home-tabs").hidden = id !== "view-home";
      document.body.classList.toggle("home", id === "view-home");     // room for the tab bar at the bottom of a phone
      $("#step").hidden = !step;
      $("#step").textContent = step ? `Step ${step} of 3` : "";
      document.body.classList.toggle("onboarding", !!step);
      if (first) return;
      window.scrollTo(0, 0);
      $(id === "view-home" ? `#panel-${state.tab} h1` : `#${id} h1`).focus({ preventScroll: true });
    };
    if (first) swap(); else window.UI.go(swap);
  }

  function showPanel(name, focusTab) {
    const swap = () => PANELS.forEach((p) => {
      const on = p === name, tab = $(`[data-panel="${p}"]`);
      $(`#panel-${p}`).hidden = !on;
      tab.setAttribute("aria-selected", String(on));
      tab.tabIndex = on ? 0 : -1;
    });
    if (state.tab !== name) {
      state.tab = name;
      window.UI.go(() => { swap(); window.scrollTo(0, 0); });
    } else swap();
    if (focusTab) $(`[data-panel="${name}"]`).focus();
    history.replaceState(null, "", name === "film" ? location.pathname : `#${name}`);
    if (state.me) more.show(name);
  }

  function route() {
    if (!state.me) {
      showView("view-auth");
    } else if (!state.me.passport.accepted || state.editingPassport) {
      // Already open (the page just heard back from the server): keep what the fan has picked so far.
      if ($("#view-passport").hidden || !$("#levels input")) renderPassport();
      showView("view-passport");
    } else if (state.firstChallenge) {
      renderFirst();
      showView("view-first");
    } else {
      renderMe();
      renderClips();
      showView("view-home");
      ensureUploader();
      loadClips();
      loadPoints();
      loadChallenges();
      more.show(state.tab);
      more.recap();
    }
    renderBanner();
  }

  function setMe(me) {
    state.me = me;
    writeJSON(ME_KEY, me);
  }

  function signIn(session) {
    state.token = session.token;
    localStorage.setItem(TOKEN_KEY, session.token);
    setMe(session.fan);
    state.editingPassport = false;
    route();
  }

  function forgetFan() {
    clearTimeout(state.pollTimer);
    clearTimeout(state.challengeTimer);
    more.reset();
    Object.assign(state, { token: null, me: null, clips: [], doneClips: null, points: null, challenges: null, firstChallenge: null,
      useChallenge: null, editingPassport: false });
    localStorage.removeItem(TOKEN_KEY);
    writeJSON(ME_KEY, null);
    showPanel("film");
  }

  function sessionExpired() {
    const ticket = state.me && state.me.ticket_code;
    forgetFan();
    setTab("login");
    const form = $("#form-login");
    if (ticket) form.ticket_code.value = ticket;
    $(".form-error", form).textContent = "Your session has ended. Log in again: your uploads will continue.";
    route();
  }

  // Logging out while uploads run asks once, inline: the button becomes "Log out anyway".
  function logout(e) {
    const u = state.uploader;
    const busy = u && u.items.some((i) => !["done", "failed"].includes(i.status));
    const button = e && e.currentTarget;
    if (busy && button && button.dataset.confirm !== "1") {
      button.dataset.confirm = "1";
      button.textContent = "Log out anyway";
      $("#logout-note").textContent = "Uploads are still in progress. They continue the next time you log in with this ticket.";
      return;
    }
    if (button) { delete button.dataset.confirm; button.textContent = "Log out"; }
    $("#logout-note").textContent = "";
    if (u) u.destroy();
    state.uploader = null;
    forgetFan();
    route();
  }

  // --------------------------------------------------------------------- auth
  function setTab(which, animate) {
    const signup = which === "signup";
    const swap = () => {
      $("#tab-signup").setAttribute("aria-selected", String(signup));
      $("#tab-login").setAttribute("aria-selected", String(!signup));
      $("#form-signup").hidden = !signup;
      $("#form-login").hidden = signup;
    };
    if (animate && $("#form-signup").hidden === signup) window.UI.go(swap); else swap();
  }

  function ageGroupFor(birthYear) {
    const age = showYear() - birthYear - 1;      // youngest possible age on show day (same rule as the server)
    if (age < 16) return "under16";
    if (age < 18) return "16to17";
    return "adult";
  }

  function validBirthYear(value) {
    const y = Number(value);
    return Number.isInteger(y) && y >= 1900 && y <= showYear() ? y : null;
  }

  function updateAgeNote() {
    const form = $("#form-signup");
    const year = validBirthYear(form.birth_year.value);
    const note = $("#age-note");
    const group = year ? ageGroupFor(year) : null;
    note.textContent = {
      adult: "You count as 18+. We keep only your age group.",
      "16to17": "You count as 16-17. Your clips are never licensed.",
      under16: "Under 16: a parent must agree. Never licensed.",
    }[group] || "We keep only your age group.";
    $("#parent-box").hidden = group !== "under16";
  }

  function fillZones() {
    if (!state.show) return;
    const select = $("#form-signup").zone;
    if (select.options.length > 1) return;
    state.show.zones.forEach((z) => select.appendChild(el("option", { value: z, text: z })));
  }

  function fillSongs() {
    if (!state.show) return;
    const select = $("#filmed-at");
    if (select.querySelector("#song-times")) return;
    const group = el("optgroup", { id: "song-times", label: "Simulated time" });
    state.show.setlist.forEach((s) => group.appendChild(el("option", {
      value: s.title, text: `${s.title}${s.encore ? " (encore)" : ""}`,
    })));
    select.appendChild(group);
  }

  async function submitBusy(form, fn) {
    const button = form.querySelector("button[type=submit]");
    const error = $(".form-error", form);
    error.replaceChildren();
    button.disabled = true;
    try { await fn(error); } finally { button.disabled = false; }
  }

  function onSignup(e) {
    e.preventDefault();
    const f = e.target;
    submitBusy(f, async (error) => {
      const year = validBirthYear(f.birth_year.value);
      const data = {
        ticket_code: f.ticket_code.value.trim(), password: f.password.value, birth_year: year,
        zone: f.zone.value, parent_confirmed: f.parent_confirmed.checked,
      };
      const problem =
        (!data.ticket_code && "Enter the code printed on your ticket.") ||
        (data.password.length < 8 && "Choose a password of at least 8 characters.") ||
        (!year && `Enter your birth year (1900-${showYear()}).`) ||
        (!data.zone && "Choose the zone you are standing in.") ||
        (ageGroupFor(year) === "under16" && !data.parent_confirmed && "Under 16: a parent or guardian must agree first.");
      if (problem) { error.textContent = problem; return; }
      try {
        signIn(await api("POST", "/api/fanlink/register", data));
      } catch (err) {
        error.textContent = err.message + " ";
        if (err.status === 409) {
          error.appendChild(el("button", { type: "button", class: "link", text: "Log in instead", onclick: () => {
            setTab("login", true);
            $("#form-login").ticket_code.value = data.ticket_code;
            $("#form-login").password.focus();
          } }));
        }
      }
    });
  }

  function onLogin(e) {
    e.preventDefault();
    const f = e.target;
    submitBusy(f, async (error) => {
      const data = { ticket_code: f.ticket_code.value.trim(), password: f.password.value };
      if (!data.ticket_code || !data.password) { error.textContent = "Enter your ticket code and password."; return; }
      try { signIn(await api("POST", "/api/fanlink/login", data)); } catch (err) { error.textContent = err.message; }
    });
  }

  // ----------------------------------------------------------------- passport
  // A large radio row: the whole row is the target.
  function choiceRow(name, value, title, summary, { checked, disabled, note, label, extra } = {}) {
    return el("div", { class: "level" + (disabled ? " disabled" : "") }, [
      el("label", { class: "level-row" }, [
        el("input", { type: "radio", name, value, disabled, checked }),
        el("span", { class: "level-body" }, [
          el("span", { class: "level-title" }, [el("strong", { text: title }),
            label ? window.UI.label(name, label, { class: "label after" }) : null]),
          el("span", { class: "level-summary", text: summary }),
          note ? el("span", { class: "level-note", text: note }) : null,
        ]),
      ]),
      extra || null,
    ]);
  }

  function renderBoardChoice() {
    const { visibility, display_name: name, handle, public_allowed: allowed } = state.me.leaderboard;
    const field = el("label", { class: "field name-field", hidden: visibility !== "public" }, ["Display name",
      el("input", { name: "display_name", maxlength: "20", autocomplete: "off", spellcheck: "false", value: name || "",
        placeholder: "A nickname" }),
      el("span", { class: "hint", text: "2 to 20 characters. Everyone who opens the leaderboard sees it." })]);
    const fieldset = $("#board-choice");
    fieldset.replaceChildren(fieldset.querySelector("legend"),
      choiceRow("visibility", "public", "Public, with my name", "The list shows the display name you type here.", {
        checked: visibility === "public", disabled: !allowed, extra: field,
        note: allowed ? null : "Not available under 16." }),
      choiceRow("visibility", "anonymous", "Anonymous", `The list shows you as ${handle}.`,
        { checked: visibility === "anonymous" }),
      choiceRow("visibility", "hidden", "Hidden", "You are not on the list. Only you see your rank.",
        { checked: visibility === "hidden" }));
    fieldset.onchange = (e) => {
      if (e.target.name !== "visibility") return;
      field.hidden = e.target.value !== "public";
      if (!field.hidden) field.querySelector("input").focus();
    };
  }

  function renderPassport() {
    const me = state.me;
    const fieldset = $("#levels");
    const rulesList = $("#rules");
    const legend = fieldset.querySelector("legend");
    rulesList.replaceChildren();
    $(".form-error", $("#form-passport")).textContent = "";
    renderBoardChoice();
    $("#passport-cancel").hidden = !me.passport.accepted;
    $("#passport-submit").textContent = me.passport.accepted ? "Save my choices" : "Continue";
    if (!state.rules) {
      fieldset.replaceChildren(legend, el("p", { class: "empty", text: "Connect to the internet to load the Clip Passport." }));
      return;
    }
    fieldset.replaceChildren(legend, ...state.rules.levels.map((level) => {
      const allowed = me.passport.allowed_levels.includes(level.id);
      return choiceRow("level", level.id, level.label, level.summary, {
        checked: me.passport.consent_level === level.id, disabled: !allowed,
        label: level.adults_only ? "18 or over only" : null,
        note: allowed ? null : "Not available to you: clips by fans under 18 are never licensed." });
    }));
    state.rules.levels.forEach((level) => rulesList.appendChild(el("li", {}, [el("strong", { text: `${level.label}. ` }),
      level.details.join(" ")])));
    state.rules.rules.forEach((r) => rulesList.appendChild(el("li", { text: r })));
    rulesList.appendChild(el("li", { text: "The leaderboard shows rank, points and number of clips. Your display name exists " +
      "only while you are public: choose Anonymous or Hidden and it is deleted." }));
    if (me.age_group === "under16" && me.parent_consent) {
      rulesList.appendChild(el("li", {}, ["A parent or guardian confirmed for you.",
        window.UI.label("simulated", "Simulated check", { class: "label after" })]));
    }
  }

  function onPassport(e) {
    e.preventDefault();
    const f = e.target;
    submitBusy(f, async (error) => {
      const level = f.elements.level ? f.elements.level.value : "";
      if (!level) { error.textContent = "Choose who may use your clips."; return; }
      const visibility = f.elements.visibility.value;
      const name = f.elements.display_name.value.trim();
      if (visibility === "public" && !name) {
        error.textContent = "Type a display name, or choose Anonymous.";
        f.elements.display_name.focus();
        return;
      }
      const now = state.me.leaderboard;
      const first = !state.me.passport.accepted;
      try {
        if (visibility !== now.visibility || (visibility === "public" && name !== now.display_name)) {
          setMe(await api("PATCH", "/api/me/leaderboard", { visibility, display_name: visibility === "public" ? name : null }));
        }
        setMe(await api("PUT", "/api/me/passport", { consent_level: level }));
        if (first) await pickFirstChallenge();
        state.editingPassport = false;
        route();
      } catch (err) {
        if (err.status === 401) sessionExpired();
        else error.textContent = err.message;
      }
    });
  }

  // --------------------------------------------------------- first challenge
  const inZone = (zone) => (zone === "Stands" ? "the Stands" : zone);
  const momentOf = (c) => (c.song && c.section ? `${c.song}, ${c.section}` : c.title);
  const sponsorLine = (c) => c.sponsor;
  // "chorus 2" -> "second chorus"; "final chorus", "bridge" stay as they are.
  const ORDINAL = { 1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth" };
  function sectionName(section) {
    const m = /^(.*\S)\s+(\d)$/.exec(section || "");
    return m ? `${ORDINAL[m[2]] || m[2]} ${m[1]}` : section;
  }
  // Verb first, exactly what to film: "Film the second chorus of Glass Tide from Back-Left".
  function challengeTitle(c, withZone = true) {
    if (!c.song || !c.section) return c.title;
    return `Film the ${sectionName(c.section)} of ${c.song}${withZone && c.zone ? ` from ${inZone(c.zone)}` : ""}`;
  }

  // The best match for this fan; a gap in their own zone before a sponsored moment. None open: straight to Film.
  async function pickFirstChallenge() {
    try {
      state.challenges = await api("GET", "/api/challenges");
    } catch (err) {
      if (err.status === 401) throw err;
      return;
    }
    const open = state.challenges.filter((c) => c.my_status === "new" && c.status === "active");
    state.firstChallenge = open.find((c) => !c.sponsored) || open[0] || null;
  }

  function renderFirst() {
    const c = state.firstChallenge;
    $("#first-title").textContent = challengeTitle(c, false);
    const when = c.window_s ? `${c.window_label.replace("–", " to ")} into the show` : "any time";
    $("#first-line").textContent = `${c.zone ? `From ${inZone(c.zone)}` : "From any zone"}, ${when}.`;
    $("#first-why").textContent = `${c.sponsored ? "" : "Nobody here has filmed it yet. "}+${c.reward_for_you} points.`;
    $("#first-sponsor").hidden = !c.sponsored;
    $("#first-sponsor").textContent = c.sponsored ? sponsorLine(c) : "";
    $("#first-error").textContent = "";
  }

  async function onFirst(take, button) {
    const c = state.firstChallenge;
    button.disabled = true;
    try {
      if (take) {
        await api("POST", `/api/challenges/${c.id}/accept`);
        state.useChallenge = c.id;                 // the next clip counts as filmed there (simulated time)
      }
      state.firstChallenge = null;
      route();
    } catch (err) {
      if (err.status === 401) sessionExpired();
      else $("#first-error").textContent = err.message;
    } finally {
      button.disabled = false;
    }
  }

  // --------------------------------------------------------------------- home
  // Under the big points number: what is left to earn and when the first points expire.
  function pointsLine() {
    const p = state.points;
    if (!p) return "";
    if (!p.earned_total) return "A steady 10-second chorus earns up to 50.";
    const parts = [p.cap_left ? `${p.cap_left} more to earn` : `All ${p.cap} earned`];
    if (p.next_expiry_at) {
      const all = p.next_expiry_amount === p.balance;
      parts.push(`${all ? "all" : p.next_expiry_amount} expire ${shortDate(p.next_expiry_at)}`);
    }
    return `${parts.join(", ")}.`;
  }

  function renderPoints() {
    const p = state.points;
    $("#points-total").textContent = p ? window.UI.num(p.balance) : "0";
    $("#points-line").textContent = pointsLine();
  }

  function renderMe() {
    const me = state.me, board = me.leaderboard;
    const shown = { public: `Public, as ${board.display_name}`, anonymous: `Anonymous, as ${board.handle}`,
      hidden: "Hidden" }[board.visibility];
    const demo = me.ticket_kind === "demo" || me.is_simulated;
    const rows = [
      ["Ticket", el("span", {}, [el("span", { class: "ticket-code", text: me.ticket_code }),
        demo ? window.UI.label("simulated", null, { class: "label after" }) : null])],
      ["Clip Passport", me.passport.consent_label || "Not chosen"],
      ["Leaderboard", shown],
    ];
    $("#me").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", {}, [v])]));
    renderPoints();
  }

  async function refreshMe() {
    try { setMe(await api("GET", "/api/me")); renderMe(); } catch (_) { /* keep the cached one */ }
  }

  async function loadClips() {
    try {
      state.clips = await api("GET", "/api/me/clips");
      renderClips();
      schedulePoll();
      noticeFinished();
    } catch (err) {
      if (err.status === 401) sessionExpired();
    }
  }

  // A clip finished since the last look: its points, the challenge it completed, the recap and the ranking are new too.
  // Compared with the last look, because a quick analysis is over before the page ever sees it running.
  function noticeFinished() {
    const done = state.clips.filter((c) => DONE.includes(c.status)).map((c) => c.id);
    const news = state.doneClips && done.some((id) => !state.doneClips.has(id));
    state.doneClips = new Set(done);
    if (!news) return;
    refreshMe();
    loadPoints();
    more.show(state.tab);
    more.recap();
    loadChallenges();
    setTimeout(() => { if (state.me) loadChallenges(); }, 2000);   // the server completes a challenge just after the clip
  }

  async function loadPoints() {
    try {
      state.points = await api("GET", "/api/me/points");
      if (state.me) { renderMe(); renderChallenges(); }      // rewards within the cap depend on the balance
    } catch (err) {
      if (err.status === 401) sessionExpired();
    }
  }

  // Live status: while a clip is still on its way to "available", ask the
  // server about it (GET /api/clips/{id}) every POLL_MS.
  function schedulePoll(delay) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
    if (state.polling || !state.token || !state.clips.some((c) => !DONE.includes(c.status))) return;
    state.pollTimer = setTimeout(pollClips, delay == null ? POLL_MS : delay);
  }

  async function pollClips() {
    state.pollTimer = null;
    state.polling = true;
    const token = state.token;
    let changed = false, offline = false, expired = false;
    try {
      await Promise.all(state.clips.filter((c) => !DONE.includes(c.status)).map(async (c) => {
        try {
          const fresh = await api("GET", `/api/clips/${encodeURIComponent(c.id)}`);
          const i = state.clips.findIndex((x) => x.id === c.id);
          if (i < 0 || state.token !== token) return;
          if (JSON.stringify(state.clips[i]) !== JSON.stringify(fresh)) {
            state.clips[i] = fresh;
            changed = true;
          }
        } catch (err) {
          if (err.status === 401) expired = true;
          else if (err.status === 404) { state.clips = state.clips.filter((x) => x.id !== c.id); changed = true; }
          else offline = true;
        }
      }));
    } finally {
      state.polling = false;
    }
    if (state.token !== token) return;               // logged out meanwhile
    if (expired) { sessionExpired(); return; }
    if (changed) { renderClips(); noticeFinished(); }
    schedulePoll(offline ? POLL_OFFLINE_MS : POLL_MS);
  }

  // ------------------------------------------------------------- clip record
  const fmtT = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, "0")}`;
  const pct = (x) => `${Math.round(x * 100)}%`;

  const KIND_TEXT = {
    peak: "Peak", build_up: "Build-up", drop: "Drop", calm: "Calm", crowd_reaction: "Crowd reaction",
    stage_moment: "Stage moment", sponsor_visible: "Sponsor in view",
  };
  const CONFIDENCE_TEXT = {
    high: "time from the video file", medium: "time from your phone",
    low: "upload time", simulated: "simulated time", none: "no filming time",
  };
  const STEP_HINT = {
    uploaded: "Usually ready within a minute.",
    analyzing: "Looking at frames, sound and motion.",
    analyzed: "Checking your Clip Passport.",
    passport_checked: "Adding your points.",
  };

  function sponsorColor(name) {
    const s = state.show && state.show.sponsors.find((x) => x.name === name);
    return s ? s.color : "#a39a94";
  }

  // Keeps a <details> open across redraws of the list.
  function details(key, cls, summary, body) {
    return el("details", {
      class: `${cls} disclosure`, open: state.openDetails.has(key),
      ontoggle: (e) => { if (e.target.open) state.openDetails.add(key); else state.openDetails.delete(key); },
    }, [el("summary", {}, [...summary, el("i", { "data-lucide": "chevron-down" })]), ...body]);
  }

  // Processing steps as words: done ones in plain text, the current one in accent, the rest muted.
  function renderSteps(c) {
    if (c.status === "failed" || c.status === "rejected") {
      return el("p", { class: "status-line clip-error", "data-tone": "error", role: "status" },
        [c.scan_error || "This clip could not be processed.", " No points for this clip."]);
    }
    const at = STEPS.findIndex(([id]) => id === c.status);
    return el("div", { class: "progress" }, [
      el("ol", { class: "steps", "aria-label": `Processing, step ${at + 1} of ${STEPS.length}` }, STEPS.map(([id, label], i) => el("li", {
        class: i < at || c.status === "available" ? "done" : i === at ? "current" : "todo",
        "aria-current": i === at ? "step" : null, text: label,
      }))),
      STEP_HINT[c.status] ? el("p", { class: "hint", role: "status", text: STEP_HINT[c.status] }) : null,
    ]);
  }

  function renderScan(c) {
    const s = c.scan;
    const meta = s._meta;
    const ai = meta.mode === "claude";
    const song = s.likely_song;
    const q = s.quality;
    const rows = [
      ["Stability", q.stability], ["Sharpness", q.sharpness], ["Sound", q.sound], ["Overall", q.overall],
    ];
    const how = ai ? `Claude (${meta.model})` : "Simulated, no AI call";
    return el("section", { class: "scan", "aria-label": c.scan_label }, [
      el("p", { class: "scan-head" }, [
        window.UI.label(ai ? "claude" : "sim-analysis"),
        window.UI.label("ai", meta.ai_label, { class: "label after" }),
        meta.cached ? window.UI.label("cache", "From cache", { class: "label after" }) : null,
      ]),
      meta.mode === "mock_fallback" ? el("p", { class: "scan-note",
        text: `Claude was not available: ${meta.fallback_reason || "unknown"}.` }) : null,
      el("p", { class: "scan-summary", text: s.summary }),
      details(`${c.id}:scan`, "why", [ai ? "Full AI analysis" : "Full simulated analysis"], [
        el("h4", { text: "Song" }),
        el("p", { text: song.title
          ? `${song.title}, ${CONFIDENCE_TEXT[song.confidence] || song.confidence}.`
          : "Outside the setlist." }),
        el("h4", { text: "Key moments" }),
        el("table", { class: "data moments" }, [
          el("caption", { class: "sr-only", text: "Key moments" }),
          el("thead", {}, [el("tr", {}, [el("th", { scope: "col", text: "Time" }), el("th", { scope: "col", text: "Moment" }),
            el("th", { scope: "col", class: "num", text: "Energy" })])]),
          el("tbody", {}, s.key_moments.map((m) => el("tr", {}, [
            el("td", { class: "num t", text: fmtT(m.t_s) }),
            el("td", {}, [m.label, el("span", { class: "label after", text: KIND_TEXT[m.kind] || m.kind })]),
            el("td", { class: "num", text: pct(m.energy) }),
          ]))),
        ]),
        el("h4", { text: "Sponsors in view" }),
        s.sponsors.length ? el("ul", { class: "rows plain" }, s.sponsors.map((sp) => el("li", {}, [
          el("span", { class: "swatch", style: `background:${sponsorColor(sp.sponsor)}`, "aria-hidden": "true" }), " ",
          el("strong", { text: sp.sponsor }),
          `: ${sp.size} (about ${sp.area_pct}% of the frame), ${sp.position.replace("-", " ")}, `,
          sp.time_ranges.map((r) => `${fmtT(r.start_s)}–${fmtT(r.end_s)}`).join(", "),
        ]))) : el("p", { class: "muted", text: "No sponsor logos seen." }),
        el("h4", { text: "Faces" }),
        el("p", { text: s.faces.foreground_faces ? "Faces in the foreground, never identified." : "No faces in the foreground." }),
        el("h4", { text: "Technical quality" }),
        el("dl", { class: "pairs quality" }, rows.flatMap(([k, v]) => [
          el("dt", { text: k }), el("dd", { class: "num", text: pct(v) }),
        ])),
        q.notes ? el("p", { class: "muted", text: q.notes }) : null,
        el("h4", { text: "Best part for an edit" }),
        el("p", { text: `${fmtT(s.cut_suggestion.start_s)}–${fmtT(s.cut_suggestion.end_s)}: ${s.cut_suggestion.reason}` }),
        el("p", { class: "scan-foot", text:
          `${how}, ${meta.frames_analyzed} frames, ${(meta.analysis_ms / 1000).toFixed(1)} s.` }),
      ]),
    ]);
  }

  function clipPoints(c) {
    if (!c.earned) return null;
    return el("p", { class: "clip-points" + (c.earned.startsWith("+") ? "" : " none"), text: `${c.earned}.` });
  }

  function renderPassportResult(c) {
    const p = c.passport;
    if (!p) return null;
    const uses = Object.values(p.uses);
    return el("div", { class: "passport-result" }, [
      el("h4", {}, ["Clip Passport", p.checked_after_scan ? el("span", { class: "label after", text: "Checked after scan" }) : null]),
      el("dl", { class: "pairs uses" }, uses.flatMap((u) => [
        el("dt", { text: u.label }),
        el("dd", { class: u.allowed ? "yes" : "no", text: u.allowed ? "Yes" : "No" }),
      ])),
      ...(p.notes || []).map((n) => el("p", { class: "scan-note", text: n })),
      details(`${c.id}:why`, "why", [`Why? (${p.consent_label}, ${p.age_group_label})`], [
        el("ul", { class: "rows plain" }, uses.map((u) => el("li", {}, [el("strong", { text: `${u.label}: ` }), u.reason]))),
      ]),
    ]);
  }

  function renderClips() {
    const list = $("#clips");
    list.replaceChildren();
    if (!state.clips.length) {
      list.appendChild(el("li", { class: "empty" }, ["No clips yet.",
        el("button", { type: "button", class: "link", text: "Upload a clip", onclick: () => showPanel("film") })]));
      return;
    }
    state.clips.forEach((c) => {
      const tone = c.status === "available" ? "ok" : DONE.includes(c.status) ? "error" : "busy";
      const p = c.points;
      list.appendChild(el("li", { class: "clip", "data-status": c.status }, [
        el("div", { class: "row-head" }, [
          el("h3", { text: c.song || "Outside the setlist" }),
          el("span", { class: "status-word", "data-tone": tone, text: c.status_label || c.status }),
        ]),
        c.status === "available" ? null : renderSteps(c),
        clipPoints(c),
        c.status === "available" ? details(`${c.id}:more`, "clip-more", ["Analysis and permissions"], [
          el("p", { class: "row-meta" }, [
            `${fmtDuration(c.duration_s)}, ${c.zone || "no zone"}, filmed ${showClock(c.filmed_at)}` +
              (c.filmed_at_simulated ? "" : `, ${SOURCE_TEXT[c.filmed_at_source] || "time unknown"}`) +
              (p && p.amount && p.expired ? ", points expired." : "."),
            c.filmed_at_simulated ? el("span", { class: "label after", text: "Simulated time" }) : null,
            c.source && c.source !== "upload" ? el("span", { class: "label after", text: c.source_label }) : null,
          ]),
          c.scan ? renderScan(c) : null,
          renderPassportResult(c),
        ].filter(Boolean)) : null,
      ]));
    });
    window.UI.icons(list);
  }

  // --------------------------------------------------------------- challenges
  // The Challenge Matcher picks a few open challenges for this fan: big moments nobody has filmed from
  // their zone, and sponsored moments. The list refreshes by itself, so a challenge someone else just
  // filmed disappears. The demo show is over, so a challenge's time goes into "When was it filmed?"
  // (simulated).
  const CHALLENGE_REFRESH_MS = 15000;
  const MAX_OPEN = 2;                        // the matcher's cap on challenges taken at once (backend/app/matcher.py)

  async function loadChallenges() {
    clearTimeout(state.challengeTimer);
    try {
      const completed = (list) => list.filter((c) => c.my_status === "completed").length;
      const before = state.challenges;
      state.challenges = await api("GET", "/api/challenges");
      renderChallenges();
      if (before && completed(state.challenges) > completed(before)) {       // it paid points, and the clip's line says so
        loadPoints();
        loadClips();
        more.show(state.tab);
      }
      const chosen = state.useChallenge && state.challenges.find((c) => c.id === state.useChallenge);
      state.useChallenge = null;
      if (chosen) useForNextUpload(chosen);
    } catch (err) {
      if (err.status === 401) { sessionExpired(); return; }
    }
    state.challengeTimer = setTimeout(function refresh() {
      if (!state.token || !state.me) return;
      if (document.hidden || $("#view-home").hidden) { state.challengeTimer = setTimeout(refresh, CHALLENGE_REFRESH_MS); return; }
      loadChallenges();
    }, CHALLENGE_REFRESH_MS);
  }

  function useForNextUpload(c, scroll) {
    if (!c.suggested_filmed_at) return;
    fillChallengeTimes();
    $("#filmed-at").value = `challenge:${c.id}`;
    renderFilmedNote();
    renderChallenges();
    if (scroll) $("#mine-section").scrollIntoView({ block: "nearest", behavior: window.UI.reduceMotion.matches ? "auto" : "smooth" });
  }

  // "Upload for this": the next clip counts for the challenge (its moment, simulated time) and the file picker opens.
  // The tap is a user gesture, so the browser lets the picker open from here.
  function uploadFor(c) {
    if (!UPLOADS_OPEN) { uploadsClosed($("#challenge-status")); return; }
    useForNextUpload(c);
    $("#file-capture").click();
  }

  async function challengeAction(c, button, action) {
    button.disabled = true;
    const note = $("#challenge-status");
    note.textContent = "";
    try {
      await api("POST", `/api/challenges/${c.id}/${action}`);
      await loadChallenges();
      const fresh = (state.challenges || []).find((x) => x.id === c.id);
      if (action === "accept" && fresh) useForNextUpload(fresh, true);
    } catch (err) {
      if (err.status === 401) { sessionExpired(); return; }
      note.dataset.tone = "error";
      note.textContent = err.message;          // shown inline, under the list
      loadChallenges();
    }
  }

  // "Drop" asks once, inline: the button becomes "Drop for good".
  function dropTwoStep(c) {
    return (e) => {
      const button = e.currentTarget;
      if (button.dataset.confirm === "1") { challengeAction(c, button, "dismiss"); return; }
      button.dataset.confirm = "1";
      button.textContent = "Drop for good";
      button.setAttribute("aria-label", `Drop for good: ${challengeTitle(c)}. It will not be offered to you again.`);
    };
  }

  // One row: what to film, then the length and the reward on one line; the sponsor as a small muted name.
  function challengeRow(c, actions, extra) {
    const amount = c.points ? c.points.amount : c.reward_for_you != null ? c.reward_for_you : c.reward_points;
    return el("li", { class: "challenge", "data-mine": c.my_status }, [
      el("div", { class: "challenge-text" }, [
        el("h3", { text: challengeTitle(c) }),
        el("p", { class: "challenge-meta" }, [
          el("span", { class: "tabular", text: c.window_s ? `${Math.round(c.window_s)} s` : "Any time" }),
          el("span", { class: "challenge-points tabular", text: `+${amount} points` }),
        ]),
        c.sponsored ? el("p", { class: "label", text: sponsorLine(c) }) : null,
        ...(extra || []),
      ]),
      actions.length ? el("div", { class: "challenge-act" }, actions) : null,
    ]);
  }

  const SHOWN = 3;

  function renderChallenges() {
    const list = $("#challenges");
    if (!state.me || !state.challenges) return;
    const items = state.challenges;
    const capLeft = state.points ? state.points.cap_left : null;
    const selected = $("#filmed-at").value;
    // The list asks for news every 15 s. Nothing new: leave the rows alone, a finger may be on one.
    const shape = JSON.stringify([items, capLeft, selected, state.me.zone, !!state.allChallenges]);
    if (list.dataset.shape === shape) return;
    list.dataset.shape = shape;

    // Taken: at the top, under "Your challenge", with the way to film it.
    const mine = items.filter((c) => c.my_status === "accepted");
    $("#mine-section").hidden = !mine.length;
    $("#mine-title").textContent = mine.length > 1 ? "Your challenges" : "Your challenge";
    $("#my-challenges").replaceChildren(...mine.map((c) => {
      const label = challengeTitle(c);
      const row = challengeRow(c, [
        el("button", { type: "button", class: "btn btn-secondary", text: "Upload for this", "aria-label": `Upload for this: ${label}`,
          onclick: () => uploadFor(c) }),
        el("button", { type: "button", class: "btn btn-ghost", text: "Drop", "aria-label": `Drop: ${label}`, onclick: dropTwoStep(c) }),
      ], [el("p", { class: "hint", text: c.status === "active" ? "Film at least 4 seconds." : "Someone filmed it first. You can still send yours." })]);
      row.classList.add("mine");
      return row;
    }));

    // Offered: at most 3, then "Show all" for the rest (more offers, done, filmed by others).
    const open = items.filter((c) => c.my_status === "new" && c.status === "active");
    const rest = items.filter((c) => c.my_status !== "accepted" && !open.includes(c));
    const shown = state.allChallenges ? open.concat(rest) : open.slice(0, SHOWN);
    list.replaceChildren(...shown.map((c) => {
      if (open.includes(c)) {
        return challengeRow(c, [el("button", { type: "button", class: "btn btn-secondary", text: "Accept",
          "aria-label": `Accept: ${challengeTitle(c)}`, onclick: (e) => challengeAction(c, e.currentTarget, "accept") })]);
      }
      const done = c.my_status === "completed";
      return challengeRow(c, [el("span", { class: `status-word ${done ? "ok" : "muted"}`, text: done ? "Done" : "Closed" })],
        c.points && !c.points.amount ? [el("p", { class: "hint", text: c.points.note })] : []);
    }));
    if (!open.length) {
      list.prepend(el("li", { class: "empty" }, capLeft === 0 ? [`All ${state.points.cap} points earned.`]
        : ["No new challenges right now.",
          el("button", { type: "button", class: "btn btn-ghost", text: "Check again", onclick: () => loadChallenges() })]));
    }
    const more = $("#challenges-all"), total = open.length + rest.length;
    more.hidden = total <= shown.length && !state.allChallenges;
    more.textContent = state.allChallenges ? "Show fewer" : "Show all";
    more.setAttribute("aria-expanded", String(!!state.allChallenges));
    const taken = mine.filter((c) => c.status === "active").length;
    $("#caps-note").textContent = taken >= MAX_OPEN ? `You can take ${MAX_OPEN} at a time.` : "";
    fillChallengeTimes();
  }

  function fillChallengeTimes() {
    const select = $("#filmed-at");
    const chosen = select.value;
    let group = $("#challenge-times");
    const open = (state.challenges || []).filter((c) => c.my_status === "accepted" && c.suggested_filmed_at);
    if (group) group.remove();
    if (!open.length) {
      if (chosen.startsWith("challenge:")) select.value = "";
      renderFilmedNote();
      return;
    }
    group = el("optgroup", { id: "challenge-times", label: "Your challenge, simulated time" });
    open.forEach((c) => group.appendChild(el("option", { value: `challenge:${c.id}`,
      text: `${momentOf(c)} (${c.window_label})` })));
    select.insertBefore(group, select.children[1] || null);
    select.value = [...select.options].some((o) => o.value === chosen) ? chosen : "";
    renderFilmedNote();
  }

  // What the chosen time means. The demo show is over, so a clip filmed now belongs to no song.
  function renderFilmedNote() {
    const note = $("#filmed-note");
    if ($("#filmed-at").value) {
      note.replaceChildren(window.UI.label("simulated-time"));
      return;
    }
    const start = state.show ? Date.parse(state.show.start) : NaN;
    const on = Date.now() >= start && Date.now() <= start + (state.show ? state.show.duration_s * 1000 : 0);
    note.textContent = on || !state.show ? "" : "The show is over. Pick a moment to test.";
  }

  // ------------------------------------------------------------------ uploads
  function ensureUploader() {
    const owner = state.me.ticket_code;
    if (state.uploader && state.uploader.owner === owner) { state.uploader.pump(); return; }
    if (state.uploader) state.uploader.destroy();
    state.uploader = new window.AfterglowUploader({
      owner,
      getToken: () => state.token,
      onChange: (items) => { renderQueue(items); renderBanner(); },
      onClip: () => {
        loadClips();
        refreshMe();
        setTimeout(() => {              // clear finished rows; the clip is on the Clips tab now
          const u = state.uploader;
          if (!u) return;
          u.items = u.items.filter((i) => i.status !== "done");
          u.emit();
        }, 6000);
      },
      onAuthError: sessionExpired,
    });
    renderQueue([]);
    state.uploader.restore();
  }

  // One row per upload, made once and then updated in place: progress comes in many times a second, and a button that
  // is replaced under a finger never gets the tap.
  const uploadRows = new Map();

  function uploadActions(item) {
    const u = state.uploader;
    const button = (text, fn) => el("button", { type: "button", class: "btn btn-ghost", text, onclick: fn });
    const out = [];
    if (item.status === "failed" && !item.permanent) out.push(button("Retry", () => u.retry(item)));
    if (item.status === "needs-file") out.push(button("Choose it again", () => $("#file-capture").click()));
    if (item.status !== "done") out.push(button(item.status === "failed" ? "Remove" : "Cancel", () => u.remove(item)));
    if (item.status === "uploading") {
      out.push(button("Simulate a signal drop", () => {
        u.simulateDrop(DROP_MS);
        renderBanner();
        setTimeout(renderBanner, DROP_MS + 100);
      }));
    }
    return out;
  }

  function uploadRow(item) {
    const bar = el("span", {});
    const line = el("div", { class: "progress-line", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100",
      "aria-label": `Upload of ${item.name}` }, [bar]);
    const status = el("p", { class: "q-status" });
    const resumed = el("p", { class: "q-note", role: "status" });
    const notSaved = el("p", { class: "q-note", hidden: true, text: "Keep this page open until it's done." });
    const actions = el("div", { class: "cluster actions" });
    const node = el("li", { class: "q-item" }, [el("p", { class: "q-name", text: item.name }), line, status, resumed, notSaved, actions]);
    let shape = "";
    const update = () => {
      const sent = Math.min(item.size, item.received + (item.inflight || 0));
      const pct = item.status === "done" ? 100 : Math.floor((sent / item.size) * 100);
      const last = item.resumes[item.resumes.length - 1];
      status.textContent = item.status === "uploading"
        ? (item.syncing && !item.sentAny ? "Connecting" : `${pct}% - ${inMB(sent)} of ${inMB(item.size)} MB`)
        : item.status === "waiting" ? `${item.message} ${inMB(item.received)} of ${inMB(item.size)} MB saved.`
        : { queued: "Waiting to start", checking: "Checking the video",
          done: "Uploaded. Follow it in Clips." }[item.status] || item.message;
      bar.style.transform = `scaleX(${pct / 100})`;
      line.hidden = !["uploading", "waiting"].includes(item.status);
      line.setAttribute("aria-valuenow", String(pct));
      const text = last && !item.syncing && ["uploading", "checking", "done"].includes(item.status)
        ? `${last.after === "reload" ? "Page reopened" : "Connection back"}, resuming at ${inMB(last.at)} MB` : "";
      if (resumed.textContent !== text) resumed.textContent = text;
      notSaved.hidden = !item.persistFailed || item.status === "done";
      node.dataset.status = item.status;
      const now = `${item.status}|${item.permanent || ""}`;
      if (now !== shape) { shape = now; actions.replaceChildren(...uploadActions(item)); }
    };
    return { node, update };
  }

  function renderQueue(items) {
    const list = $("#queue");
    for (const [key, row] of uploadRows) {
      if (!items.some((i) => i.key === key)) { row.node.remove(); uploadRows.delete(key); }
    }
    items.forEach((item) => {
      if (!uploadRows.has(item.key)) {
        const row = uploadRow(item);
        uploadRows.set(item.key, row);
        list.prepend(row.node);
      }
      uploadRows.get(item.key).update();
    });
  }

  function filmedMeta(file) {
    const choice = $("#filmed-at").value;
    if (choice.startsWith("challenge:")) {
      const c = (state.challenges || []).find((x) => `challenge:${x.id}` === choice);
      if (c && c.suggested_filmed_at) return { filmed_at: c.suggested_filmed_at, filmed_at_source: "simulated" };
    }
    const song = choice && state.show && state.show.setlist.find((s) => s.title === choice);
    if (!song) {
      return { filmed_at: new Date(file.lastModified || Date.now()).toISOString(), filmed_at_source: "device_clock" };
    }
    const span = song.end_s - song.start_s;
    const offset = song.start_s + 15 + Math.floor(Math.random() * Math.max(1, span - 60));
    return { filmed_at: new Date(Date.parse(state.show.start) + offset * 1000).toISOString(), filmed_at_source: "simulated" };
  }

  function uploadsClosed(line) {
    line.dataset.tone = "";
    line.textContent = "Uploads are closed for now.";
    line.scrollIntoView({ block: "nearest", behavior: window.UI.reduceMotion.matches ? "auto" : "smooth" });
  }

  function onFiles(e) {
    const input = e.target;
    addFiles(Array.from(input.files || []));
    input.value = "";                   // lets the same video be picked again
  }

  // Picked or dropped: each video joins the upload queue, shown right under the upload button.
  function addFiles(files) {
    const note = $("#upload-status");
    if (!UPLOADS_OPEN) { uploadsClosed(note); return; }
    note.textContent = "";
    files.forEach((file) => {
      if (file.type && !file.type.startsWith("video/")) {
        note.dataset.tone = "error";
        note.textContent = `${file.name} is not a video.`;
        return;
      }
      state.uploader.add(file, filmedMeta(file));
    });
    if (files.length) $("#queue").scrollIntoView({ block: "nearest", behavior: window.UI.reduceMotion.matches ? "auto" : "smooth" });
  }

  // Drag and drop on the upload button (a laptop); a phone just taps it.
  function bindDrop() {
    const hero = $("#upload-hero");
    let depth = 0;
    const isFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes("Files");
    hero.addEventListener("dragenter", (e) => { if (!isFiles(e)) return; e.preventDefault(); depth++; hero.classList.add("dragging"); });
    hero.addEventListener("dragover", (e) => { if (!isFiles(e)) return; e.preventDefault(); e.dataTransfer.dropEffect = "copy"; });
    hero.addEventListener("dragleave", () => { depth = Math.max(0, depth - 1); if (!depth) hero.classList.remove("dragging"); });
    hero.addEventListener("drop", (e) => {
      if (!isFiles(e)) return;
      e.preventDefault();
      depth = 0;
      hero.classList.remove("dragging");
      if (state.uploader) addFiles(Array.from(e.dataTransfer.files || []));
    });
  }

  // ------------------------------------------------------------------- banner
  function renderBanner() {
    const banner = $("#net-banner");
    if (state.uploader && state.uploader.simulatedDrop) {
      banner.className = "net-banner sim";
      banner.textContent = "Simulated signal drop. Uploads resume in a few seconds.";
      banner.hidden = false;
    } else if (!navigator.onLine) {
      banner.className = "net-banner";
      banner.textContent = "You're offline. Uploads continue when you're back.";
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }
  }

  // --------------------------------------------------------------------- boot
  const more = window.FanMore({ api, state, sessionExpired, loadPoints, changeChoices });

  function changeChoices() {
    state.editingPassport = true;
    route();
  }

  function bind() {
    $("#tab-signup").addEventListener("click", () => setTab("signup", true));
    $("#tab-login").addEventListener("click", () => setTab("login", true));
    $("#form-signup").addEventListener("submit", onSignup);
    $("#form-login").addEventListener("submit", onLogin);
    $("#form-signup").birth_year.addEventListener("input", updateAgeNote);
    $("#fresh-ticket").addEventListener("click", async (e) => {
      const button = e.currentTarget;
      button.disabled = true;
      try {
        const t = await api("POST", "/api/fanlink/demo-ticket");
        $("#form-signup").ticket_code.value = t.ticket_code;
        $("#form-login").ticket_code.value = t.ticket_code;
        $("#fresh-ticket-note").replaceChildren("Yours now. Note it down.",
          window.UI.label("simulated", null, { class: "label after" }));
      } catch (err) {
        $("#fresh-ticket-note").textContent = err.message;
      } finally {
        button.disabled = false;
      }
    });
    $("#form-passport").addEventListener("submit", onPassport);
    $("#passport-cancel").addEventListener("click", () => { state.editingPassport = false; route(); });
    $("#change-passport").addEventListener("click", changeChoices);
    $("#first-take").addEventListener("click", (e) => onFirst(true, e.currentTarget));
    $("#first-skip").addEventListener("click", (e) => onFirst(false, e.currentTarget));
    const tabs = $("#home-tabs");
    tabs.addEventListener("click", (e) => {
      const tab = e.target.closest("[data-panel]");
      if (tab) showPanel(tab.dataset.panel);
    });
    tabs.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      e.preventDefault();
      const list = panels();
      showPanel(list[(list.indexOf(state.tab) + step + list.length) % list.length], true);
    });
    $("#filmed-at").addEventListener("change", () => { renderFilmedNote(); renderChallenges(); });
    $("#challenges-all").addEventListener("click", () => { state.allChallenges = !state.allChallenges; renderChallenges(); });
    $("#logout").addEventListener("click", logout);
    $("#file-capture").addEventListener("change", onFiles);
    $("#file-capture").addEventListener("click", (e) => {       // before the file picker opens
      if (!UPLOADS_OPEN) { e.preventDefault(); uploadsClosed($("#upload-status")); }
    });
    $(".filmed-field").hidden = $("#filmed-note").hidden = !UPLOADS_OPEN;     // only about a clip being uploaded
    bindDrop();
    window.addEventListener("online", () => { renderBanner(); schedulePoll(0); });
    window.addEventListener("offline", renderBanner);
    document.addEventListener("visibilitychange", () => {   // back on the page: pick up clips sent from elsewhere too
      if (!document.hidden && state.token && !$("#view-home").hidden) loadClips();
    });

    let installPrompt = null;
    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      installPrompt = e;
      $("#install-btn").hidden = false;
    });
    $("#install-btn").addEventListener("click", async () => {
      if (!installPrompt) return;
      installPrompt.prompt();
      await installPrompt.userChoice.catch(() => null);
      installPrompt = null;
      $("#install-btn").hidden = true;
    });
  }

  async function boot() {
    bind();
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("sw.js").catch(() => { /* needs HTTPS or localhost */ });
    }
    fillZones();
    fillSongs();
    renderFilmedNote();
    const wanted = OLD_PANELS[location.hash.slice(1)] || location.hash.slice(1);
    state.tab = panels().includes(wanted) ? wanted : "film";
    LAPTOP.addEventListener("change", () => { if (!panels().includes(state.tab)) showPanel("film"); });
    showPanel(state.tab);
    const cached = readJSON(ME_KEY);
    if (state.token && cached && cached.leaderboard) state.me = cached;   // shown at once, even offline or on a weak signal
    route();

    const bootToken = state.token;
    const [show, rules, me] = await Promise.all([
      api("GET", "/api/show").catch(() => null),
      api("GET", "/api/passport/rules").catch(() => null),
      state.token ? api("GET", "/api/me").catch((err) => err) : Promise.resolve(null),
    ]);
    if (show) { state.show = show; writeJSON(SHOW_KEY, show); fillZones(); fillSongs(); renderFilmedNote(); }
    if (rules) {
      state.rules = rules;
      writeJSON(RULES_KEY, rules);
      if (state.me && !$("#view-passport").hidden && !$("#levels input")) renderPassport();
    }
    if (state.token !== bootToken) return;          // the fan logged in or out meanwhile
    if (me instanceof ApiError) {
      if (me.status === 401) { state.token = null; state.me = null; localStorage.removeItem(TOKEN_KEY); writeJSON(ME_KEY, null); }
    } else if (me) {
      setMe(me);
    }
    route();
  }

  boot();
})();
