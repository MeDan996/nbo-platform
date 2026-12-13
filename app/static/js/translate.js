/* The editor's translate button: sends the text boxes of one language to the
   server and writes the translations into the boxes of the other. Saving stays
   the author's job. */
(function () {
  var row = document.querySelector("[data-translate]");
  var form = document.getElementById("question-form");
  if (!row || !form) return;

  var button = row.querySelector("[data-translate-go]");
  var from = document.getElementById("translate-from");
  var to = document.getElementById("translate-to");
  var status = row.querySelector("[data-translate-status]");

  function say(text) { status.textContent = text || ""; }

  /* The text boxes of one language, keyed by their name without it. */
  function boxes(locale) {
    var found = {};
    var suffix = "__" + locale;
    Array.prototype.forEach.call(form.querySelectorAll("textarea, input[name]"), function (box) {
      if (box.name.slice(-suffix.length) === suffix) found[box.name.slice(0, -suffix.length)] = box;
    });
    return found;
  }

  button.addEventListener("click", function () {
    var source = from.value, target = to.value;
    if (source === target) return say(row.dataset.same);

    var fields = {};
    var originals = boxes(source), results = boxes(target);
    Object.keys(originals).forEach(function (key) {
      if (originals[key].value.trim()) fields[key] = originals[key].value;
    });
    if (!Object.keys(fields).length) return say(row.dataset.nothing);
    var overwrites = Object.keys(fields).some(function (key) {
      return results[key] && results[key].value.trim();
    });
    if (overwrites && !window.confirm(row.dataset.confirm)) return;

    button.disabled = true;
    say(row.dataset.working);
    fetch(row.dataset.url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: source, target: target, fields: fields })
    }).then(function (response) {
      return response.json().then(function (body) {
        if (!response.ok || !body.fields) throw new Error(body.error || row.dataset.failed);
        Object.keys(body.fields).forEach(function (key) {
          if (results[key]) results[key].value = body.fields[key];
        });
        /* Show what was just filled in. */
        var tab = document.querySelector('[data-tabs="lang"] button[data-loc="' + target + '"]');
        if (tab) tab.click();
        say(row.dataset.done);
      });
    }).catch(function (error) {
      /* A network fault or a reply that is not JSON has no message of ours. */
      say(error.name === "Error" ? error.message : row.dataset.failed);
    }).then(function () {
      button.disabled = false;
    });
  });
})();
