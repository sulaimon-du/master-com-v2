// "Show the password" (R-039). The button is hidden in the page and shown here: without a script
// there is nothing to press. The field goes back to dots before the form is sent, so the browser
// neither keeps the password as ordinary text nor offers it in another form.
(function () {
  "use strict";

  function start() {
    document.querySelectorAll("[data-show-password]").forEach(function (button) {
      var field = document.getElementById(button.getAttribute("aria-controls"));
      if (!field) return;
      function show(on) {
        field.type = on ? "text" : "password";
        button.setAttribute("aria-pressed", on ? "true" : "false");
      }
      button.hidden = false;
      button.addEventListener("click", function () {
        show(field.type === "password");
      });
      if (field.form) {
        field.form.addEventListener("submit", function () {
          show(false);
        });
      }
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
