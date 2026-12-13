// The printable sponsor report: report.html?sponsor=zentrix. Same numbers and blocks as the Brand role
// (js/brand.js), in the paper colors of tokens.css. Print CSS is at the end of style.css.
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const { date } = window.UI;
  const B = window.Brand, T = window.ChartTheme;

  const get = (url) => window.UI.request("GET", url);

  async function load() {
    const id = new URLSearchParams(location.search).get("sponsor") || "";
    let brand, show, pulse;
    try {
      [brand, show, pulse] = await Promise.all([get("/api/brand"), get("/api/show"), get("/api/pulse")]);
    } catch (err) {
      $("report-title").textContent = "The report could not load.";
      $("report-lead").textContent = window.UI.problem("Could not load the numbers", err);
      return;
    }
    if (id && !brand.sponsors.some((s) => s.id === id)) {
      $("report-title").textContent = "No such sponsor.";
      $("report-lead").textContent = `Use one of ${window.UI.list(brand.sponsors.map((s) => s.id))} in the address.`;
      return;
    }
    const s = B.find(brand, id);
    const title = (show.name.split(" - ")[1] || show.name).replace(/\s*\(demo\)\s*$/i, "");
    document.title = `${s.sponsor} at ${title}, Afterglow sponsor report`;
    $("report-title").textContent = s.sponsor;
    $("report-show").textContent = `${title}, ${show.artist}, ${date(show.start)}. Fictional demo show.`;
    B.headline($("report-lead"), s);
    $("report-songs").replaceChildren(B.songTable(s));
    $("report-zones").replaceChildren(B.zoneTable(s));
    $("report-compare").replaceChildren(B.compareTable(brand, s));
    $("report-clips").replaceChildren(B.topClips(s));
    $("report-places").replaceChildren(B.suggestions(s));

    $("report-method-1").textContent = "Fans film the show and upload their clips. Moment Scan looks at up to 12 frames of each " +
      "clip and notes which sponsor logos are visible, when, how large and where in the frame. Every second in view is " +
      "multiplied by the size of the logo, its position in the frame and the energy of the show at that second. Their sum " +
      "is the raw exposure.";
    $("report-method-2").textContent = "Raw exposure grows with the number of fans who happened to film. The adjusted number " +
      "corrects that: the exposure of each zone and song section is divided by the number of clips filmed there. It is what " +
      `one average clip gave ${s.short} in every zone and moment, added up over the show.`;
    if (typeof window.Chart === "function") {
      T.apply(window.Chart);
      const canvas = document.createElement("canvas");
      canvas.setAttribute("role", "img");
      const cfg = B.timelineConfig(brand, s, { songs: pulse.songs, labels: true });
      canvas.setAttribute("aria-label", cfg.label);
      $("report-chart").replaceChildren(canvas);
      cfg.options.devicePixelRatio = 3;                 // sharp on paper
      new window.Chart(canvas, { ...cfg, plugins: [T.songBands, T.endLabels] });
    } else {
      $("report-chart").replaceChildren(B.timelineTable(brand));
    }
    window.UI.icons();
    document.body.dataset.ready = "1";
  }

  $("print").addEventListener("click", () => window.print());
  window.UI.icons();
  load();
})();
