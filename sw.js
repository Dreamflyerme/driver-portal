// QuickDispatch service worker.
//
// Deliberately minimal: pages and requests always come live from the server, so
// nobody ever sees an out-of-date request list or thinks a message was sent when
// it was not. The only thing kept on the phone is a small "No connection" page
// and the app icons, shown when there is no signal.

const CACHE = "quickdispatch-v2";
const OFFLINE_URL = "/offline";
const PRECACHE = [
  OFFLINE_URL,
  "/static/quickdispatch-icon.svg",
  "/static/icons/icon-192.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(PRECACHE)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  // Opening or reloading a page: go to the server; with no signal, show the offline page.
  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(() => caches.match(OFFLINE_URL)));
  }
  // Everything else (sending requests, live updates, images) goes straight to the
  // network untouched.
});
