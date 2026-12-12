// Lets the dashboard be installed as an app. Pages always come from the
// network, so you never see old data; only when the network is gone does a
// short "offline" page show instead of the browser's error.
const CACHE = 'homelab-shell-v2';
const OFFLINE = 'offline.html';
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll([OFFLINE, 'icons/icon-192.png'])).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  // data, the login form and everything else: straight to the network
  if (e.request.mode !== 'navigate' || e.request.method !== 'GET') return;
  e.respondWith(fetch(e.request).catch(() => caches.match(OFFLINE)));
});
