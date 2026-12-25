// QuickDispatch service worker: offline screen and push notifications.
//
// Deliberately minimal: pages and requests always come live from the server, so
// nobody ever sees an out-of-date request list or thinks a message was sent when
// it was not. The only thing kept on the phone is a small "No connection" page
// and the app icons, shown when there is no signal.

const CACHE = "quickdispatch-v3";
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

// Push notifications: the server sends {title, body, url, tag}.
self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (_) {
    data = {body: event.data ? event.data.text() : ""};
  }
  event.waitUntil(Promise.all([
    self.registration.showNotification(data.title || "QuickDispatch", {
      body: data.body || "",
      icon: "/static/icons/icon-192.png",
      badge: "/static/icons/icon-192.png",
      tag: data.tag,
      renotify: Boolean(data.tag),
      data: {url: data.url || "/"},
    }),
    // If the app is open, its screen fetches what's new straight away.
    self.clients.matchAll({type: "window", includeUncontrolled: true})
      .then((windows) => windows.forEach((win) => win.postMessage("refresh"))),
  ]));
});

// Tapping a notification opens QuickDispatch (or brings it to the front) on the right page.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({type: "window", includeUncontrolled: true}).then((windows) => {
      for (const win of windows) {
        if (new URL(win.url).origin === self.location.origin && "focus" in win) {
          return win.focus().then((focused) => (focused && "navigate" in focused ? focused.navigate(url) : focused));
        }
      }
      return self.clients.openWindow(url);
    })
  );
});
