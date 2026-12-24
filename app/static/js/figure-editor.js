/* The window for editing a figure's picture: a prompt, the picture before and
   after, "regenerate" and "keep for this version". Nothing is stored until
   keep, and keeping does not reload the page, so typed text is not lost. */
(function () {
  var dialog = document.querySelector("[data-figure-editor]");
  if (!dialog || !dialog.showModal) return;

  function part(name) { return dialog.querySelector("[data-editor-" + name + "]"); }
  var before = part("before"), after = part("after"), status = part("status");
  var generate = part("generate"), keep = part("keep");
  var from = document.getElementById("figure-from");
  var prompt = document.getElementById("figure-prompt");
  var model = document.getElementById("figure-model"), madeWith = part("made-with");
  var modes = dialog.querySelectorAll("input[name=figure-mode]");

  var figure = null, locale = null;
  /* Counts requests, so a reply that arrives after the window moved on is dropped. */
  var ticket = 0;

  /* Each browser remembers the model its author chose last. */
  var MODEL = "figure-model";
  try {
    var last = localStorage.getItem(MODEL);
    if (Array.prototype.some.call(model.options, function (o) { return o.value === last; })) model.value = last;
  } catch (e) {}
  model.addEventListener("change", function () {
    /* The picture already made stays, to compare it with what this model makes. */
    try { localStorage.setItem(MODEL, model.value); } catch (e) {}
  });

  /* The author can draw what is meant, over the picture or on an empty sheet. */
  var sketching = part("sketching"), padRoot = dialog.querySelector("[data-sketch]");
  var pad = window.Sketchpad(padRoot), kinds = dialog.querySelectorAll("input[name=figure-sketch]");
  var kindNow = "none";

  function kind() { return mode() === "change" ? dialog.querySelector("input[name=figure-sketch]:checked").value : "none"; }

  /* True if there is no drawing, or the author lets it go. */
  function maySketchGo() {
    return kindNow === "none" || !pad.drawn() || window.confirm(dialog.dataset.loseSketch);
  }

  function newSheet() {
    kindNow = kind();
    padRoot.hidden = kindNow === "none";
    prompt.placeholder = prompt.getAttribute(
      "data-" + (kindNow !== "none" ? "sketch" : mode()) + "-hint");
    if (padRoot.hidden) return;
    var image = new Image(), wanted = kindNow, mine = ++sheets;
    image.onload = function () {
      if (mine === sheets) pad.start(wanted === "over" ? image : null, image.naturalWidth, image.naturalHeight);
    };
    image.src = before.src;
  }
  var sheets = 0;

  function say(text) { status.textContent = text || ""; }
  function mode() { return dialog.querySelector("input[name=figure-mode]:checked").value; }

  function images(id, loc) {
    return document.querySelectorAll('img[data-figure="' + id + '"][data-locale="' + loc + '"]');
  }

  function busy(on) {
    generate.disabled = on;
    from.disabled = on;
    model.disabled = on;
    Array.prototype.forEach.call(kinds, function (radio) { radio.disabled = on; });
    prompt.readOnly = on;
    Array.prototype.forEach.call(modes, function (radio) { radio.disabled = on; });
  }

  /* Forget the made picture: it no longer matches what is chosen. */
  function reset() {
    ticket += 1;
    after.hidden = true;
    after.removeAttribute("src");
    madeWith.textContent = "";
    keep.disabled = true;
    generate.textContent = dialog.dataset.generate;
    busy(false);
    say("");
    var shown = images(figure, from.value)[0];
    before.src = shown ? shown.getAttribute("src") : "";
  }

  var sourceNow = null, modeNow = null;

  function chooseSource() {
    if (mode() === "change") {
      from.value = locale;
    } else if (from.value === locale) {
      /* Figures mostly come from IBO papers, so English is the likely source. */
      from.value = locale === "en" ? "ru" : "en";
    }
    sketching.hidden = mode() !== "change";
    reset();
    newSheet();
    sourceNow = from.value;
    modeNow = mode();
  }

  function read(response) {
    return response.json().then(function (body) {
      if (!response.ok) throw new Error(body.error || dialog.dataset.failed);
      return body;
    });
  }

  function explain(error) {
    /* A network fault or a reply that is not JSON has no message of ours. */
    return error.name === "Error" ? error.message : dialog.dataset.failed;
  }

  function show(id, loc, url) {
    Array.prototype.forEach.call(images(id, loc), function (img) { img.src = url; });
  }

  function strip(id, loc) {
    return document.querySelector('[data-figure-versions="' + id + '"][data-loc="' + loc + '"]');
  }

  function mark(list, chosen) {
    Array.prototype.forEach.call(list.querySelectorAll("[data-version]"), function (button) {
      button.setAttribute("aria-pressed", button === chosen ? "true" : "false");
    });
  }

  /* Add the picture just kept to the saved ones, without reloading the page. */
  function add(id, loc, url, version) {
    var list = strip(id, loc);
    var button = list.querySelector('[data-version="0"]').cloneNode(true);
    button.setAttribute("data-version", version);
    button.querySelector("img").src = url;
    button.querySelector("span").textContent = list.querySelectorAll("[data-version]").length;
    list.appendChild(button);
    list.hidden = false;
    mark(list, button);
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-figure-edit]"), function (button) {
    button.addEventListener("click", function () {
      figure = button.getAttribute("data-figure-edit");
      locale = button.getAttribute("data-loc");
      part("target").textContent = locale.toUpperCase();
      from.value = locale;
      prompt.value = "";
      modes[0].checked = true;
      kinds[0].checked = true;
      chooseSource();
      dialog.showModal();
    });
  });

  Array.prototype.forEach.call(modes, function (radio) {
    radio.addEventListener("change", function () {
      if (maySketchGo()) chooseSource();
      else Array.prototype.forEach.call(modes, function (r) { r.checked = r.value === modeNow; });
    });
  });
  Array.prototype.forEach.call(kinds, function (radio) {
    radio.addEventListener("change", function () {
      if (maySketchGo()) newSheet();
      else Array.prototype.forEach.call(kinds, function (r) { r.checked = r.value === kindNow; });
    });
  });
  from.addEventListener("change", function () {
    if (!maySketchGo()) { from.value = sourceNow; return; }
    sourceNow = from.value;
    reset();
    newSheet();
  });
  part("close").addEventListener("click", function () { if (maySketchGo()) dialog.close(); });
  dialog.addEventListener("cancel", function (event) { if (!maySketchGo()) event.preventDefault(); });
  dialog.addEventListener("close", function () { ticket += 1; });

  generate.addEventListener("click", function () {
    var sketch = kind();
    if (sketch !== "none" && !pad.drawn()) { say(dialog.dataset.emptySketch); return; }
    var mine = ++ticket;
    busy(true);
    keep.disabled = true;
    say(dialog.dataset.working);
    fetch(dialog.dataset.url + "/" + figure + "/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: mode(), from_locale: from.value, to_locale: locale, prompt: prompt.value, model: model.value,
        sketch_kind: sketch === "none" ? "" : sketch, sketch: sketch === "none" ? "" : pad.picture() })
    }).then(read).then(function (body) {
      if (mine !== ticket) return;
      after.src = body.image;
      after.hidden = false;
      madeWith.textContent = "(" + body.model + ")";
      generate.textContent = dialog.dataset.regenerate;
      say(dialog.dataset.done);
    }).catch(function (error) {
      if (mine === ticket) say(explain(error));
    }).then(function () {
      if (mine !== ticket) return;
      busy(false);
      keep.disabled = after.hidden;
    });
  });

  keep.addEventListener("click", function () {
    var id = figure, loc = locale;
    keep.disabled = true;
    busy(true);
    say(dialog.dataset.saving);
    fetch(after.src).then(function (made) { return made.blob(); }).then(function (blob) {
      var form = new FormData();
      form.append("locale", loc);
      form.append("file", blob, "edit.png");
      return fetch(dialog.dataset.url + "/" + id + "/keep", { method: "POST", body: form });
    }).then(read).then(function (body) {
      show(id, loc, body.url);
      add(id, loc, body.url, body.version);
      dialog.close();
    }).catch(function (error) {
      say(explain(error));
      busy(false);
      keep.disabled = false;
    });
  });

  /* A click on a saved picture, or on the original, shows it in that language. */
  Array.prototype.forEach.call(document.querySelectorAll("[data-figure-versions]"), function (list) {
    list.addEventListener("click", function (event) {
      var button = event.target.closest("[data-version]");
      if (!button || button.getAttribute("aria-pressed") === "true") return;
      var id = list.getAttribute("data-figure-versions"), loc = list.getAttribute("data-loc");
      var form = new FormData();
      form.append("locale", loc);
      form.append("version", button.getAttribute("data-version"));
      fetch(dialog.dataset.url + "/" + id + "/use", { method: "POST", body: form })
        .then(read)
        .then(function (body) { show(id, loc, body.url); mark(list, button); })
        .catch(function (error) { window.alert(explain(error)); });
    });
  });
})();
