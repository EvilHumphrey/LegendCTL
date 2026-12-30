// Fresh files when they're reachable, the saved copy when they aren't.
const CACHE = 'legendctl-4';
const FILES = ['./', 'index.html', 'app.css', 'app.js', 'controller.js', 'profiles.js', 'scene.js', 'pad.js', 'manifest.webmanifest',
  'vendor/three.module.min.js', 'fonts/inter-Regular.woff2', 'fonts/inter-SemiBold.woff2', 'icons/icon-192.png', 'icons/icon-512.png'];
self.addEventListener('install', e => e.waitUntil(caches.open(CACHE).then(c => c.addAll(FILES)).then(() => self.skipWaiting())));
self.addEventListener('activate', e => e.waitUntil(caches.keys().then(k => Promise.all(k.filter(n => n.startsWith('legendctl-') && n !== CACHE).map(n => caches.delete(n)))).then(() => self.clients.claim())));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET' || new URL(e.request.url).origin !== location.origin) return;
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      const fresh = await fetch(e.request, { cache: 'no-cache' });
      if (fresh.ok) await cache.put(e.request, fresh.clone());
      return fresh;
    } catch { return await cache.match(e.request, { ignoreSearch: true }) ?? Response.error(); }
  })());
});
