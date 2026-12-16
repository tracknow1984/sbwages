'use strict';
self.addEventListener('push', event => {
  event.waitUntil(self.registration.showNotification('BinFlow · Lunch time', {
    body: 'Four hours on shift. Park safely, then start your 30-minute lunch.',
    icon: '/static/binflow-touch.png', tag: 'binflow-lunch', renotify: true, silent: false
  }));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow('/binflow/driver/my-day'));
});

importScripts('/static/binflow-outbox.js');
const scanCache = 'binflow-offline-scanner-v5';
const scannerAssets = [
  '/static/binflow-offline-day.html', '/static/binflow-offline-day.js', '/static/vendor/jsQR.min.js',
  '/static/binflow-driver.js', '/static/binflow-sync.js', '/static/binflow-outbox.js',
  '/static/driver-navigation.js', '/static/driver-navigation.css',
  '/static/binflow-scan-feedback.js', '/static/style.css', '/static/binflow.css'
];
self.addEventListener('install', event => {
  event.waitUntil(caches.open(scanCache).then(cache => cache.addAll(
    scannerAssets.map(path => new Request(path, {cache: 'reload'})))).then(() => self.skipWaiting()));
});
self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith('binflow-offline-scanner-') && key !== scanCache) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});
self.addEventListener('fetch', event => {
  const req = event.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== self.location.origin) return;
  if (req.mode === 'navigate' && /^\/binflow\/driver\/\d+\/day$/.test(url.pathname) &&
      !url.searchParams.has('review') && !url.searchParams.has('demo')) {
    const fallback = () => caches.match('/static/binflow-offline-day.html', {cacheName: scanCache});
    event.respondWith(fetch(req).then(response => response.status >= 500 ? fallback() : response, fallback));
  } else if (scannerAssets.includes(url.pathname) && !url.search) {
    event.respondWith((async () => {
      const cache = await caches.open(scanCache);
      try {
        const response = await fetch(req);
        if (response.ok) await cache.put(req, response.clone());
        return response;
      } catch (error) {
        const cached = await cache.match(req);
        if (cached) return cached;
        throw error;
      }
    })());
  }
});
self.addEventListener('sync', event => {
  if (event.tag !== 'binflow-device-scans') return;
  event.waitUntil((async () => {
    const response = await fetch('/binflow/driver/scan-session', {cache: 'no-store', headers: {Accept: 'application/json'}});
    if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) return;
    const {owner} = await response.json();
    if (!owner) return;
    const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('binflow-scan-updates') : null;
    try { await self.binflowOutbox.flush(owner, (row, result) => channel?.postMessage(
      {owner, path: row.path, job: row.fields.job_id, date: row.fields.date, ok: result.ok})); }
    finally { channel?.close(); }
  })());
});
