/*
 * Gets the questions of the exam onto the page, then starts the player (exam.js).
 *
 * The questions come as one locked file, the same for every student, so that it can be
 * handed out by a content network and be on the device before the exam starts. The key comes
 * with this page, which only a student who has started can open. What differs between
 * students is put in here: their order, their numbers, their saved answers.
 *
 * Nobody may be stopped by this. If the file does not come, or the browser cannot open it,
 * the server is asked for the questions directly, again and again.
 */
(function () {
  "use strict";

  var openedAt = Date.now();
  var source = document.getElementById("exam-data");
  var place = document.getElementById("exam-cards");
  var grid = document.getElementById("exam-grid");
  if (!source || !place || !grid) return;
  var data = JSON.parse(source.textContent);

  function wait(ms) { return new Promise(function (done) { setTimeout(done, ms); }); }

  /* A request that hangs on a bad connection must not hold up the next try. */
  function get(url) {
    var control = window.AbortController ? new AbortController() : null;
    var timer = setTimeout(function () { if (control) control.abort(); }, 25000);
    return fetch(url, { credentials: "same-origin", signal: control ? control.signal : undefined })
      .then(function (res) {
        if (res.status === 409 || res.status === 401 || res.status === 403) {
          window.location.reload(); /* finished elsewhere, or signed out: the server knows */
          return new Promise(function () {});
        }
        if (!res.ok) throw new Error("paper: " + res.status);
        return res;
      })
      .finally(function () { clearTimeout(timer); });
  }

  function bytes(hex) {
    var out = new Uint8Array(hex.length / 2);
    for (var i = 0; i < out.length; i++) out[i] = parseInt(hex.substr(i * 2, 2), 16);
    return out;
  }

  function fromFile() {
    return get(data.file).then(function (res) { return res.arrayBuffer(); }).then(function (file) {
      return crypto.subtle.importKey("raw", bytes(data.key), "AES-GCM", false, ["decrypt"])
        .then(function (key) {
          return crypto.subtle.decrypt(
            { name: "AES-GCM", iv: new Uint8Array(file, 0, 12) }, key, new Uint8Array(file, 12));
        });
    }).then(function (plain) { return JSON.parse(new TextDecoder("utf-8").decode(plain)); });
  }

  function fromServer() {
    return get(data.plain).then(function (res) { return res.json(); });
  }

  function fetchPaper(attempt) {
    var locked = data.file && window.crypto && crypto.subtle && window.TextDecoder;
    /* First the file, then the server, and so on in turn. */
    var way = locked && attempt % 2 === 0 ? fromFile : fromServer;
    return way().catch(function () {
      var pause = attempt < 1 ? 0 : Math.min(10000, 500 * Math.pow(2, attempt)) * (0.5 + Math.random());
      return wait(pause).then(function () { return fetchPaper(attempt + 1); });
    });
  }

  /* ---------------------------------------------------------------- building */
  function element(html) {
    var box = document.createElement("template");
    box.innerHTML = html.trim();
    return box.content.firstElementChild;
  }

  function fill(card, entry) {
    var given = entry.response || {};
    card.dataset.seconds = entry.seconds || 0;
    card.dataset.flagged = entry.flagged ? "1" : "0";
    card.querySelector("[data-flag]").setAttribute("aria-pressed", entry.flagged ? "true" : "false");

    card.querySelectorAll("[data-statement]").forEach(function (row) {
      var value = given[row.dataset.statementId];
      row.querySelectorAll(".tf-btn").forEach(function (button) {
        button.setAttribute("aria-pressed", String(value) === button.dataset.value ? "true" : "false");
      });
    });
    card.querySelectorAll("[data-choice]").forEach(function (input) {
      input.checked = given[input.dataset.statementId] === true;
    });
    var number = card.querySelector("[data-numeric]");
    if (number && given.value !== null && given.value !== undefined) number.value = given.value;
    var text = card.querySelector("[data-text]");
    if (text && given.text) text.value = given.text;
  }

  function build(paper) {
    var entries = data.order.filter(function (entry) { return paper.questions[entry.eq]; });
    if (!entries.length && data.order.length) throw new Error("paper: other questions");
    entries.forEach(function (entry, i) {
      var question = paper.questions[entry.eq];
      var card = element(question.html);
      var name = grid.dataset.label.replace("{n}", i + 1).replace("{total}", entries.length);
      card.dataset.index = i + 1;
      card.querySelector("[data-number]").textContent = name;

      var list = card.querySelector("[data-statements]");
      if (list) {
        var ids = entry.statements.filter(function (id) { return question.statements[id]; });
        if (!ids.length) ids = Object.keys(question.statements);
        ids.forEach(function (id, n) {
          var line = element(question.statements[id]);
          var letter = line.querySelector("[data-letter]");
          if (letter) letter.textContent = "ABCDEFGHIJKLMNOPQRSTUVWXYZ".charAt(n);
          list.appendChild(line);
        });
      }
      fill(card, entry);
      place.appendChild(card);

      var button = document.createElement("button");
      button.type = "button";
      button.setAttribute("data-grid-btn", "");
      button.setAttribute("aria-label", name);
      button.textContent = i + 1;
      if (entry.flagged) button.className = "flagged";
      grid.appendChild(button);
    });
  }

  var slow = setTimeout(function () {
    var hint = document.getElementById("exam-loading-hint");
    if (hint) hint.hidden = false;
  }, 5000);

  fetchPaper(0).then(function (paper) {
    clearTimeout(slow);
    build(paper);
    document.getElementById("exam-loading").remove();
    window.NBO_EXAM(openedAt);
  });
})();
