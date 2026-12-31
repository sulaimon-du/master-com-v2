// "Share" on a master's page: the phone's own menu, or the link goes to the clipboard. The button
// is hidden in the page and shown here only when one of the two works.
(function () {
  "use strict";

  function start() {
    var button = document.querySelector("[data-share]");
    if (!button || !(navigator.share || (navigator.clipboard && window.isSecureContext))) return;
    button.hidden = false;
    button.addEventListener("click", function () {
      // Not the address bar: this page also answers forms, whose own address opens nothing.
      var url = location.origin + button.getAttribute("data-url");
      var said = button.nextElementSibling;
      function say(text) {
        if (said) said.textContent = text;
      }
      if (navigator.share) {
        navigator.share({ title: document.title, url: url }).catch(function () {}); // closed
        return;
      }
      navigator.clipboard.writeText(url).then(
        function () {
          say(button.getAttribute("data-copied"));
          setTimeout(say, 4000, "");
        },
        function () {
          say(url); // the browser refused: the link itself, to copy by hand
        }
      );
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
