/* Import review: approve or reject ticked questions. They are sent a few at a time, because
   cutting out figures takes a while and a large import has over a thousand questions. */
(function () {
  "use strict";
  var AT_ONCE = 20;
  var form = document.querySelector("form[data-select]");
  if (!form) return;
  var boxes = Array.prototype.slice.call(form.querySelectorAll('input[name="question"]'));
  var all = form.querySelector("[data-tick-all]");
  var clean = form.querySelector("[data-tick-clean]");
  var count = form.querySelector("[data-count]");
  var similar = form.querySelector("[data-tick-similar]");
  var submits = Array.prototype.slice.call(form.querySelectorAll('button[type="submit"]'));
  // "Tick all" leaves out what cannot be approved; such a question can still be
  // ticked by itself, to be rejected.
  var good = boxes.filter(function (b) { return !("blocked" in b.dataset); });
  var last = null;

  function ticked() { return boxes.filter(function (b) { return b.checked; }); }

  function show() {
    var n = ticked().length;
    count.textContent = count.dataset.text.replace("{count}", n);
    submits.forEach(function (b) { b.disabled = !n; });
    all.checked = good.length > 0 && good.every(function (b) { return b.checked; });
    all.indeterminate = n > 0 && !all.checked;
  }

  function tick(wanted) { boxes.forEach(function (b) { b.checked = wanted(b); }); show(); }

  form.querySelector("[data-tick-all-label]").hidden = clean.hidden = similar.hidden = false;
  all.disabled = !good.length;
  similar.disabled = !form.querySelector("input[data-similar]");
  clean.disabled = !form.querySelector("input[data-clean]");
  all.addEventListener("change", function () { var on = all.checked; tick(function (b) { return on && good.indexOf(b) >= 0; }); });
  clean.addEventListener("click", function () { tick(function (b) { return "clean" in b.dataset; }); });
  similar.addEventListener("click", function () { tick(function (b) { return "similar" in b.dataset; }); });
  boxes.forEach(function (box, at) {
    box.addEventListener("click", function (event) {
      if (event.shiftKey && last !== null) { // everything between two ticks
        for (var i = Math.min(at, last); i <= Math.max(at, last); i++) boxes[i].checked = box.checked;
      }
      last = at;
      show();
    });
  });

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var chosen = ticked();
    var action = event.submitter && event.submitter.value === "reject" ? "reject" : "approve";
    var question = (action === "reject" ? form.dataset.confirmReject : form.dataset.confirm)
      .replace("{count}", chosen.length);
    if (action === "approve") {
      ["blocked", "similar", "suggested"].forEach(function (kind) {
        var n = chosen.filter(function (b) {
          return kind in b.dataset && (kind === "blocked" || !("blocked" in b.dataset));
        }).length;
        if (n) question += "\n\n" + form.dataset[kind].replace("{count}", n);
      });
    }
    if (!chosen.length || !confirm(question)) return;

    var ids = chosen.map(function (b) { return b.value; });
    var total = ids.length, done = 0, skipped = 0;
    submits.concat([all, clean, similar]).concat(boxes).forEach(function (control) { control.disabled = true; });

    function next() {
      if (!ids.length) {
        location.href = location.pathname + (action === "reject" ? "?rejected=" : "?approved=") + done + "&skipped=" + skipped;
        return;
      }
      count.textContent = form.dataset.working.replace("{done}", total - ids.length).replace("{total}", total);
      var body = new FormData();
      body.append("action", action);
      ids.splice(0, AT_ONCE).forEach(function (id) { body.append("question", id); });
      // Not form.action: the buttons are called "action", and hide it.
      fetch(form.getAttribute("action"), { method: "POST", body: body, headers: { Accept: "application/json" } })
        .then(function (response) { if (!response.ok) throw new Error(response.status); return response.json(); })
        .then(function (result) { done += result.done; skipped += result.skipped; next(); })
        .catch(function () { count.textContent = form.dataset.failed; });
    }
    next();
  });
  show();
})();
