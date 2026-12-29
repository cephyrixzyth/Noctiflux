"""What a browser needs to install the console as an app. These files say nothing about the server, so they need no sign-in."""
import json
from pathlib import Path

import page_style

ROOT = Path(__file__).parent
ICONS = ("icon-32", "icon-192", "icon-512", "maskable-512", "apple-180")
MANIFEST = {
    "id": "/", "name": "Noctiflux", "short_name": "Noctiflux", "description": "Processes your files with blueprints", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#0B111C", "theme_color": "#0B111C",
    "icons": [{"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png"}, {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/icons/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    "shortcuts": [{"name": name, "url": "/#" + page} for name, page in (("Queue", "queue"), ("Player", "player"), ("Explore", "explore"), ("Libraries", "libraries"))],
}
# Nothing of the console is kept: only a page that says that the server is away.
WORKER = """"use strict"
const KEPT = 'noctiflux-away-1'
self.addEventListener('install', event => event.waitUntil(caches.open(KEPT).then(kept => kept.add('/server-away')).then(() => self.skipWaiting())))
self.addEventListener('activate', event => event.waitUntil(caches.keys().then(names => Promise.all(names.filter(name => name.startsWith('noctiflux-away-') && name !== KEPT).map(name => caches.delete(name)))).then(() => self.clients.claim())))
self.addEventListener('fetch', event => {
    if (event.request.mode === 'navigate' && event.request.method === 'GET')
        event.respondWith(fetch(event.request).catch(async () => await caches.match('/server-away') || Response.error()))
})
"""
FILES = {"/noctiflux.webmanifest", "/service-worker.js", "/server-away", *(f"/icons/{name}.png" for name in ICONS)}


def serve(handler, path):
    if path == "/noctiflux.webmanifest":
        return handler.reply(json.dumps(MANIFEST).encode(), "application/manifest+json", headers={"Cache-Control": "no-cache"})
    if path == "/service-worker.js":
        # The rules of this answer are the rules for what the worker may fetch.
        return handler.reply(WORKER.encode(), "text/javascript", headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'"})
    if path == "/server-away":
        page = page_style.card("The server does not answer", '<p>Noctiflux is not running, or this device is not in its network.</p><p><a href="/">Try again</a></p>')
        return handler.reply(page.encode(), "text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})
    return handler.reply((ROOT / path[1:]).read_bytes(), "image/png", headers={"Cache-Control": "public, max-age=604800"})
