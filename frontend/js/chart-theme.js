// One Chart.js theme for every Afterglow chart (see "## Design" in CLAUDE.md):
// no rainbow palette, no legend when a direct label works, a light horizontal grid only,
// neutral gray series plus the accent for the series that matters, numbers in the UI font.
// Sponsor colors are allowed only on that sponsor's own series.
(function () {
  "use strict";

  const FONT = '"Schibsted Grotesk", sans-serif';

  function token(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  // "#ff6b57" -> "rgba(255, 107, 87, 0.16)"
  function wash(hex, alpha) {
    const n = /^#([0-9a-f]{6})$/i.test(hex) ? parseInt(hex.slice(1), 16) : 0xa39a94;
    return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
  }

  // Read from tokens.css each time: the accent depends on the role (<html data-role>), and paper (print) has its own colors.
  function colors() {
    const paper = document.documentElement.dataset.theme === "paper";
    return {
      text: token("--text", "#f3eee9"),
      muted: token("--muted", "#a39a94"),
      line: token("--line", "#2e2829"),
      lineStrong: token("--line-strong", "#4a4243"),
      accent: token("--accent", "#ff6b57"),
      bg: token("--bg", "#141112"),
      surface: token("--surface", "#1c1819"),
      // Neutral series, from the one that matters most after the accent to the most recessive.
      neutral: paper ? ["#4f4743", "#8f8680", "#b5aaa1"] : ["#d9d1ca", "#8f8680", "#5e5653"],
      wash: paper ? "rgba(29, 26, 24, 0.04)" : "rgba(243, 238, 233, 0.06)",   // alternating song bands
      band: "rgba(143, 134, 128, 0.16)",          // uncertainty bands
      accentBand: wash(token("--accent", "#ff6b57"), 0.18),
    };
  }

  function apply(Chart) {
    if (!Chart || apply.done) return;
    apply.done = true;
    const c = colors();
    const d = Chart.defaults;
    d.font.family = FONT;
    d.font.size = 13;
    d.color = c.muted;
    d.borderColor = c.line;
    d.animation = false;                 // charts change because data changed, not to entertain
    d.maintainAspectRatio = false;
    d.plugins.legend.display = false;    // direct labels instead
    Object.assign(d.plugins.tooltip, {
      backgroundColor: c.surface, borderColor: c.lineStrong, borderWidth: 1, titleColor: c.text, bodyColor: c.text,
      padding: 10, cornerRadius: 6, caretSize: 0, displayColors: false,
      titleFont: { family: FONT, size: 13, weight: "600" }, bodyFont: { family: FONT, size: 13 },
    });
    d.elements.line.borderWidth = 2;
    d.elements.line.tension = 0.25;
    d.elements.point.radius = 0;
    d.elements.point.hoverRadius = 4;
    d.elements.bar.borderRadius = 2;
    d.elements.bar.borderSkipped = "start";
  }

  function axisX(extra) {
    const c = colors();
    return Object.assign({
      grid: { display: false },
      border: { color: c.lineStrong },
      ticks: { color: c.muted, font: { family: FONT, size: 13 }, maxRotation: 0, autoSkipPadding: 16 },
    }, extra || {});
  }

  function axisY(extra) {
    const c = colors();
    const base = {
      grid: { color: c.line, drawTicks: false },
      border: { display: false },
      ticks: { color: c.muted, font: { family: FONT, size: 13 }, padding: 8, maxTicksLimit: 5 },
    };
    const out = Object.assign(base, extra || {});
    if (extra && extra.ticks) out.ticks = Object.assign(base.ticks, extra.ticks);
    return out;
  }

  function tooltip(callbacks, extra) {
    return Object.assign({ callbacks: callbacks || {} }, extra || {});
  }

  // Direct labels: dataset.endLabel is written at the right end of its line, in the line's color.
  // Reserve room with layout.padding.right.
  const endLabels = {
    id: "endLabels",
    afterDatasetsDraw(chart) {
      const { ctx } = chart;
      const placed = [];
      chart.data.datasets.forEach((ds, i) => {
        if (!ds.endLabel || !chart.isDatasetVisible(i)) return;
        const meta = chart.getDatasetMeta(i);
        let pt = null;
        for (let k = meta.data.length - 1; k >= 0; k--) {
          const p = meta.data[k];
          const raw = ds.data[k];
          const y = raw && typeof raw === "object" ? raw.y : raw;
          if (p && y != null && Number.isFinite(p.y)) { pt = p; break; }
        }
        if (!pt) return;
        let y = pt.y;
        placed.forEach((py) => { if (Math.abs(py - y) < 14) y = py + (y >= py ? 14 : -14); });
        placed.push(y);
        ctx.save();
        ctx.font = `600 13px ${FONT}`;
        ctx.fillStyle = ds.endLabelColor || ds.borderColor || colors().text;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(ds.endLabel, pt.x + 8, y);
        ctx.restore();
      });
    },
  };

  // Song bands behind the plot (alternating flat wash + hairline at each song start), names along the top.
  const songBands = {
    id: "songBands",
    beforeDatasetsDraw(chart, args, opts) {
      const songs = (opts && opts.songs) || [];
      const { ctx, chartArea: a, scales: { x } } = chart;
      const C = colors();
      ctx.save();
      songs.forEach((s, i) => {
        const x0 = x.getPixelForValue(s.start_s), x1 = x.getPixelForValue(s.end_s);
        if (i % 2 === 0) { ctx.fillStyle = C.wash; ctx.fillRect(x0, a.top, x1 - x0, a.bottom - a.top); }
        if (i > 0) {
          ctx.strokeStyle = C.line; ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(Math.round(x0) + 0.5, a.top); ctx.lineTo(Math.round(x0) + 0.5, a.bottom); ctx.stroke();
        }
        if (opts.labels) {
          ctx.font = `13px ${FONT}`; ctx.fillStyle = C.muted; ctx.textBaseline = "top"; ctx.textAlign = "left";
          let text = s.song + (s.encore ? " (encore)" : "");
          const room = x1 - x0 - 10;
          while (text.length > 3 && ctx.measureText(text).width > room) text = text.slice(0, -2) + "…";
          if (ctx.measureText(text).width <= room) ctx.fillText(text, x0 + 5, a.top + 4);
        }
      });
      ctx.restore();
    },
  };

  // Direct labels for horizontal bars: dataset.valueLabel(value, index) is written just past the end of each bar.
  const barValues = {
    id: "barValues",
    afterDatasetsDraw(chart) {
      const { ctx } = chart;
      const C = colors();
      chart.data.datasets.forEach((ds, i) => {
        if (!ds.valueLabel || !chart.isDatasetVisible(i)) return;
        chart.getDatasetMeta(i).data.forEach((bar, k) => {
          const text = ds.valueLabel(ds.data[k], k);
          if (!text) return;
          ctx.save();
          ctx.font = `600 13px ${FONT}`;
          ctx.fillStyle = C.text;
          ctx.textAlign = "left";
          ctx.textBaseline = "middle";
          ctx.fillText(text, Math.max(bar.x, bar.base) + 8, bar.y);
          ctx.restore();
        });
      });
    },
  };

  // One horizontal bar per category, labeled at its end: no axis, no grid, no legend.
  // color: one color for every bar, or colorOf(index) for one bar that matters (the accent) among neutral ones.
  function hbar({ labels, values, color, colorOf, label, valueLabel, tip }) {
    const C = colors();
    const fill = colorOf ? values.map((_, i) => colorOf(i, C)) : (color || C.neutral[1]);
    return {
      type: "bar",
      label,
      data: { labels, datasets: [{ data: values, backgroundColor: fill, valueLabel: valueLabel || ((v) => String(v)),
        maxBarThickness: 22, categoryPercentage: 0.72, barPercentage: 1 }] },
      options: {
        indexAxis: "y",
        layout: { padding: { right: 88 } },
        scales: {
          x: { display: false, beginAtZero: true },
          y: { grid: { display: false }, border: { display: false },
            ticks: { color: C.text, font: { family: FONT, size: 13 }, padding: 8, autoSkip: false } },
        },
        plugins: { tooltip: tooltip({ label: tip || ((item) => (valueLabel ? valueLabel(item.raw, item.dataIndex) : String(item.raw))) }) },
      },
      plugins: [barValues],
    };
  }

  // Height of a box that holds `n` horizontal bars.
  const hbarHeight = (n) => `${Math.max(96, n * 40 + 16)}px`;

  window.ChartTheme = { FONT, colors, apply, axisX, axisY, tooltip, endLabels, songBands, barValues, hbar, hbarHeight };
})();
