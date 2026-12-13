// Afterglow fan page, the other blocks: the leaderboard tab, the rewards store (simulated, on the Film tab) and the
// fan's own recap (Clips tab). js/fan.js creates it once with what it needs: window.FanMore({ api, state, ... }).
(function () {
  "use strict";

  const { el, num, plural, label, icons, checks } = window.UI;
  const RECAP_POLL_MS = 1500;

  window.FanMore = function FanMore({ api, state, sessionExpired, loadPoints, changeChoices }) {
    const $ = (sel) => document.querySelector(sel);
    let recapTimer = null;
    let shownRecap = "";                    // what the recap block shows now, so a playing video is never replaced

    // Every answer belongs to the fan who asked: after a log out it is dropped.
    async function load(method, url) {
      const token = state.token;
      try {
        const data = await api(method, url);
        return token === state.token ? data : null;
      } catch (err) {
        if (err.status === 401 && token === state.token) { sessionExpired(); return null; }
        throw err;
      }
    }

    // ------------------------------------------------------------ leaderboard
    function boardRow(r, own) {
      return el("tr", { class: own ? "you" : null, "aria-current": own ? "true" : null }, [
        el("td", { class: "num rank", text: r.rank == null ? "–" : String(r.rank) }),
        el("th", { scope: "row" }, [r.name, r.simulated ? label("simulated", null, { class: "label after" }) : null,
          own ? el("span", { class: "label after", text: "You" }) : null]),
        el("td", { class: "num", text: num(r.points) }),
        el("td", { class: "num", text: num(r.clips) }),
      ]);
    }

    function boardTable(caption, rows) {
      return el("table", { class: "data leaderboard" }, [
        el("caption", { class: "sr-only", text: caption }),
        el("thead", {}, [el("tr", {}, [
          el("th", { scope: "col", class: "num", text: "Rank" }), el("th", { scope: "col", text: "Name" }),
          el("th", { scope: "col", class: "num", text: "Points" }), el("th", { scope: "col", class: "num", text: "Clips" })])]),
        el("tbody", {}, rows),
      ]);
    }

    function boardSentence(b) {
      const me = b.me;
      if (me.rank == null) return `You are not ranked yet. Your first clip ${me.only_you_see_this ? "gives you a rank" : "puts you on the list"}.`;
      if (me.only_you_see_this) return `You are number ${me.rank}. Only you see this.`;
      return `You are number ${me.rank} of ${b.total}, as ${me.name}.`;
    }

    async function board() {
      let b;
      try { b = await load("GET", "/api/leaderboard"); } catch (err) {
        if (!$("#board").children.length) $("#board-line").textContent = err.message;
        return;
      }
      if (!b || !b.me) return;
      $("#board-line").textContent = boardSentence(b);
      const inTop = b.rows.some((r) => r.you);
      const rows = b.rows.map((r) => boardRow(r, r.you));
      $("#board").replaceChildren(b.rows.length ? boardTable("The fans with the most points", rows)
        : el("p", { class: "empty", text: "Nobody has points yet. The first clip takes number 1." }));
      // Not in the top 20, or hidden: the fan's own row stands alone under the list.
      const own = !inTop && b.me.rank != null ? [
        el("p", { class: "hint", text: b.me.only_you_see_this ? "Your row. Only you see it." : "Your row, further down." }),
        boardTable("Your own row", [boardRow(b.me, true)]),
      ] : [];
      const setting = { public: "Everyone sees your display name.", anonymous: "Nobody sees your name.",
        hidden: "You are not on the list." }[b.me.visibility];
      $("#board-me").replaceChildren(...own,
        el("p", { class: "hint", text: setting }),
        el("button", { type: "button", class: "btn btn-secondary", text: "Change how I appear", onclick: changeChoices }));
    }

    // ---------------------------------------------------------------- rewards
    // "Redeem" asks once, inline: the button becomes "Spend 80 points".
    function getTwoStep(item) {
      return async (e) => {
        const button = e.currentTarget, status = $("#rewards-status");
        if (button.dataset.confirm !== "1") {
          button.dataset.confirm = "1";
          button.textContent = `Spend ${item.price} points`;
          button.setAttribute("aria-label", `Spend ${item.price} points on ${item.name}`);
          return;
        }
        button.disabled = true;
        try {
          const store = await load("POST", `/api/rewards/${item.id}/claim`);
          if (!store) return;
          status.dataset.tone = "ok";
          status.textContent = `${item.name} is yours.`;
          renderStore(store);
          await loadPoints();
        } catch (err) {
          status.dataset.tone = "error";
          status.textContent = err.message;
          rewards();
        }
      };
    }

    // Plain rows: the reward, its cost, "Redeem". The ones the fan cannot afford yet are muted.
    function renderStore(store) {
      $("#rewards").replaceChildren(...store.items.map((item) => {
        const short = !item.claimed_at && item.short_by > 0;
        return el("li", { class: "reward-row" + (short ? " short" : "") }, [
          el("span", { class: "reward-name", text: item.name }),
          el("span", { class: "reward-cost tabular", text: `${num(item.price)} points` }),
          item.claimed_at ? el("span", { class: "status-word ok reward-act", text: "Yours" })
            : el("button", { type: "button", class: "btn btn-secondary btn-sm reward-act", text: "Redeem", disabled: short,
              "aria-label": short ? `${item.name}: ${plural(item.short_by, "point")} short` : `Redeem ${item.name}`,
              onclick: getTwoStep(item) }),
        ]);
      }));
    }

    async function rewards() {
      try {
        const store = await load("GET", "/api/rewards");
        if (!store) return;
        renderStore(store);
      } catch (err) {
        if (!$("#rewards").children.length) {
          $("#rewards").replaceChildren(el("li", { class: "empty", text: err.message }));
        }
      }
    }

    // ------------------------------------------------------------------ recap
    function renderRecap(h) {
      const box = $("#recap"), r = h.recap;
      const shape = r ? `${r.id}|${r.status}|${r.new_clips}|${h.usable_clips}` : `none|${h.usable_clips}`;
      if (shape === shownRecap) return;
      const sameVideo = r && r.status === "ready" && shownRecap.startsWith(`${r.id}|ready`);
      shownRecap = shape;
      const make = (text) => el("button", { type: "button", class: "btn btn-secondary", text, onclick: makeRecap });
      const from = h.usable_clips === 1 ? "your clip" : `your ${h.usable_clips} clips`;

      if (!h.usable_clips && !r) {
        box.replaceChildren(el("p", { class: "empty", text: "Made from your own clips. Film one first." }));
        return;
      }
      if (!r) {
        const length = h.footage_s >= 15 ? "15 to 20 seconds" : `About ${Math.round(h.footage_s)} seconds`;
        box.replaceChildren(el("p", { class: "small", text: `${length} from ${from}. Only you see it.` }),
          make("Make my recap"));
        return;
      }
      if (r.status === "rendering") {
        box.replaceChildren(el("p", { class: "status-line", role: "status", text: `Making it from ${from}.` }));
        return;
      }
      if (r.status === "failed") {
        box.replaceChildren(el("p", { class: "status-line", "data-tone": "error", text: r.error || "The recap could not be made." }),
          make("Try again"));
        return;
      }
      const again = r.new_clips ? ` ${plural(r.new_clips, "new clip")} since.` : "";
      const line = el("p", { class: "small recap-line",
        text: `${Math.round(r.duration_s)} s from ${plural(r.clips, "clip")}. Only you see it.${again}` });
      if (sameVideo) { box.querySelector(".recap-line").replaceWith(line); return; }
      box.replaceChildren(
        el("div", { class: "media" }, [el("video", { src: r.video_url, controls: true, playsinline: true, preload: "metadata",
          "aria-label": "Your recap" })]),
        el("div", { class: "recap-info" }, [label("ai", r.ai_label), line, r.safety ? checks(r.safety, ["Subtitles"]) : null,
          el("div", { class: "cluster actions" }, [
            el("a", { class: "btn btn-secondary", href: r.video_url, download: "afterglow-recap.mp4", text: "Save the video" }),
            el("button", { type: "button", class: "btn btn-ghost", text: "Make it again", onclick: makeRecap })])]));
      icons(box);
    }

    async function recap() {
      clearTimeout(recapTimer);
      let h;
      try { h = await load("GET", "/api/me/highlight"); } catch (_) { h = undefined; }   // offline: ask again later
      if (h === null) return;
      if (h) renderRecap(h);
      if (h ? h.recap && h.recap.status === "rendering" : shownRecap.includes("|rendering|")) {
        recapTimer = setTimeout(recap, RECAP_POLL_MS);
      }
    }

    async function makeRecap(e) {
      const button = e.currentTarget;
      button.disabled = true;
      try {
        const h = await load("POST", "/api/me/highlight");
        if (!h) return;
        renderRecap(h);
        recap();
      } catch (err) {
        button.disabled = false;
        const old = $("#recap .form-error");
        if (old) old.remove();
        button.after(el("p", { class: "form-error", role: "alert", text: err.message }));
      }
    }

    // ------------------------------------------------------------------------
    return {
      recap,
      show(tab) {
        if (tab === "board") board();
        if (tab === "film") rewards();
      },
      reset() {                             // another fan may log in on this phone
        clearTimeout(recapTimer);
        shownRecap = "";
        ["#recap", "#board", "#board-me", "#rewards"].forEach((id) => $(id).replaceChildren());
        $("#rewards-status").textContent = "";
        $("#board-line").textContent = "Loading the leaderboard.";
      },
    };
  };
})();
