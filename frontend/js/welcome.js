// The first visit: a 5-second opening, then "Who are you tonight?".
//
// The opening is the product in one picture: two spotlights come on over a dark stage, then phones light up in the crowd, one
// by one in the four role colors, and all the lights fly together into the beams and become the word Afterglow. It is drawn on a canvas, plays once, makes no sound, and any
// tap or key skips it. With "reduce motion" on there is only the question.
// The visit is remembered in this browser. "./#welcome" plays it again, for a demo. The small script in index.html's
// head decides before the first paint (class "welcoming" on <html>), so the fan page never flashes by.
(function () {
  "use strict";

  const SEEN_KEY = "afterglow.welcomed";
  const root = document.documentElement, box = document.getElementById("welcome");
  if (!box || !root.classList.contains("welcoming")) return;

  const word = document.getElementById("welcome-word"), canvas = document.getElementById("welcome-lights");
  const ask = document.getElementById("welcome-ask"), skip = document.getElementById("welcome-skip");
  const others = [...document.body.children].filter((n) => n !== box && n.tagName !== "SCRIPT");
  const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Milliseconds from the start.
  const CROWD = 1000, LIT = 1000, GATHER = 2050, FLY = 1150, SOLID = 3800, LIFT = 4300, END = 5000;

  box.hidden = false;
  others.forEach((n) => { n.inert = true; });           // the page behind cannot be tabbed to
  let frame = null, done = false;

  // ------------------------------------------------------------- the question
  function finish() {
    if (done) return;
    done = true;
    cancelAnimationFrame(frame);
    canvas.remove();
    skip.remove();
    word.getAnimations().forEach((a) => a.cancel());
    word.style.opacity = "";
    box.classList.add("asking");
    ask.inert = false;
    ask.querySelector("h2").focus({ preventScroll: true });
  }

  function choose(e) {
    try { localStorage.setItem(SEEN_KEY, "1"); } catch (_) { /* private mode: it plays again next time */ }
    if (e.currentTarget.dataset.welcome !== "fan") return;       // the others are links to their own page
    e.preventDefault();
    const swap = () => {
      root.classList.remove("welcoming");
      box.remove();
      others.forEach((n) => { n.inert = false; });
      history.replaceState(null, "", location.pathname + location.search);
      window.scrollTo(0, 0);
      window.dispatchEvent(new Event("resize"));
    };
    window.UI.go(swap);
  }

  ask.querySelectorAll("[data-welcome]").forEach((a) => a.addEventListener("click", choose));
  if (still) { finish(); return; }

  ask.inert = true;
  skip.addEventListener("click", finish);
  box.addEventListener("pointerdown", (e) => { if (!done && e.target !== skip) { e.preventDefault(); finish(); } });
  window.addEventListener("keydown", (e) => {
    if (!done && !["Tab", "Shift"].includes(e.key)) { e.preventDefault(); finish(); }
  });

  // -------------------------------------------------------------- the opening
  const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
  const part = (now, from, length) => Math.min(1, Math.max(0, (now - from) / length));

  // Points inside the letters, exactly where the page writes the word at the center of the screen.
  function lettersAt(left, top, width, height, size, want) {
    const c = document.createElement("canvas"), ctx = c.getContext("2d", { willReadFrequently: true });
    const style = getComputedStyle(word);
    c.width = Math.ceil(width); c.height = Math.ceil(height);
    ctx.font = `${style.fontWeight} ${size}px ${style.fontFamily}`;
    if ("fontStretch" in ctx) ctx.fontStretch = "semi-condensed";
    if ("letterSpacing" in ctx) ctx.letterSpacing = `${-0.04 * size}px`;
    ctx.textBaseline = "alphabetic";
    const m = ctx.measureText(word.textContent), up = m.fontBoundingBoxAscent, down = m.fontBoundingBoxDescent;
    ctx.setTransform(width / m.width, 0, 0, 1, 0, 0);    // the same width as on the page, in every browser
    ctx.fillText(word.textContent, 0, (height + up - down) / 2);
    const px = ctx.getImageData(0, 0, c.width, c.height).data, inside = [];
    for (let y = 0; y < c.height; y += 2) for (let x = 0; x < c.width; x += 2) if (px[(y * c.width + x) * 4 + 3] > 128) inside.push([x, y]);
    const points = [];
    for (let i = 0; i < want && inside.length; i++) {    // evenly over the letters, a little shuffled
      const p = inside[Math.floor(((i + Math.random()) / want) * inside.length) % inside.length];
      points.push([left + p[0], top + p[1]]);
    }
    return points;
  }

  function play() {
    if (done) return;
    const W = box.clientWidth, H = box.clientHeight, dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = W * dpr; canvas.height = H * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);

    // The word starts large in the middle and ends small at its place above the question.
    const at = word.getBoundingClientRect(), big = Math.min((W - 40) / at.width, 3.2);
    const width = at.width * big, height = at.height * big, left = (W - width) / 2, top = (H - height) / 2;
    const center = `translate(${left - at.left}px, ${top - at.top}px) scale(${big})`;
    const letters = lettersAt(left, top, width, height, parseFloat(getComputedStyle(word).fontSize) * big, W < 600 ? 900 : 1700);

    // The crowd: rows of phones, denser and smaller toward the stage, like the arena from the stands.
    const token = (name) => getComputedStyle(root).getPropertyValue(name).trim();
    const colors = ["--fan", "--artist", "--brand", "--organizer"].map(token);
    const near = Math.min(1.9, Math.max(1, Math.min(W, H * 1.2) / 560));      // larger lights on a larger screen
    const lights = letters.map(([tx, ty], i) => {
      const depth = Math.pow(Math.random(), 1.6);
      return { x: Math.random() * W, y: H * (0.34 + 0.64 * depth), r: (0.8 + depth * 1.5) * near, tx, ty, color: i % 4,
        on: CROWD + Math.pow(Math.random(), 0.7) * LIT, late: Math.random() * 300, phase: Math.random() * 6.3,
        bend: (Math.random() - 0.5) * H * 0.35 };
    });
    const size = Math.max(1.05, (height / 100) * 1.35);

    // Two lamps hang from a bar at the top. Each flickers on, swings in from the side and ends on the word.
    const beam = (alpha) => `rgba(243, 238, 233, ${alpha})`, phone = W < 600, reach = H * 1.05;
    const lamps = [{ x: W * (phone ? 0.16 : 0.22), from: -W * 0.12, at: 100 }, { x: W * (phone ? 0.84 : 0.78), from: W * 1.12, at: 420 }];
    function drawStage(now) {
      const out = 1 - part(now, LIFT - 150, 450);                      // the house lights: gone before the question
      if (!out) return;
      const bar = phone ? 18 : 26, s = phone ? 0.8 : 1.2;
      ctx.globalAlpha = out * part(now, 0, 250);
      ctx.strokeStyle = token("--line-strong"); ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(0, bar - 8 * s); ctx.lineTo(W, bar - 8 * s); ctx.moveTo(0, bar - 15 * s); ctx.lineTo(W, bar - 15 * s); ctx.stroke();
      for (const lamp of lamps) {
        const t = now - lamp.at, on = t < 0 ? 0 : t < 70 ? 0.7 : t < 140 ? 0.15 : t < 210 ? 0.9 : t < 260 ? 0.4 : 1;
        const swing = ease(part(now, lamp.at + 150, 1500));
        const aim = lamp.from + (W / 2 - lamp.from) * swing + Math.sin(now / 700 + lamp.x) * W * 0.012 * swing;
        ctx.save();
        ctx.translate(lamp.x, bar);
        ctx.rotate(Math.atan2(lamp.x - aim, H / 2 - bar));
        const wide = reach * (phone ? 0.17 : 0.2);
        [[1, 0.2], [0.62, 0.16]].forEach(([w, a]) => {                 // a soft edge and a brighter middle
          const light = ctx.createLinearGradient(0, 14 * s, 0, reach);
          light.addColorStop(0, beam(a * 1.6)); light.addColorStop(0.35, beam(a * 0.7)); light.addColorStop(1, beam(0));
          ctx.globalAlpha = out * on;
          ctx.fillStyle = light;
          ctx.beginPath(); ctx.moveTo(-8 * s * w, 14 * s); ctx.lineTo(8 * s * w, 14 * s); ctx.lineTo(wide * w, reach); ctx.lineTo(-wide * w, reach); ctx.fill();
        });
        ctx.globalAlpha = out * part(now, 0, 250);                     // the lamp itself
        ctx.fillStyle = token("--surface-2"); ctx.strokeStyle = token("--muted");
        ctx.beginPath(); ctx.moveTo(-6 * s, -8 * s); ctx.lineTo(6 * s, -8 * s); ctx.lineTo(10 * s, 14 * s); ctx.lineTo(-10 * s, 14 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
        ctx.globalAlpha = out * on;
        ctx.fillStyle = beam(1);
        ctx.beginPath(); ctx.ellipse(0, 14 * s, 9 * s, 2.6 * s, 0, 0, 6.2832); ctx.fill();
        ctx.restore();
      }
    }

    word.style.opacity = "0";
    const timing = { fill: "both", easing: "cubic-bezier(.2,.7,.2,1)" };
    word.animate([{ opacity: 0, transform: center }, { opacity: 1, transform: center }], { ...timing, delay: SOLID - 300, duration: 300 });
    const start = performance.now();
    let lifted = false;

    (function draw() {
      const now = performance.now() - start;
      ctx.clearRect(0, 0, W, H);
      drawStage(now);
      const solid = part(now, SOLID - 250, 400);
      for (let c = 0; c < 4 && solid < 1; c++) {
        ctx.fillStyle = colors[c];
        for (const l of lights) {
          if (l.color !== c || now < l.on) continue;
          const t = ease(part(now, GATHER + l.late, FLY)), lit = part(now, l.on, 220), sway = Math.sin(now / 420 + l.phase) * 3 * (1 - t);
          const x = l.x + sway + (l.tx - l.x) * t, y = l.y + (l.ty - l.y) * t + l.bend * Math.sin(Math.PI * t);
          const r = (l.r + (size - l.r) * t) * (1 + (1 - lit) * 1.6);      // a light pops a little as it comes on
          ctx.globalAlpha = lit * (0.8 + 0.2 * t) * (1 - solid);
          ctx.beginPath();
          ctx.arc(x, y, r, 0, 6.2832);
          ctx.fill();
        }
      }
      if (now >= LIFT && !lifted) {
        lifted = true;
        word.animate([{ opacity: 1, transform: center }, { opacity: 1, transform: "none" }], { ...timing, duration: END - LIFT });
        box.classList.add("asking");                      // the four roles come in under it
      }
      if (now < END) frame = requestAnimationFrame(draw); else finish();
    })();
  }

  // The letters need their font; a slow network must not hold the opening back for long.
  const font = document.fonts && document.fonts.load ? document.fonts.load('750 64px "Bricolage Grotesque"') : Promise.resolve();
  Promise.race([font, new Promise((ok) => setTimeout(ok, 1500))]).catch(() => {}).then(play).catch(finish);
})();
