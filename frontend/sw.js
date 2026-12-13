// Afterglow service worker: keeps the fan page's files so it opens without a
// connection (the upload queue then waits and resumes). API calls are never
// cached or touched. Network first, so code changes show up at once; the cache
// is the fallback when the network is gone or too slow.
const CACHE = "afterglow-shell-v21";
const SHELL = [
  "./", "index.html", "css/tokens.css", "css/base.css", "css/style.css",
  "js/ui.js", "js/welcome.js", "js/app.js", "js/uploader.js", "js/fan-more.js", "js/fan.js",
  "dashboard.html", "js/chart-theme.js", "js/brand.js", "js/venue-plan.js", "js/live-crowd.js", "js/studio.js", "js/dashboard.js",
  "report.html", "js/report.js", "review.html", "js/review.js",
  "vendor/lucide/lucide.min.js", "vendor/chart.js/chart.umd.min.js", "vendor/qrcode-generator/qrcode.js",
  "vendor/motion/motion.js",
  "fonts/bricolage-grotesque-latin-standard-normal.woff2", "fonts/bricolage-grotesque-latin-ext-standard-normal.woff2",
  "fonts/schibsted-grotesk-latin-wght-normal.woff2", "fonts/schibsted-grotesk-latin-ext-wght-normal.woff2",
  "manifest.webmanifest", "icons/icon-192.png", "icons/icon-512.png", "icons/apple-touch-icon.png",
];
const NETWORK_TIMEOUT_MS = 4000;

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

function fromNetwork(request) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("slow network")), NETWORK_TIMEOUT_MS);
    fetch(request).then((res) => {
      clearTimeout(timer);
      if (res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(request, copy));
      }
      resolve(res);
    }, (err) => { clearTimeout(timer); reject(err); });
  });
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || !url.pathname.startsWith("/app/")) return;
  event.respondWith(
    fromNetwork(request).catch(() =>
      caches.match(request, { ignoreSearch: true })
        .then((hit) => hit || (request.mode === "navigate" ? caches.match("index.html") : undefined))
        .then((hit) => hit || Response.error())),
  );
});
