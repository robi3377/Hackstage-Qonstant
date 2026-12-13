// Puts the values of data.json and the pictures into the page. Anything missing is an error, which stops the build:
// window.ready is "yes" when everything is in place, otherwise the list of problems.
(async function () {
  "use strict";
  const problems = [];
  const FORMATS = {
    text: (x) => (typeof x === "number" ? Math.round(x).toLocaleString("en-GB") : String(x)),
    pct: (x) => `${Math.round(x * 100)}%`,
    usd: (x) => `$${x.toFixed(3)}`,
  };
  try {
    const data = await (await fetch("data.json")).json();
    document.querySelectorAll("[data-v]").forEach((node) => {
      const value = node.dataset.v.split(".").reduce((x, key) => (x == null ? x : x[key]), data);
      if (value == null || value === "") problems.push(`no value for ${node.dataset.v}`);
      else node.textContent = FORMATS[node.dataset.f || "text"](value);
    });
  } catch (_) { problems.push("data.json did not load: this page is printed by scripts/build_presentation.py"); }

  // The team's line on the cover: build_presentation.py --team "..." puts it in the address.
  const params = new URLSearchParams(location.search), team = document.getElementById("team");
  if (params.get("team")) { team.textContent = params.get("team"); team.hidden = false; }

  // ?print: the JPEG copies, smaller in the PDF.
  await Promise.all([...document.querySelectorAll("img[data-shot]")].map((img) => new Promise((done) => {
    img.onload = done;
    img.onerror = () => { problems.push(`no picture ${img.dataset.shot}`); done(); };
    img.src = params.has("print") ? `print/${img.dataset.shot}.jpg` : `shots/${img.dataset.shot}.png`;
  })));
  await document.fonts.ready;
  window.ready = problems.length ? problems.join("; ") : "yes";
})();
