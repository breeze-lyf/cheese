/* Minimal pass-through Service Worker for PWA desktop & mobile installation.
 * Never caches API calls, WebSockets, or authenticated session responses.
 */
self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (
    event.request.method !== "GET" ||
    url.origin !== self.location.origin ||
    url.pathname.startsWith("/p-api/") ||
    url.pathname.startsWith("/api/")
  ) {
    return;
  }
  event.respondWith(fetch(event.request));
});
