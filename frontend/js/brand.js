// Brand View blocks shared by the Brand role (dashboard.js) and the printable report (report.js).
// Data: GET /api/brand. The chosen sponsor keeps its own color on its own series and bars; other
// sponsors are gray, and only their show totals are in the tables.
(function () {
  "use strict";

  const { el, num, pct, plural, mmss, list } = window.UI;
  const SOURCES = { synthetic: "synthetic", synthetic_test: "synthetic", ai_generated: "ai-demo" };

  // 192 -> "3 min 12 s"
  function duration(seconds) {
    const s = Math.round(seconds);
    const m = Math.floor(s / 60);
    return (m ? `${m} min${s % 60 ? ` ${s % 60} s` : ""}` : `${s} s`).replace(/ /g, "\u00a0");   // kept on one line
  }

  function find(brand, id) {
    return brand.sponsors.find((s) => s.id === id) || brand.sponsors[0];
  }

  // "Zentrix earned 588 adjusted points, mostly during Low Orbit Love."
  function headline(target, s) {
    if (!s || !s.clips) {
      target.textContent = s ? `${s.short} has not been seen in a clip yet.` : "No sponsor yet.";
      return;
    }
    target.replaceChildren(`${s.short} earned `, el("span", { class: "key", text: `${num(s.adjusted)} adjusted points` }),
      s.best_song ? `, mostly during ${s.best_song}.` : ".");
  }

  function explain(brand, s) {
    return `${brand.note} For ${s.short} that is ${num(s.exposure)} raw and ${num(s.adjusted)} adjusted, over ` +
      `${plural(s.clips, "clip")}.`;
  }

  // ---------------------------------------------------------------- timeline
  function timelineConfig(brand, s, songBands) {
    const T = window.ChartTheme, C = T.colors();
    const bin = brand.timeline_bin_s;
    const points = (x) => x.timeline.map((v, i) => ({ x: i * bin + bin / 2, y: v }));
    const others = brand.sponsors.filter((x) => x.id !== s.id);
    const series = [...others.map((x, i) => ({ label: x.sponsor, endLabel: x.short, data: points(x), cubicInterpolationMode: "monotone",
      borderColor: C.neutral[i === 0 ? 1 : 2], endLabelColor: C.muted, borderWidth: 1.5, pointHitRadius: 8 })),
    { label: s.sponsor, endLabel: s.short, data: points(s), cubicInterpolationMode: "monotone",
      borderColor: s.color, endLabelColor: C.text, borderWidth: 2.5,
      pointHitRadius: 8 }];
    const last = brand.sponsors[0].timeline.length * bin;
    return {
      type: "line",
      label: `Adjusted points per ${bin} seconds of the show for ${s.sponsor}, with the other sponsors in gray`,
      data: { datasets: series },
      options: {
        normalized: true, layout: { padding: { right: 64 } },
        interaction: { mode: "nearest", axis: "x", intersect: false },
        scales: {
          x: T.axisX({ type: "linear", min: 0, max: last, ticks: { color: C.muted, stepSize: 120, maxRotation: 0,
            autoSkipPadding: 14, callback: (v) => mmss(v), font: { family: T.FONT, size: 13 } } }),
          y: T.axisY({ beginAtZero: true }),
        },
        plugins: {
          songBands,
          tooltip: T.tooltip({
            title: (items) => `${mmss(items[0].parsed.x - bin / 2)}–${mmss(items[0].parsed.x + bin / 2)}`,
            label: (item) => `${item.dataset.label}: ${num(item.parsed.y, 1)} adjusted points`,
          }),
        },
      },
    };
  }

  // ------------------------------------------------------------------ tables
  // The adjusted number with a small bar in the sponsor's color (data inside a table cell).
  function barCell(value, max, color) {
    const width = max > 0 ? Math.max(0, Math.round((value / max) * 100)) : 0;
    return el("span", { class: "bar-cell" }, [
      el("span", { class: "bar-track", "aria-hidden": "true" }, [
        el("span", { class: "bar", style: `width:${width}%;background:${color}` })]),
      el("span", { class: "bar-num", text: num(value, 1) })]);
  }

  function table(head, rows, caption) {
    return el("table", { class: "data exposure" }, [
      el("caption", { class: "sr-only", text: caption }),
      el("thead", {}, [el("tr", {}, head.map((h, i) => el("th", { scope: "col", class: i ? "num" : null, text: h })))]),
      el("tbody", {}, rows.map((r) => el("tr", {}, r.map((cell, i) => el(i ? "td" : "th",
        i ? { class: cell instanceof Node ? "r" : window.UI.numClass(cell) } : { scope: "row" },
        [cell instanceof Node ? cell : String(cell)]))))),
    ]);
  }

  // The adjusted number first: on a phone the rest scrolls inside the table's own box.
  const HEAD = ["Adjusted", "Raw", "Seconds on screen", "Clips"];

  function rowsOf(list_, key, color) {
    const max = Math.max(0, ...list_.map((r) => r.adjusted || 0));
    return list_.map((r) => (r.hidden
      ? [r[key], ...Array(4).fill(0).map((_, i) => el("span", { class: "muted", text: i ? "–" : "hidden" }))]
      : [r[key], barCell(r.adjusted, max, color), num(r.exposure, 1), num(r.seconds), num(r.clips)]));
  }

  function songTable(s) {
    return table(["Song", ...HEAD], rowsOf(s.by_song, "song", s.color), `${s.sponsor}: exposure by song`);
  }

  function zoneTable(s) {
    const rows = s.by_zone.slice();
    if (s.hidden_zones) rows.push(Object.assign({}, s.hidden_zones, { zone: "Hidden zones, merged" }));
    return table(["Zone", ...HEAD], rowsOf(rows, "zone", s.color), `${s.sponsor}: exposure by zone`);
  }

  function compareTable(brand, s) {
    const rows = brand.sponsors.slice().sort((a, b) => b.adjusted - a.adjusted).map((x) => [
      el("span", {}, [el("span", { class: "swatch", style: `background:${x.color}`, "aria-hidden": "true" }), ` ${x.sponsor}`]),
      num(x.adjusted), pct(x.adjusted_share), num(x.exposure), num(x.seconds)]);
    return table(["Sponsor", "Adjusted", "Share", "Raw", "Seconds on screen"], rows,
      `${s.sponsor} next to the other sponsors, show totals`);
  }

  function timelineTable(brand) {
    const bin = brand.timeline_bin_s;
    return table(["Show time", ...brand.sponsors.map((s) => s.short)],
      brand.sponsors[0].timeline.map((_, i) => [`${mmss(i * bin)}–${mmss((i + 1) * bin)}`,
        ...brand.sponsors.map((s) => num(s.timeline[i], 1))]), "Adjusted points over the show");
  }

  // --------------------------------------------------------------- top clips
  function topClips(s) {
    if (!s.top_clips.length) {
      return el("p", { class: "empty", text: `No clip with the ${s.short} logo can be shown yet: none of them has a video ` +
        "and a fan who allowed licensing." });
    }
    const few = s.top_clips.length < 3 ? el("p", { class: "hint", text: `Only ${plural(s.top_clips.length, "clip")} with the ` +
      `${s.short} logo ${s.top_clips.length === 1 ? "has" : "have"} a video and a fan who allowed licensing.` }) : null;
    return el("div", {}, [few, el("div", { class: "top-clips" }, s.top_clips.map((c) => el("figure", { class: "top-clip" }, [
      el("div", { class: "media" }, [el("img", { src: c.thumb_url, loading: "eager",
        alt: `Frame of a fan clip with the ${s.sponsor} logo, ${c.song || "outside the setlist"}` })]),
      el("figcaption", {}, [
        el("strong", { text: `${c.song || "Outside the setlist"}${c.section ? ` ${c.section}` : ""}` }),
        el("span", { class: "small", text: `Logo in view for ${num(c.seconds)} s at ${mmss(c.start_s)}, ` +
          `${num(c.exposure, 1)} raw exposure.` }),
        SOURCES[c.source] ? window.UI.label(SOURCES[c.source]) : window.UI.label("upload", "Fan upload"),
      ]),
    ])))]);
  }

  // ------------------------------------------------------------- suggestions
  // linkFor(suggestion) may add a node at the end of a row (the venue plan link).
  function suggestions(s, linkFor) {
    if (!s.suggestions.length) {
      return el("p", { class: "empty", text: s.clips
        ? `${s.short} was in view in every intense moment that a zone filmed well.`
        : `Nothing to estimate from: no clip shows ${s.short} yet.` });
    }
    return el("ol", { class: "rows plain suggestions" }, s.suggestions.map((g) => el("li", {}, [
      el("p", {}, [g.sentence, linkFor ? " " : null, linkFor ? linkFor(g) : null].filter(Boolean))])));
  }

  window.Brand = { duration, find, headline, explain, timelineConfig, songTable, zoneTable, compareTable, timelineTable,
    topClips, suggestions, list };
})();
