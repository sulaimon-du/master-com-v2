// The new request in three steps (R-041). The page is one ordinary form: without this script its
// parts follow each other and it works as it is. Here one part is shown at a time, the phone's own
// "back" goes one step back, and districts, the date and the suggested trades follow the answers.
// The server checks everything again.
(function () {
  "use strict";

  var MAX_TRADES = 3;

  function start() {
    var form = document.querySelector("[data-request-form]");
    if (!form) return;
    var steps = Array.from(form.querySelectorAll("[data-step]"));
    var last = steps.length;
    var opened = Number(form.dataset.start) || 1; // where the server opened the form
    var current = opened;
    var walked = 0; // steps this page added to the browser's history
    var field = form.elements;
    var boxes = Array.from(form.querySelectorAll('input[name="specialty"]'));

    // --- one step at a time ---

    function show(step, focus) {
      current = Math.min(last, Math.max(1, step));
      steps.forEach(function (part, i) {
        part.hidden = i + 1 !== current;
      });
      if (current === last) summarise();
      if (focus) {
        window.scrollTo(0, 0);
        steps[current - 1].querySelector("h2").focus({ preventScroll: true });
      }
    }

    function problem(name, on) {
      form.querySelector('[data-problem="' + name + '"]').hidden = !on;
      return on;
    }

    // True when the step's answers can go on. Otherwise it says what is missing.
    function check(step) {
      if (step === 1) {
        var short = problem("description", field.description.value.trim().length < Number(form.dataset.min));
        var picked = chosen().length;
        var trade = problem("specialty", picked < 1 || picked > MAX_TRADES);
        if (trade) list.open = true;
        if (short) field.description.focus();
        else if (trade) list.scrollIntoView({ block: "nearest" });
        return !short && !trade;
      }
      return Array.from(steps[step - 1].querySelectorAll("input, select")).every(function (el) {
        return el.reportValidity();
      });
    }

    function goOn() {
      if (!check(current)) return;
      window.history.pushState({ requestStep: current + 1 }, "");
      walked += 1;
      show(current + 1, true);
    }

    function goBack() {
      if (walked > 0) window.history.back(); // popstate shows the step
      else show(current - 1, true);
    }

    window.addEventListener("popstate", function (event) {
      walked = Math.max(0, walked - 1);
      show((event.state && event.state.requestStep) || opened, true);
    });

    form.noValidate = true; // the browser cannot point at a field of a hidden step
    form.addEventListener("submit", function (event) {
      if (current < last) {
        event.preventDefault(); // Enter in an earlier step means "go on"
        goOn();
        return;
      }
      for (var step = 1; step <= last; step += 1) {
        // Shown first: a hidden field can neither take the focus nor show its message.
        if (step !== current && !quiet(step)) {
          event.preventDefault();
          show(step, true);
          check(step);
          return;
        }
      }
      if (!check(last)) event.preventDefault();
    });

    // Like check(), without a word: for the steps that are not on the screen.
    function quiet(step) {
      if (step === 1) {
        var picked = chosen().length;
        return field.description.value.trim().length >= Number(form.dataset.min) && picked >= 1 && picked <= MAX_TRADES;
      }
      return Array.from(steps[step - 1].querySelectorAll("input, select")).every(function (el) {
        return el.checkValidity();
      });
    }

    // --- trades: the suggested buttons and the full list are one choice ---

    var list = form.querySelector("[data-trade-list]");
    var suggested = document.getElementById("request-trades");
    var names = form.querySelector("[data-chosen]");

    function chosen() {
      return boxes.filter(function (box) {
        return box.checked;
      });
    }

    function nameOf(box) {
      return box.closest("label").textContent.trim();
    }

    function syncTrades() {
      var on = chosen();
      var chips = Array.from(suggested.querySelectorAll("[data-specialty]"));
      chips.forEach(function (chip) {
        var pressed = on.some(function (box) {
          return box.value === chip.dataset.specialty;
        });
        chip.setAttribute("aria-pressed", pressed ? "true" : "false");
        chip.classList.toggle("chip-on", pressed);
      });
      form.querySelector("[data-trades]").hidden = chips.length === 0;
      names.textContent = on.map(nameOf).join(", ");
      if (on.length >= 1 && on.length <= MAX_TRADES) problem("specialty", false);
    }

    suggested.addEventListener("click", function (event) {
      var chip = event.target.closest("[data-specialty]");
      if (!chip) return;
      boxes.forEach(function (box) {
        if (box.value === chip.dataset.specialty) box.checked = !box.checked;
      });
      syncTrades();
    });
    list.addEventListener("change", syncTrades);
    document.body.addEventListener("htmx:afterSwap", function (event) {
      if (event.target === suggested) syncTrades();
    });
    field.description.addEventListener("input", function () {
      if (field.description.value.trim().length >= Number(form.dataset.min)) problem("description", false);
    });

    // --- the districts of the chosen city only ---

    var district = field.district;
    var groups = Array.from(district.querySelectorAll("optgroup"));

    function syncCity() {
      var mine = groups.filter(function (group) {
        return group.dataset.city === field.city.value;
      });
      var kept = district.value;
      groups.forEach(function (group) {
        group.remove(); // Safari shows a hidden optgroup
      });
      mine.forEach(function (group) {
        district.append(group);
      });
      district.value = kept;
      if (district.selectedIndex < 0) district.value = "";
      district.required = mine.length > 0;
      form.querySelector("[data-district]").hidden = mine.length === 0;
    }
    field.city.addEventListener("change", syncCity);
    form.querySelector("[data-district-hint]").hidden = true; // "for cities that have them"

    // --- the date only for "by a date" ---

    var dateBox = form.querySelector("[data-date]");

    function syncDate() {
      var wanted = field.timing.value === "date";
      dateBox.hidden = !wanted;
      field.timing_date.required = wanted;
    }
    Array.from(field.timing).forEach(function (radio) {
      radio.addEventListener("change", syncDate);
    });

    // --- the summary of the last step ---

    function optionText(select) {
      return select.value ? select.options[select.selectedIndex].text : "";
    }

    function summarise() {
      var place = [optionText(field.city), optionText(district)].filter(Boolean).join(", ");
      var title = [chosen().map(nameOf).join(", "), place].filter(Boolean).join(" · ");
      form.querySelector("[data-summary-title]").textContent = title;
      form.querySelector("[data-summary-text]").textContent = field.description.value.trim();
      form.querySelector("[data-summary]").hidden = !title;
    }

    form.querySelectorAll("[data-next]").forEach(function (button) {
      button.hidden = false;
      button.addEventListener("click", goOn);
    });
    form.querySelectorAll("[data-back]").forEach(function (button) {
      button.hidden = false;
      button.addEventListener("click", goBack);
    });
    syncTrades();
    syncCity();
    syncDate();
    // After a reload the browser still knows the step it was on.
    var state = window.history.state;
    show((state && state.requestStep) || opened, false);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
