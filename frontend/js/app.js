// Afterglow fan page, shared part: the show as a concert program, and on a laptop the QR code that opens this page on a phone.
(function () {
  "use strict";

  const { el, mmss } = window.UI;
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
    "November", "December"];

  // "2026-12-10T20:00:00+02:00" -> "10 December 2026 at 20:00" (the venue's own time, whatever the phone's zone).
  function venueTime(iso) {
    const [y, m, d] = iso.slice(0, 10).split("-").map(Number);
    return `${d} ${MONTHS[m - 1]} ${y} at ${iso.slice(11, 16)}`;
  }

  // "Mira Vale - Afterglow Night (demo)" -> "Afterglow Night"
  function showTitle(show) {
    const parts = show.name.split(" - ");
    return (parts[1] || parts[0]).replace(/\s*\(demo\)\s*$/i, "");
  }

  const getJSON = (url) => window.UI.request("GET", url);

  function renderShow(show) {
    const title = document.getElementById("page-title");
    if (title) title.textContent = showTitle(show);
    const line = document.getElementById("show-line");
    if (line) line.textContent = `${show.artist}, ${venueTime(show.start).split(" at ")[0]}.`;

    const root = document.getElementById("show");
    const rows = show.setlist.map((song, i) => el("tr", {}, [
      el("td", { class: "num track", text: String(i + 1) }),
      el("th", { scope: "row" }, [song.title, song.encore ? el("span", { class: "label after", text: "Encore" }) : null]),
      el("td", { class: "r", text: `${mmss(song.start_s)}–${mmss(song.end_s)}` }),
    ]));
    root.replaceChildren(
      el("table", { class: "data program" }, [
        el("caption", { class: "sr-only", text: "Setlist, with show time" }),
        el("thead", {}, [el("tr", {}, [
          el("th", { scope: "col", class: "num", text: "" }), el("th", { scope: "col", text: "Song" }),
          el("th", { scope: "col", class: "r", text: "Show time" })])]),
        el("tbody", {}, rows),
      ]),
    );
  }

  function renderError(where, err) {
    const target = document.getElementById(where);
    target.replaceChildren(el("p", { class: "empty", text: window.UI.problem("Could not load this", err, { fan: true }) }));
  }

  // ------------------------------------------------------------ join by phone
  // Only on a laptop (the code is for the phones in front of it): this page's address on the Wi-Fi (GET /api/connect) as a
  // QR code made on this computer, next to the sign-up and in its own tab. Phones never load the QR library.
  const laptop = window.matchMedia("(min-width: 900px)");
  let joinReady = false;

  function loadScript(src) {
    return new Promise((done) => {
      const s = el("script", { src });
      s.onload = s.onerror = done;                      // without it, UI.qr shows the address to type
      document.head.appendChild(s);
    });
  }

  async function showJoin() {
    if (joinReady || !laptop.matches) return;
    joinReady = true;
    const [info] = await Promise.all([getJSON("/api/connect").catch(() => null), loadScript("vendor/qrcode-generator/qrcode.js")]);
    const url = `${(info && info.base_url) || location.origin}/app/`;
    document.querySelectorAll("[data-join]").forEach((box) => box.replaceChildren(
      el("figure", { class: "qr-big" }, [window.UI.qr(url, "QR code that opens the Afterglow fan page"),
        el("figcaption", { class: "join-url" }, [el("a", { href: url, text: url })])]),
      el("p", { class: "join-how", text: "Scan, then tap “Use a demo ticket”." }),
      el("p", { class: "hint", text: !info || info.lan ? "Same Wi-Fi as this computer." : "Works on this computer only." })));
  }

  laptop.addEventListener("change", showJoin);
  showJoin();

  window.UI.icons();
  getJSON("/api/show").then(renderShow).catch((e) => renderError("show", e));
})();
