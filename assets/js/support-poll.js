// Support thread polling (spec Part 2). A static file: the CSP allows no inline script.
// Without this file the thread still works: the form is a plain POST and the page reloads.
//
// - Asks `data-poll-url?after=<last id>` every 10 s; after 2 minutes without a new message every
//   60 s; never while the tab is hidden (and once at once when it shows again); never again
//   after a 401, 403 or 404 (signed out, or not the thread's owner).
// - A message that arrives twice is shown once.
(function () {
  "use strict";

  var FAST = 10000;
  var SLOW = 60000;
  var IDLE = 120000;

  function start() {
    var list = document.getElementById("support-messages");
    if (!list || !window.htmx) return;
    var url = list.getAttribute("data-poll-url");
    if (!url) return; // a closed thread: nothing new can arrive
    var lastNew = Date.now();
    var timer = null;
    var busy = false;
    var stopped = false;

    function lastId() {
      var items = list.querySelectorAll("[data-message-id]");
      return items.length ? items[items.length - 1].getAttribute("data-message-id") : "0";
    }

    function dedupe() {
      var seen = {};
      list.querySelectorAll("[data-message-id]").forEach(function (item) {
        var id = item.getAttribute("data-message-id");
        if (seen[id]) item.remove();
        seen[id] = true;
      });
    }

    function schedule() {
      clearTimeout(timer);
      timer = null;
      if (document.hidden || stopped) return;
      timer = setTimeout(poll, Date.now() - lastNew > IDLE ? SLOW : FAST);
    }

    function poll() {
      if (stopped) return;
      if (document.hidden || busy) return schedule();
      busy = true;
      var before = lastId();
      window.htmx
        .ajax("GET", url + "?after=" + encodeURIComponent(before), {
          target: list,
          swap: "beforeend",
        })
        .then(
          function () {
            busy = false;
            if (lastId() !== before) lastNew = Date.now();
            schedule();
          },
          function () {
            busy = false;
            schedule();
          }
        );
    }

    document.body.addEventListener("htmx:responseError", function (evt) {
      var status = evt.detail.xhr && evt.detail.xhr.status;
      if (evt.detail.target === list && (status === 401 || status === 403 || status === 404)) {
        stopped = true;
        clearTimeout(timer);
        timer = null;
      }
    });

    list.addEventListener("htmx:afterSwap", function () {
      dedupe();
      list.lastElementChild && list.lastElementChild.scrollIntoView({ block: "end" });
    });

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        clearTimeout(timer);
        timer = null;
      } else {
        poll();
      }
    });

    schedule();
  }

  // Loaded after htmx (base.html `scripts` block, all `defer`).
  document.addEventListener("DOMContentLoaded", start);
})();
