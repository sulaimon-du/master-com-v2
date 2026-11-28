// Admin panel: show the friendly 409/422 answers htmx would otherwise drop (CSP: no inline code).
// Only HTML is swapped in; anything else (e.g. a JSON validation error) shows the generic notice.
(function () {
  "use strict";

  function showGenericError() {
    var notice = document.getElementById("admin-error");
    if (notice) notice.hidden = false;
  }

  document.addEventListener("htmx:beforeSwap", function (event) {
    var xhr = event.detail.xhr;
    if (xhr.status !== 409 && xhr.status !== 422) return;
    var type = xhr.getResponseHeader("Content-Type") || "";
    if (type.indexOf("text/html") === 0) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    } else {
      event.detail.shouldSwap = false;
      showGenericError();
    }
  });

  document.addEventListener("htmx:responseError", showGenericError);
  document.addEventListener("htmx:sendError", showGenericError);
})();
