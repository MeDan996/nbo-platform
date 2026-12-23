/* Import review: approve ticked questions. They are sent a few at a time, because
   cutting out figures takes a while and a large import has over a thousand questions. */
(function () {
  "use strict";
  var AT_ONCE = 20;
  var form = document.querySelector("form[data-select]");
  if (!form) return;
  var boxes = Array.prototype.slice.call(form.querySelectorAll('input[name="question"]:not(:disabled)'));
  var all = form.querySelector("[data-tick-all]");
  var clean = form.querySelector("[data-tick-clean]");
  var count = form.querySelector("[data-count]");
  var submit = form.querySelector('button[type="submit"]');
  var last = null;

  function ticked() { return boxes.filter(function (b) { return b.checked; }); }

  function show() {
    var n = ticked().length;
    count.textContent = count.dataset.text.replace("{count}", n);
    submit.disabled = !n;
    all.checked = n > 0 && n === boxes.length;
    all.indeterminate = n > 0 && n < boxes.length;
  }

  function tick(wanted) { boxes.forEach(function (b) { b.checked = wanted(b); }); show(); }

  form.querySelector("[data-tick-all-label]").hidden = clean.hidden = false;
  all.disabled = !boxes.length;
  clean.disabled = !form.querySelector("input[data-clean]");
  all.addEventListener("change", function () { tick(function () { return all.checked; }); });
  clean.addEventListener("click", function () { tick(function (b) { return "clean" in b.dataset; }); });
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
    var suggested = chosen.filter(function (b) { return "suggested" in b.dataset; }).length;
    var question = form.dataset.confirm.replace("{count}", chosen.length);
    if (suggested) question += "\n\n" + form.dataset.suggested.replace("{count}", suggested);
    if (!chosen.length || !confirm(question)) return;

    var ids = chosen.map(function (b) { return b.value; });
    var total = ids.length, approved = 0, skipped = 0;
    [submit, all, clean].concat(boxes).forEach(function (control) { control.disabled = true; });

    function next() {
      if (!ids.length) {
        location.href = location.pathname + "?approved=" + approved + "&skipped=" + skipped;
        return;
      }
      count.textContent = form.dataset.working.replace("{done}", total - ids.length).replace("{total}", total);
      var body = new FormData();
      ids.splice(0, AT_ONCE).forEach(function (id) { body.append("question", id); });
      fetch(form.action, { method: "POST", body: body, headers: { Accept: "application/json" } })
        .then(function (response) { if (!response.ok) throw new Error(response.status); return response.json(); })
        .then(function (result) { approved += result.approved; skipped += result.skipped; next(); })
        .catch(function () { count.textContent = form.dataset.failed; });
    }
    next();
  });
  show();
})();
