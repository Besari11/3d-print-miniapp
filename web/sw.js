const CACHE = 'davai-public-v1';
const PUBLIC = ['/pwa/icon-192.png', '/pwa/icon-512.png', '/pwa/apple-touch-icon.png', '/pwa/offline.html'];
self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(PUBLIC)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith('davai-public-') && k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || event.request.method !== 'GET') return;
  if (PUBLIC.includes(url.pathname)) {
    event.respondWith(caches.match(event.request).then(hit => hit || fetch(event.request)));
  } else if (event.request.mode === 'navigate' && ['/app/', '/shop/', '/portal'].includes(url.pathname)) {
    event.respondWith(fetch(event.request).catch(() => caches.match('/pwa/offline.html')));
  }
});
