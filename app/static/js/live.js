/* The control panel of a running exam: asks for new numbers every ten seconds. */
(function () {
  "use strict";
  var root = document.getElementById("live");
  if (!root) return;
  var texts = JSON.parse(root.dataset.alerts);
  var lost = document.getElementById("live-lost");
  var last = Date.now();

  function time(iso) { return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); }

  function line(left, right, note) {
    var row = document.createElement("div");
    row.className = "live-entry";
    var text = document.createElement("div");
    text.textContent = left;
    if (note) {
      var small = document.createElement("div");
      small.className = "text-small text-muted";
      small.textContent = note;
      text.appendChild(small);
    }
    var bold = document.createElement("b");
    bold.className = "nowrap";
    bold.textContent = right;
    row.appendChild(text);
    row.appendChild(bold);
    return row;
  }

  function fill(id, empty, rows) {
    var box = document.getElementById(id);
    box.textContent = "";
    rows.forEach(function (row) { box.appendChild(row); });
    document.getElementById(empty).hidden = rows.length > 0;
  }

  function show(n) {
    root.querySelectorAll("[data-number]").forEach(function (el) { el.textContent = n[el.dataset.number]; });
    root.querySelectorAll("[data-site]").forEach(function (el) {
      var value = n.site[el.dataset.site];
      if (el.dataset.site === "mean_ms") value = value === null ? "—" : (value / 1000).toFixed(2) + " s";
      el.textContent = value;
    });
    fill("live-schools", "live-no-schools", n.schools.map(function (s) {
      return line(s.name, s.silent + " / " + s.writing);
    }));
    fill("live-alerts", "live-no-alerts", n.alerts.map(function (a) {
      var text = (texts[a.kind] || a.kind).replace(/\{(\w+)\}/g, function (all, key) { return a.details[key]; });
      return line(text, time(a.at), a.sent ? root.dataset.sent : "");
    }));
  }

  function ask() {
    fetch(root.dataset.url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) { if (!res.ok) throw new Error(res.status); return res.json(); })
      .then(function (n) { show(n); last = Date.now(); lost.hidden = true; })
      .catch(function () {
        /* Old numbers must not look like new ones. */
        lost.textContent = root.dataset.lost.replace("{time}", time(last));
        lost.hidden = false;
      })
      .finally(function () { setTimeout(ask, 10000); });
  }

  show(JSON.parse(document.getElementById("live-first").textContent));
  setTimeout(ask, 10000);

  document.addEventListener("submit", function (event) {
    var question = event.target.dataset.confirm;
    if (question && !window.confirm(question)) event.preventDefault();
  });
  var who = document.getElementById("who");
  function chosen() { document.getElementById("school-field").hidden = who.value !== "school"; }
  who.addEventListener("change", chosen);
  chosen();
})();
