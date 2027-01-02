// Fresh files when they're reachable, the saved copy when they aren't. The copy is saved all at once, when CACHE
// gets a new name, so it never mixes two versions. Change the name whenever a file changes, and VERSION in
// app.js, usb.js and saved.js with it.
const CACHE = 'legendctl-10';
const FILES = ['./', 'index.html', 'app.css', 'theme.js', 'app.js', 'usb.js', 'saved.js', 'controller.js', 'profiles.js', 'scene.js', 'pad.js', 'manifest.webmanifest',
  'vendor/three.module.min.js', 'fonts/inter-Regular.woff2', 'fonts/inter-SemiBold.woff2', 'icons/icon-192.png', 'icons/icon-512.png'];
self.addEventListener('install', e => e.waitUntil(caches.open(CACHE).then(c => c.addAll(FILES.map(f => new Request(f, { cache: 'reload' })))).then(() => self.skipWaiting())));
self.addEventListener('activate', e => e.waitUntil(caches.keys().then(k => Promise.all(k.filter(n => n.startsWith('legendctl-') && n !== CACHE).map(n => caches.delete(n)))).then(() => self.clients.claim())));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET' || new URL(e.request.url).origin !== location.origin) return;
  e.respondWith((async () => {
    try {
      return await fetch(e.request, { cache: 'no-cache' });
    } catch { return await (await caches.open(CACHE)).match(e.request, { ignoreSearch: true }) ?? Response.error(); }
  })());
});
