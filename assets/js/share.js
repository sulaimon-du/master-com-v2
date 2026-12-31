// "Share" on a master's page: the phone's own menu, or the link goes to the clipboard. The button
// is hidden in the page and shown here only when one of the two works.
(function () {
  "use strict";

  function start() {
    var button = document.querySelector("[data-share]");
    if (!button || !(navigator.share || (navigator.clipboard && window.isSecureContext))) return;
    button.hidden = false;
    button.addEventListener("click", function () {
      var url = location.origin + location.pathname;
      if (navigator.share) {
        navigator.share({ title: document.title, url: url }).catch(function () {}); // closed
        return;
      }
      navigator.clipboard.writeText(url).then(function () {
        var said = button.nextElementSibling;
        if (said) said.textContent = button.getAttribute("data-copied");
        setTimeout(function () {
          if (said) said.textContent = "";
        }, 4000);
      });
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
