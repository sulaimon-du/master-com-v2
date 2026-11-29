// Registers the service worker (week 11 PWA). A static file: the CSP allows no inline script.
// The SW (/sw.js, rendered by app/web/pwa.py) caches only /static/ files and the offline page.
(function () {
  "use strict";
  if (!("serviceWorker" in navigator)) return;
  window.addEventListener("load", function () {
    navigator.serviceWorker
      .register("/sw.js", { scope: "/", updateViaCache: "none" })
      .catch(function () {
        // No SW (private mode, old browser): the site works the same, only without offline.
      });
  });
})();
