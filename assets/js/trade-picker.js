// Choosing trades by search (R-042). The checkboxes of the full list stay the form's only state:
// everything here ticks them and draws what they say. The server checks the limits again.
(function () {
  "use strict";

  var SHOWN = 12; // found trades at a time

  function start() {
    var form = document.querySelector("[data-trade-picker]");
    if (!form) return;
    var max = Number(form.dataset.max);
    var primaryMax = Number(form.dataset.primaryMax);
    var search = form.querySelector("#trade-search");
    var found = form.querySelector("[data-found]");
    var none = form.querySelector("[data-none]");
    var picked = form.querySelector("[data-picked]");
    var list = form.querySelector("[data-picked-list]");
    var count = form.querySelector("[data-count]");
    var template = form.querySelector("[data-picked-row]");
    var trades = Array.from(form.querySelectorAll("[data-trade]")).map(function (row) {
      row.querySelector("[data-primary-box]").hidden = true; // marked among the chosen instead
      return {
        name: row.dataset.name,
        words: plain(row.dataset.words),
        on: row.querySelector('[name="specialty"]'),
        primary: row.querySelector('[name="primary"]'),
      };
    });

    function plain(text) {
      return text.toLowerCase().replace(/ё/g, "е").trim();
    }

    function chosen() {
      return trades.filter(function (trade) { return trade.on.checked; });
    }

    function primaries() {
      return trades.filter(function (trade) { return trade.on.checked && trade.primary.checked; });
    }

    function pick(trade) {
      trade.on.checked = true;
      search.value = "";
      draw();
      search.focus();
    }

    function drawFound() {
      var words = plain(search.value).split(/\s+/).filter(Boolean);
      var full = chosen().length >= max;
      // The start of a word counts, not its middle: «пол» is a floor, not «потолок».
      var fits = !words.length ? [] : trades.filter(function (trade) {
        return words.every(function (word) {
          return (" " + trade.words).indexOf(" " + word) >= 0;
        });
      });
      var hits = fits.filter(function (trade) { return !trade.on.checked; });
      found.replaceChildren.apply(found, hits.slice(0, SHOWN).map(function (trade) {
        var button = document.createElement("button");
        button.type = "button";
        button.className = "chip";
        button.textContent = trade.name;
        button.disabled = full;
        button.addEventListener("click", function () { pick(trade); });
        return button;
      }));
      none.textContent = fits.length ? none.dataset.already : none.dataset.text;
      none.hidden = !words.length || hits.length > 0;
    }

    function drawPicked() {
      var now = chosen();
      var many = primaries().length;
      picked.hidden = now.length === 0;
      count.textContent = count.dataset.text.replace("{n}", now.length).replace("{m}", many);
      list.replaceChildren.apply(list, now.map(function (trade) {
        var row = template.content.firstElementChild.cloneNode(true);
        row.querySelector("[data-label]").textContent = trade.name;
        var main = row.querySelector("[data-primary]");
        main.textContent = trade.primary.checked ? main.dataset.on : main.dataset.off;
        main.setAttribute("aria-pressed", trade.primary.checked ? "true" : "false");
        main.setAttribute("aria-label", main.textContent + ": " + trade.name);
        main.classList.toggle("chip-on", trade.primary.checked);
        main.disabled = !trade.primary.checked && many >= primaryMax;
        main.addEventListener("click", function () {
          trade.primary.checked = !trade.primary.checked;
          redraw("[data-primary]", trade);
        });
        var remove = row.querySelector("[data-remove]");
        remove.setAttribute("aria-label", remove.dataset.text.replace("{name}", trade.name));
        remove.addEventListener("click", function () {
          trade.on.checked = false;
          draw();
          search.focus();
        });
        return row;
      }));
    }

    // The rows are drawn anew, so the focus goes back to the same button.
    function redraw(selector, trade) {
      draw();
      var row = list.children[chosen().indexOf(trade)];
      if (row) row.querySelector(selector).focus();
    }

    function draw() {
      trades.forEach(function (trade) {
        if (!trade.on.checked) trade.primary.checked = false;
      });
      drawPicked();
      drawFound();
    }

    form.querySelector("[data-search]").hidden = false;
    form.querySelector("[data-all]").open = false;
    form.querySelector("[data-all]").addEventListener("change", draw);
    search.addEventListener("input", drawFound);
    search.addEventListener("keydown", function (event) {
      if (event.key !== "Enter") return;
      event.preventDefault(); // it would send the form
      var first = found.querySelector("button:not(:disabled)");
      if (first) first.click();
    });
    window.addEventListener("pageshow", draw); // after "back" the browser ticks its own boxes
    draw();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
