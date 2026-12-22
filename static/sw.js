const CACHE_NAME = "gotracker-pp-v53";
const ICON_ASSETS = new Set([
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/apple-touch-icon.png"
]);

function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = atob(base64);
  const outputArray = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}
const SHELL_ASSETS = [
  "/",
  "/static/styles.css",
  "/static/app.js",
  "/static/icons.svg",
  "/manifest.json",
  "/static/apple-touch-icon.png",
  "/static/icon-192.png",
  "/static/icon-512.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) =>
        Promise.all(
          SHELL_ASSETS.map((url) =>
            fetch(url, { cache: "no-store" })
              .then((resp) => (resp && resp.status === 200 ? cache.put(url, resp) : null))
              .catch(() => null)
          )
        )
      )
      .catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/api/")) {
    return;
  }
  if (ICON_ASSETS.has(url.pathname)) {
    event.respondWith(
      caches.match(event.request).then((cached) => {
        if (cached) return cached;
        return fetch(event.request).then((resp) => {
          if (resp && resp.status === 200) {
            const clone = resp.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone));
          }
          return resp;
        });
      })
    );
    return;
  }
  event.respondWith(
    fetch(event.request, { cache: "no-store" })
      .then((resp) => {
        if (resp && resp.status === 200) {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone));
        }
        return resp;
      })
      .catch(() => caches.match(event.request))
  );
});

self.addEventListener("push", (event) => {
  event.waitUntil(
    (async () => {
      try {
        let raw = {};
        if (event.data) {
          try {
            raw = event.data.json() || {};
          } catch (_) {
            raw = { body: event.data.text() };
          }
        }
        const notif = (raw && typeof raw.notification === "object" && raw.notification) ? raw.notification : {};
        const title = notif.title || raw.title || "GOTracker++ Alert";
        const body = notif.body || raw.body || "Train status updated.";
        const tag = notif.tag || raw.tag || "gotracker";
        const url = notif.navigate || raw.url || "/";
        const data = Object.assign({}, notif.data || raw.data || {}, { url });
        await self.registration.showNotification(title, {
          body,
          tag,
          icon: "/static/icon-192.png",
          badge: "/static/icon-192.png",
          data
        });
      } catch (_) {
        await self.registration.showNotification("GOTracker++ Alert", {
          body: "Train status updated.",
          tag: "gotracker",
          icon: "/static/icon-192.png",
          badge: "/static/icon-192.png",
          data: { url: "/" }
        });
      }
    })()
  );
});

self.addEventListener("pushsubscriptionchange", (event) => {
  event.waitUntil(
    (async () => {
      try {
        let applicationServerKey =
          event.oldSubscription &&
          event.oldSubscription.options &&
          event.oldSubscription.options.applicationServerKey;
        if (!applicationServerKey) {
          const resp = await fetch("/api/push/vapid-public-key", { credentials: "include" });
          if (!resp.ok) return;
          const json = await resp.json();
          if (!json || !json.publicKey) return;
          applicationServerKey = urlBase64ToUint8Array(json.publicKey);
        }
        const newSub = await self.registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey
        });
        await fetch("/api/push/subscribe", {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(
            Object.assign({}, newSub.toJSON(), {
              replaced_endpoint: (event.oldSubscription && event.oldSubscription.endpoint) || null
            })
          )
        });
      } catch (_) {}
    })()
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        if ("focus" in client) {
          return client.focus();
        }
      }
      if (clients.openWindow) {
        return clients.openWindow(targetUrl);
      }
    })
  );
});
