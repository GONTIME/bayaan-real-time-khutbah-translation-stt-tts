/* Bayaan service worker: offline app shell (§191 PWA).

   Navigation requests are NETWORK-FIRST so a new deploy is picked up
   immediately (the old cache-first root could serve a stale shell), with the
   cached shell as an offline fallback. Immutable hashed /assets/ are
   cache-first. /api and /ws are never cached (translations and room state must
   always be live).

   BUG-CACHE-002: the cache name is versioned on purpose. Raising it makes the
   activate handler delete every previous cache, which is the only reliable way
   to evict an old shell from a browser that has already installed this worker -
   the operator's "I rebuilt and it still looks the same" report. */

const SHELL_CACHE = "bayaan-shell-v5";
const SHELL_ASSETS = ["/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET") return;
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/ws")) return;

  // Navigation: network-first, cached shell as the offline fallback.
  if (event.request.mode === "navigate") {
    event.respondWith(
      fetch(event.request)
        .then((response) => {
          const copy = response.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put("/", copy));
          return response;
        })
        .catch(() =>
          caches.match("/").then((cached) => cached || caches.match(event.request))
        )
    );
    return;
  }

  // Immutable hashed build assets: cache-first.
  if (url.pathname.startsWith("/assets/")) {
    event.respondWith(
      caches.match(event.request).then(
        (cached) =>
          cached ||
          fetch(event.request).then((response) => {
            if (response.ok) {
              const copy = response.clone();
              caches.open(SHELL_CACHE).then((cache) => cache.put(event.request, copy));
            }
            return response;
          })
      )
    );
    return;
  }

  // Everything else same-origin: network with a cache fallback.
  event.respondWith(fetch(event.request).catch(() => caches.match(event.request)));
});
