// Chat polling and HTMX sending (spec Part 3). A static file: the CSP allows no inline script.
// Without this file the chat still works: every form is a plain POST and the page reloads.
//
// - Asks `data-poll-url?after=<last id>` every 5 s; after 2 minutes without a new message every
//   30 s; never while the tab is hidden (and once at once when it shows again); never again
//   after a 401, 403 or 404 (signed out, or no longer a side of the thread).
// - The text form posts through HTMX with the last id shown, so the answer is only what is new;
//   a refusal (409/422) is swapped into #chat-error instead of the list.
// - A message that arrives twice (a poll and a send crossing) is shown once.
(function () {
  "use strict";

  var FAST = 5000;
  var SLOW = 30000;
  var IDLE = 120000;

  function start() {
    var list = document.getElementById("chat-messages");
    if (!list || !window.htmx) return;
    var url = list.getAttribute("data-poll-url");
    var lastNew = Date.now();
    var timer = null;
    var busy = false;
    var stopped = false; // signed out, or no longer a side of the thread: stop asking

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
      var empty = document.getElementById("chat-empty");
      if (empty && list.children.length) empty.remove();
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

    var form = document.querySelector("[data-chat-form]");
    if (form) {
      form.addEventListener("htmx:configRequest", function (evt) {
        evt.detail.parameters.after = lastId();
      });
      form.addEventListener("htmx:beforeSwap", function (evt) {
        var status = evt.detail.xhr.status;
        if (status === 409 || status === 422) {
          evt.detail.shouldSwap = true;
          evt.detail.isError = false;
          evt.detail.target = document.getElementById("chat-error");
          evt.detail.swapOverride = "innerHTML";
        }
      });
      form.addEventListener("htmx:afterRequest", function (evt) {
        if (evt.detail.successful) {
          form.reset();
          document.getElementById("chat-error").replaceChildren();
          lastNew = Date.now();
          schedule();
        }
      });
    }

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        clearTimeout(timer);
        timer = null;
      } else {
        poll();
      }
    });

    var end = document.getElementById("chat-end");
    if (end) end.scrollIntoView({ block: "end" });
    schedule();
  }

  // Loaded after htmx (base.html `scripts` block, all `defer`); DOMContentLoaded fires after
  // every deferred script has run, so window.htmx is there by then.
  document.addEventListener("DOMContentLoaded", start);
})();
