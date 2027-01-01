// The new request in three steps (R-041). The page is one ordinary form: without this script its
// parts follow each other and it works as it is. Here one part is shown at a time, the phone's own
// "back" goes one step back, and districts, the date and the suggested trades follow the answers.
// The answers live in sessionStorage until the request is sent: the page is never cached, so a
// reload, or "back" from the sign-in, would otherwise bring an empty form. The server checks
// everything again.
(function () {
  "use strict";

  var MAX_TRADES = 3;
  var STORE = "mc-request";

  function start() {
    var form = document.querySelector("[data-request-form]");
    if (!form) return;
    var steps = Array.from(form.querySelectorAll("[data-step]"));
    var last = steps.length;
    var current = Number(form.dataset.start) || 1; // where the server opened the form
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

    function shortText() {
      return field.description.value.trim().length < Number(form.dataset.min);
    }

    function badTrades() {
      var picked = chosen().length;
      return picked < 1 || picked > MAX_TRADES;
    }

    function fieldsOf(step) {
      return Array.from(steps[step - 1].querySelectorAll("input, select"));
    }

    // Whether a step's answers can go on, without a word: also for a step that is not shown.
    function complete(step) {
      if (step === 1) return !shortText() && !badTrades();
      return fieldsOf(step).every(function (el) {
        return el.checkValidity();
      });
    }

    function firstIncomplete() {
      for (var step = 1; step < last; step += 1) if (!complete(step)) return step;
      return last;
    }

    // The same for the step on the screen, saying what is missing.
    function check(step) {
      if (step !== 1) {
        return fieldsOf(step).every(function (el) {
          return el.reportValidity();
        });
      }
      var short = problem("description", shortText());
      var trade = problem("specialty", badTrades());
      markDescription(short);
      if (trade) list.open = true;
      if (short) field.description.focus();
      else if (trade) list.querySelector("summary").focus();
      return !short && !trade;
    }

    function markDescription(wrong) {
      var hint = field.description.id + "-hint";
      if (wrong) field.description.setAttribute("aria-invalid", "true");
      else field.description.removeAttribute("aria-invalid");
      field.description.setAttribute("aria-describedby", wrong ? "problem-description " + hint : hint);
    }

    // The history entry of a step says which step it is and how many steps lie under it.
    function depth() {
      return (window.history.state && window.history.state.requestDepth) || 0;
    }

    function goOn() {
      if (!check(current)) return;
      window.history.pushState({ requestStep: current + 1, requestDepth: depth() + 1 }, "");
      show(current + 1, true);
    }

    function goBack() {
      if (depth() > 0) {
        window.history.back(); // popstate shows the step
        return;
      }
      window.history.replaceState({ requestStep: current - 1, requestDepth: 0 }, "");
      show(current - 1, true);
    }

    window.addEventListener("popstate", function (event) {
      // Without a step it is a link inside the page, such as "skip to content".
      if (event.state && event.state.requestStep) show(event.state.requestStep, true);
    });

    form.noValidate = true; // the browser cannot point at a field of a hidden step
    form.addEventListener("submit", function (event) {
      if (current < last) {
        event.preventDefault(); // Enter in an earlier step means "go on"
        goOn();
        return;
      }
      var step = firstIncomplete();
      if (step < last) {
        event.preventDefault();
        show(step, true);
        check(step);
        return;
      }
      if (!check(last)) {
        event.preventDefault();
        return;
      }
      // A guest may come back from the sign-in; a request that is published is not kept.
      if (form.dataset.user === "1") forget();
      else save();
      var button = form.querySelector('[type="submit"]');
      window.setTimeout(function () {
        button.disabled = true; // a second press would send a second request
      });
    });

    // --- the answers, kept in this tab ---

    function forget() {
      try {
        window.sessionStorage.removeItem(STORE);
      } catch (error) {
        // Storage is switched off: nothing is kept.
      }
    }

    function save() {
      var kept = { user: form.dataset.user, master: form.dataset.master, trades: chosen().map(function (box) { return box.value; }) };
      ["description", "city", "district", "timing", "timing_date", "budget_amount", "budget_unit"].forEach(function (name) {
        kept[name] = field[name].value;
      });
      try {
        window.sessionStorage.setItem(STORE, JSON.stringify(kept));
      } catch (error) {
        // Storage is full or switched off: the form still works.
      }
    }

    // Only after a reload or "back", and never over what the server put into the form. Answers
    // typed before a sign-in or a sign-out belong to somebody else, and those to one master stay
    // with that master.
    function restore() {
      var entry = window.performance.getEntriesByType("navigation")[0];
      var again = entry && (entry.type === "reload" || entry.type === "back_forward");
      var kept = null;
      try {
        kept = JSON.parse(window.sessionStorage.getItem(STORE));
      } catch (error) {
        kept = null;
      }
      if (!kept || kept.user !== form.dataset.user) return forget();
      if ((kept.master || "") !== form.dataset.master) return forget();
      if (!again || !("restore" in form.dataset)) return undefined;
      boxes.forEach(function (box) {
        box.checked = kept.trades.indexOf(box.value) >= 0;
      });
      ["description", "city", "timing", "timing_date", "budget_amount", "budget_unit"].forEach(function (name) {
        field[name].value = kept[name];
      });
      syncCity();
      district.value = kept.district;
      if (district.selectedIndex < 0) district.value = "";
      document.addEventListener("DOMContentLoaded", function () { // htmx is ready by then
        if (field.description.value) window.htmx.trigger(field.description, "suggest");
      });
      return undefined;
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
      if (shortText()) return;
      problem("description", false);
      markDescription(false);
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
      district.disabled = mine.length === 0;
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
      field.timing_date.disabled = !wanted; // a half-typed date would block the step unseen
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
    form.autocomplete = "off"; // the answers come from save(), not half of them from the browser
    form.addEventListener("input", save);
    form.addEventListener("change", save);
    suggested.addEventListener("click", save);
    syncCity();
    restore();
    syncTrades();
    syncDate();
    // After a reload the browser still knows the step it was on; a step is shown only when the
    // answers before it are there.
    var state = window.history.state;
    current = Math.min((state && state.requestStep) || current, firstIncomplete());
    window.history.replaceState({ requestStep: current, requestDepth: depth() }, "");
    show(current, false);
    window.addEventListener("pageshow", function (event) {
      if (!event.persisted) return;
      form.querySelector('[type="submit"]').disabled = false; // the page as it was left
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
