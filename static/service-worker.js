// Offline app shell for the private payslip PWA.
//
// Privacy rules baked into the caching strategy:
//   - Only same-origin GET requests are ever cached.
//   - Static assets (CSS/JS/icons/manifest) use cache-first.
//   - Page navigations use network-first, and a successful, non-redirected
//     page is cached so the app opens while the Mac server is off.
//   - Authenticated/sensitive endpoints are NEVER cached: /api/*, /status/*,
//     /download/*, /upload, /login, /logout, /delete. The dashboard's offline
//     copy is handled separately in IndexedDB by dashboard.js, not here.
"use strict";

var VERSION = "v1";
var SHELL_CACHE = "payslip-shell-" + VERSION;
var PAGE_CACHE = "payslip-pages-" + VERSION;

var SHELL_ASSETS = [
  "/static/style.css",
  "/static/dashboard.css",
  "/static/dashboard.js",
  "/static/app.js",
  "/static/idb.js",
  "/static/queue.js",
  "/static/status.js",
  "/manifest.webmanifest",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/apple-touch-icon-180.png",
];

// Paths whose responses must never be stored in the cache.
var NEVER_CACHE = [/^\/api\//, /^\/status\//, /^\/download\//, /^\/upload$/,
  /^\/login$/, /^\/logout$/, /^\/delete\//];

function neverCache(pathname) {
  return NEVER_CACHE.some(function (re) { return re.test(pathname); });
}

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(SHELL_CACHE).then(function (cache) {
      // addAll would fail the whole install if one asset 404s; add individually.
      return Promise.all(SHELL_ASSETS.map(function (url) {
        return cache.add(url).catch(function () { return null; });
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (key) {
        if (key !== SHELL_CACHE && key !== PAGE_CACHE) return caches.delete(key);
        return null;
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

function isHtmlNavigation(request) {
  return request.mode === "navigate" ||
    (request.headers.get("accept") || "").indexOf("text/html") !== -1;
}

self.addEventListener("fetch", function (event) {
  var request = event.request;
  if (request.method !== "GET") return;  // never touch uploads/login POSTs
  var url = new URL(request.url);
  if (url.origin !== self.location.origin) return;  // same-origin only
  if (neverCache(url.pathname)) return;  // sensitive: go straight to network

  // Static shell assets: cache-first, refresh in the background.
  if (url.pathname.indexOf("/static/") === 0 || url.pathname === "/manifest.webmanifest") {
    event.respondWith(
      caches.match(request).then(function (cached) {
        var network = fetch(request).then(function (response) {
          if (response && response.status === 200) {
            var copy = response.clone();
            caches.open(SHELL_CACHE).then(function (c) { c.put(request, copy); });
          }
          return response;
        }).catch(function () { return cached; });
        return cached || network;
      })
    );
    return;
  }

  // Page navigations: network-first, fall back to the cached page or root.
  if (isHtmlNavigation(request)) {
    event.respondWith(
      fetch(request).then(function (response) {
        // Only cache real, non-redirected pages (never a login redirect).
        if (response && response.status === 200 && !response.redirected &&
            response.type === "basic") {
          var copy = response.clone();
          caches.open(PAGE_CACHE).then(function (c) { c.put(request, copy); });
        }
        return response;
      }).catch(function () {
        return caches.match(request).then(function (cached) {
          return cached || caches.match("/");
        });
      })
    );
  }
});
