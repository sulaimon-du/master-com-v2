// UstoiMan service worker (week 11, spec Part 3 and builder answer 10).
// Served by app/web/pwa.py at /sw.js, which fills in only the cache name (the deploy commit)
// and the precache list. Nothing here is secret or user-specific.
//
// - Install: precache the offline page and the core CSS/JS, fetched without cookies.
// - Fetch, GET only, same origin only:
//   /static/ files: stale-while-revalidate within this version's cache, keyed by the full URL
//   (pages load them as /static/...?v=<version>, so a deploy changes the URL);
//   page navigations: the network, and the cached /offline page only when the network fails;
//   everything else (pages' HTML, HTMX fragments, /media/, forms): the network, never cached.
// - A response is stored only when it is a full 200, same-origin and has no
//   `Cache-Control: no-store`. A failed cache write (quota, for example) never fails the request.
// - Activate: delete this app's caches of other versions.
"use strict";

var PREFIX = "ustoiman-";
var CACHE = __CACHE_NAME__;
var OFFLINE = "/offline";
var PRECACHE = __PRECACHE__;

function cacheable(response) {
  if (!response || response.status !== 200 || response.type !== "basic") return false;
  var control = (response.headers.get("Cache-Control") || "").toLowerCase();
  return control.indexOf("no-store") === -1;
}

// The only place anything is written to the cache.
function store(cache, request, response) {
  if (!cacheable(response)) return Promise.resolve(false);
  return cache.put(request, response.clone()).then(
    function () {
      return true;
    },
    function () {
      return false;
    }
  );
}

function staleWhileRevalidate(event, request) {
  return caches.open(CACHE).then(function (cache) {
    return cache.match(request).then(function (cached) {
      var network = fetch(request).then(function (response) {
        return store(cache, request, response).then(function () {
          return response;
        });
      });
      if (cached) {
        event.waitUntil(network.catch(function () {}));
        return cached;
      }
      return network;
    });
  });
}

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches
      .open(CACHE)
      .then(function (cache) {
        return Promise.all(
          PRECACHE.map(function (url) {
            var request = new Request(url, { credentials: "omit", cache: "no-cache" });
            return fetch(request).then(function (response) {
              return store(cache, url, response).then(function (stored) {
                if (!stored) throw new Error("precache failed: " + url);
              });
            });
          })
        );
      })
      .then(function () {
        return self.skipWaiting();
      })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches
      .keys()
      .then(function (names) {
        return Promise.all(
          names
            .filter(function (name) {
              return name.indexOf(PREFIX) === 0 && name !== CACHE;
            })
            .map(function (name) {
              return caches.delete(name);
            })
        );
      })
      .then(function () {
        return self.clients.claim();
      })
  );
});

self.addEventListener("fetch", function (event) {
  var request = event.request;
  if (request.method !== "GET") return;
  var url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(function () {
        return caches.match(OFFLINE, { cacheName: CACHE }).then(function (page) {
          return page || Response.error();
        });
      })
    );
    return;
  }
  if (url.pathname.indexOf("/static/") === 0 && !request.headers.has("Range")) {
    event.respondWith(staleWhileRevalidate(event, request));
  }
  // Anything else is not answered here, so the browser goes to the network as without a SW.
});
