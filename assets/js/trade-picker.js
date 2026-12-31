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
    var note = form.querySelector("[data-note]");
    var picked = form.querySelector("[data-picked]");
    var list = form.querySelector("[data-picked-list]");
    var count = form.querySelector("[data-count]");
    var template = form.querySelector("[data-picked-row]");
    var trades = Array.from(form.querySelectorAll("[data-trade]")).map(function (row) {
      row.querySelector("[data-primary-box]").hidden = true; // marked among the chosen instead
      return {
        name: row.dataset.name,
        title: plain(row.dataset.name),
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

    // The trade called that comes before one that only has the word among its other names:
    // «электрик» is the electrician first, then whoever draws «проект электрики».
    function rank(trade, text) {
      if (trade.title.indexOf(text) === 0) return 0;
      return (" " + trade.title).indexOf(" " + text) >= 0 ? 1 : 2;
    }

    function find() {
      var text = plain(search.value).replace(/\s+/g, " ");
      var words = text.split(" ").filter(Boolean);
      // The start of a word counts, not its middle: «пол» is a floor, not «потолок».
      var fits = !words.length ? [] : trades.filter(function (trade) {
        return words.every(function (word) {
          return (" " + trade.words).indexOf(" " + word) >= 0;
        });
      });
      var hits = fits.filter(function (trade) { return !trade.on.checked; });
      hits.sort(function (a, b) { return rank(a, text) - rank(b, text); });
      return { typed: words.length > 0, fits: fits, hits: hits };
    }

    function say(name) {
      note.hidden = !name;
      note.textContent = name ? note.dataset[name] : "";
    }

    function drawFound() {
      var now = find();
      var hits = now.hits;
      var full = chosen().length >= max;
      found.replaceChildren.apply(found, hits.slice(0, SHOWN).map(function (trade) {
        var button = document.createElement("button");
        button.type = "button";
        button.className = "chip";
        button.textContent = trade.name;
        button.disabled = full;
        button.addEventListener("click", function () { pick(trade); });
        return button;
      }));
      if (!now.typed) say("");
      else if (!hits.length) say(now.fits.length ? "already" : "none");
      else say(full ? "full" : "");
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
      var full = chosen().length >= max;
      trades.forEach(function (trade) {
        if (!trade.on.checked) trade.primary.checked = false;
        trade.on.disabled = full && !trade.on.checked;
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
    // A trade typed but not taken from the list would be lost without a word.
    form.addEventListener("submit", function (event) {
      var now = find();
      if (!now.typed || chosen().length >= max || (now.fits.length && !now.hits.length)) return;
      event.preventDefault();
      say(now.hits.length ? "press" : "none");
      search.focus();
    });
    window.addEventListener("pageshow", draw); // after "back" the browser ticks its own boxes
    draw();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
