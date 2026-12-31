// Chat polling and HTMX sending (spec Part 3). A static file: the CSP allows no inline script.
// Without this file the chat still works: every form is a plain POST and the page reloads.
//
// - Asks `data-poll-url?after=<last id>` every 5 s; after 2 minutes without a new message every
//   30 s; never while the tab is hidden (and once at once when it shows again); never again
//   after a 401, 403 or 404 (signed out, or no longer a side of the thread).
// - Text, photos and the address post through HTMX with the last id shown, so the answer is only
//   what is new; a refusal (409/422/503) is swapped into #chat-error instead of the list, and a
//   send that never arrived says so there. What was typed stays until it is sent.
// - The camera opens the phone's own picker and sends as soon as photos are chosen.
// - The page follows new messages only when the reader is at its end.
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

    function atEnd() {
      var page = document.documentElement;
      return page.scrollHeight - window.innerHeight - window.scrollY < 120;
    }

    function toEnd() {
      window.scrollTo(0, document.documentElement.scrollHeight);
    }

    var follow = true;
    list.addEventListener("htmx:beforeSwap", function (evt) {
      // Signed out meanwhile: the answer is another page, which does not belong in the list.
      var asked = evt.detail.requestConfig.path.split("?")[0];
      if (new URL(evt.detail.xhr.responseURL).pathname !== asked) {
        evt.detail.shouldSwap = false;
        stopped = true;
        window.location.reload();
        return;
      }
      follow = evt.detail.requestConfig.verb !== "get" || atEnd();
    });
    list.addEventListener("htmx:afterSwap", function () {
      dedupe();
      if (follow) toEnd();
    });

    var error = document.getElementById("chat-error");
    var sending = document.getElementById("chat-sending");

    function say(text) {
      var line = document.createElement("p");
      line.className = "notice notice-error";
      line.setAttribute("role", "alert");
      line.textContent = text;
      error.replaceChildren(line);
    }

    document.querySelectorAll("[data-chat-form]").forEach(function (form) {
      form.addEventListener("htmx:configRequest", function (evt) {
        evt.detail.parameters.after = lastId();
      });
      form.addEventListener("htmx:beforeRequest", function () {
        if (form.hasAttribute("data-photo-form")) sending.hidden = false;
      });
      // On the list, the target: the refusal is sent to #chat-error instead.
      form.addEventListener("htmx:afterRequest", function (evt) {
        var status = evt.detail.xhr ? evt.detail.xhr.status : 0;
        if (form.hasAttribute("data-photo-form")) {
          sending.hidden = true;
          form.reset(); // the same photo can be chosen again
        }
        if (evt.detail.successful) {
          form.reset();
          error.replaceChildren();
          if (form.closest(".chat-address")) form.closest(".chat-address").open = false;
          if (form.hasAttribute("data-text-form")) form.elements.text.focus();
          lastNew = Date.now();
          schedule();
        } else if (status === 413) {
          say(error.dataset.tooBig);
        } else if (!evt.detail.xhr.getResponseHeader("HX-Retarget")) {
          say(error.dataset.failed);
        }
        toEnd();
      });
    });
    document.body.addEventListener("htmx:beforeSwap", function (evt) {
      if (evt.detail.xhr.getResponseHeader("HX-Retarget") !== "#chat-error") return;
      evt.detail.shouldSwap = true;
      evt.detail.isError = false;
      evt.detail.target = error;
      evt.detail.swapOverride = "innerHTML";
    });

    var photos = document.querySelector("[data-photo-form]");
    if (photos) {
      photos.closest("details").querySelector("summary").addEventListener("click", function (evt) {
        evt.preventDefault();
        if (sending.hidden) photos.elements.photos.click();
      });
      photos.elements.photos.addEventListener("change", function () {
        if (photos.elements.photos.files.length) photos.requestSubmit();
      });
    }

    // With a keyboard Enter sends and Shift+Enter starts a new line; on a phone Enter is a new
    // line, as its button is beside the field.
    var text = document.querySelector("[data-text-form] textarea");
    if (text && window.matchMedia("(pointer: fine)").matches) {
      text.addEventListener("keydown", function (evt) {
        if (evt.key !== "Enter" || evt.shiftKey || evt.isComposing) return;
        evt.preventDefault();
        if (text.value.trim()) text.form.requestSubmit();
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

    toEnd();
    schedule();
  }

  // Loaded after htmx (base.html `scripts` block, all `defer`); DOMContentLoaded fires after
  // every deferred script has run, so window.htmx is there by then.
  document.addEventListener("DOMContentLoaded", start);
})();
