const CACHE_NAME = 'sb-school-pwa-v4';
const PRECACHE_URLS = [
  '/static/vendor/bootstrap/css/bootstrap.min.css',
  '/static/vendor/bootstrap/js/bootstrap.bundle.min.js',
  '/static/vendor/fontawesome/css/all.min.css'
];
const PUBLIC_HTML_EXACT = new Set([
  '/',
  '/notices',
  '/teachers',
  '/downloads',
  '/events',
  '/committee',
  '/donate',
  '/gallery',
  '/admission',
  '/results',
  '/platform',
  '/features',
  '/pricing',
  '/demo'
]);
const PUBLIC_HTML_PREFIXES = ['/page/'];

function isPublicCacheableHtml(pathname) {
  if (PUBLIC_HTML_EXACT.has(pathname)) {
    return true;
  }
  return PUBLIC_HTML_PREFIXES.some((prefix) => pathname.startsWith(prefix));
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => Promise.allSettled(
        PRECACHE_URLS.map((url) => cache.add(url).catch(() => null))
      ))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (!req || req.method !== 'GET') {
    return;
  }

  let url;
  try {
    url = new URL(req.url);
  } catch (e) {
    return;
  }

  if (url.origin !== self.location.origin) {
    return;
  }

  // Dynamic tenant manifest, dynamic tenant PWA icons, and app CSS: always network-first
  if (
    url.pathname === '/manifest.json' ||
    url.pathname.startsWith('/pwa-icon/') ||
    url.pathname.startsWith('/static/css/')
  ) {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req).then((cached) => cached || new Response('', { status: 504, statusText: 'Offline' })))
    );
    return;
  }

  // Vendor/static assets: cache-first with network fallback
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) {
          return cached;
        }
        return fetch(req)
          .then((res) => {
            if (res && res.ok) {
              const clone = res.clone();
              caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
            }
            return res;
          })
          .catch(() => cached || new Response('', { status: 504, statusText: 'Offline' }));
      })
    );
    return;
  }

  // HTML / navigation requests: network-first, cache only explicitly public pages
  const accept = req.headers.get('accept') || '';
  if (req.mode === 'navigate' || accept.includes('text/html')) {
    const cacheable = isPublicCacheableHtml(url.pathname) && !url.search;
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok && cacheable) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
          }
          return res;
        })
        .catch(() =>
          caches.match(req).then((cached) => {
            if (cached) {
              return cached;
            }
            return new Response(
              '<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Offline</title></head><body style="font-family:sans-serif;text-align:center;padding:3rem;background:#f8fafc;color:#0f172a;"><h2>You are currently offline</h2><p>Please check your internet connection and try again.</p></body></html>',
              { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
            );
          })
        )
    );
  }
});
