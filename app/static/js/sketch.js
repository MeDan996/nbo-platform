/* A small drawing pad in the manner of the old Paint, for showing the image model
   what is meant. The drawing is a layer of its own above a base, which is either
   the figure's picture or a white sheet, so the eraser never touches the base.

   var pad = Sketchpad(root);
   pad.start(image or null, width, height)   a new sheet
   pad.drawn()                               whether there is anything on it
   pad.picture()                             base and drawing together, as a PNG data URL */
window.Sketchpad = function (root) {
  "use strict";
  var MAX_SIDE = 1400, HISTORY = 15;
  function part(name) { return root.querySelector("[data-sketch-" + name + "]"); }
  var base = part("base"), layer = part("layer"), sheet = part("sheet"), typing = part("typing");
  var under = base.getContext("2d", { willReadFrequently: true });
  var ink = layer.getContext("2d", { willReadFrequently: true });
  var tools = Array.prototype.slice.call(root.querySelectorAll("[data-tool]"));
  var swatches = Array.prototype.slice.call(root.querySelectorAll("[data-colour]"));
  var custom = part("custom"), width = part("width");
  var undo = part("undo"), redo = part("redo"), clear = part("clear");

  var tool = "pencil", colour = "#d92916";
  var past = [], future = [];   // drawings to go back and forward to
  var from = null, before = null, last = null;

  // -- state -------------------------------------------------------------- //
  function snapshot() { return ink.getImageData(0, 0, layer.width, layer.height); }

  function drawn() {
    var data = new Uint32Array(snapshot().data.buffer);
    for (var i = 0; i < data.length; i++) if (data[i] !== 0) return true;
    return false;
  }

  function changed() {
    undo.disabled = !past.length;
    redo.disabled = !future.length;
    root.dispatchEvent(new CustomEvent("sketch", { bubbles: true }));
  }

  /* Call with the drawing as it was, once something has been done to it. */
  function remember(was) {
    past.push(was);
    if (past.length > HISTORY) past.shift();
    future = [];
    changed();
  }

  function step(back, forth) {
    if (!back.length || from) return;
    forth.push(snapshot());
    ink.putImageData(back.pop(), 0, 0);
    changed();
  }

  function choose(name) {
    commitText();
    tool = name;
    tools.forEach(function (b) { b.setAttribute("aria-pressed", b.dataset.tool === name ? "true" : "false"); });
  }

  function paint(value) {
    colour = value;
    custom.value = value;
    swatches.forEach(function (b) { b.setAttribute("aria-pressed", b.dataset.colour === value ? "true" : "false"); });
  }

  // -- drawing ------------------------------------------------------------ //
  /* Widths are chosen for the screen; the sheet can be larger than it is shown. */
  function scale() { return layer.width / (layer.getBoundingClientRect().width || layer.width); }
  function size() { return Number(width.value) * scale(); }

  function place(event) {
    var box = layer.getBoundingClientRect();
    return { x: (event.clientX - box.left) * layer.width / box.width,
             y: (event.clientY - box.top) * layer.height / box.height };
  }

  function pen() {
    ink.globalCompositeOperation = tool === "eraser" ? "destination-out" : "source-over";
    ink.strokeStyle = ink.fillStyle = colour;
    ink.lineWidth = tool === "pencil" ? Math.max(1, size() / 2) : tool === "eraser" ? size() * 3 : size();
    ink.lineCap = ink.lineJoin = "round";
  }

  function freehand(a, b) {
    pen();
    ink.beginPath();
    ink.moveTo(a.x, a.y);
    ink.lineTo(b.x, b.y);
    ink.stroke();
    ink.globalCompositeOperation = "source-over";
  }

  /* With Shift: level, upright or diagonal lines, squares and circles. */
  function straighten(a, b) {
    var dx = b.x - a.x, dy = b.y - a.y;
    if (tool === "line" || tool === "arrow") {
      var turn = Math.round(Math.atan2(dy, dx) / (Math.PI / 4)) * Math.PI / 4, length = Math.hypot(dx, dy);
      return { x: a.x + length * Math.cos(turn), y: a.y + length * Math.sin(turn) };
    }
    var side = Math.max(Math.abs(dx), Math.abs(dy));
    return { x: a.x + (dx < 0 ? -side : side), y: a.y + (dy < 0 ? -side : side) };
  }

  function shape(a, b) {
    pen();
    ink.beginPath();
    if (tool === "rectangle") {
      ink.rect(Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(b.x - a.x), Math.abs(b.y - a.y));
    } else if (tool === "ellipse") {
      ink.ellipse((a.x + b.x) / 2, (a.y + b.y) / 2, Math.abs(b.x - a.x) / 2, Math.abs(b.y - a.y) / 2, 0, 0, 2 * Math.PI);
    } else {
      ink.moveTo(a.x, a.y);
      ink.lineTo(b.x, b.y);
      if (tool === "arrow") {
        var turn = Math.atan2(b.y - a.y, b.x - a.x), head = 8 * scale() + 2.5 * ink.lineWidth;
        [-0.5, 0.5].forEach(function (side) {
          ink.moveTo(b.x, b.y);
          ink.lineTo(b.x - head * Math.cos(turn + side), b.y - head * Math.sin(turn + side));
        });
      }
    }
    ink.stroke();
  }

  /* Fill the area that looks the same, seen on base and drawing together. */
  function fill(at) {
    var w = layer.width, h = layer.height, x = Math.floor(at.x), y = Math.floor(at.y);
    if (x < 0 || y < 0 || x >= w || y >= h) return false;
    var seen = together().getContext("2d").getImageData(0, 0, w, h).data;
    var made = snapshot(), out = made.data, done = new Uint8Array(w * h);
    var start = 4 * (y * w + x), r = seen[start], g = seen[start + 1], b = seen[start + 2];
    var new_ = [1, 3, 5].map(function (i) { return parseInt(colour.slice(i, i + 2), 16); });
    function same(p) {
      return !done[p] && Math.abs(seen[4 * p] - r) + Math.abs(seen[4 * p + 1] - g) + Math.abs(seen[4 * p + 2] - b) < 96;
    }
    function put(p) {
      done[p] = 1;
      out[4 * p] = new_[0]; out[4 * p + 1] = new_[1]; out[4 * p + 2] = new_[2]; out[4 * p + 3] = 255;
    }
    var stack = [y * w + x];
    while (stack.length) {
      var p = stack.pop();
      if (!same(p)) continue;
      var row = p - p % w, left = p, right = p;
      while (left > row && same(left - 1)) left--;
      while (right < row + w - 1 && same(right + 1)) right++;
      for (var i = left; i <= right; i++) put(i);
      [-w, w].forEach(function (d) {
        for (var i = left; i <= right; i++) {
          var q = i + d;
          if (q >= 0 && q < w * h && same(q) && (i === left || !same(q - 1))) stack.push(q);
        }
      });
    }
    ink.putImageData(made, 0, 0);
    return true;
  }

  function together() {
    var out = document.createElement("canvas");
    out.width = layer.width;
    out.height = layer.height;
    var both = out.getContext("2d");
    both.drawImage(base, 0, 0);
    both.drawImage(layer, 0, 0);
    return out;
  }

  // -- text --------------------------------------------------------------- //
  function letterSize() { return (12 + 2 * Number(width.value)); } // on the screen

  function startText(at, event) {
    var box = sheet.getBoundingClientRect();
    typing.value = "";
    typing.style.left = event.clientX - box.left + "px";
    typing.style.top = event.clientY - box.top - letterSize() * 0.7 + "px";
    typing.style.font = "600 " + letterSize() + "px sans-serif";
    typing.style.color = colour;
    typing.at = at;
    typing.hidden = false;
    typing.focus();
  }

  function commitText() {
    if (typing.hidden) return;
    typing.hidden = true;
    var text = typing.value.trim();
    if (!text) return;
    var was = snapshot();
    ink.globalCompositeOperation = "source-over";
    ink.fillStyle = colour;
    ink.font = "600 " + letterSize() * scale() + "px sans-serif";
    ink.textBaseline = "middle";
    ink.fillText(text, typing.at.x, typing.at.y);
    remember(was);
  }

  // -- events ------------------------------------------------------------- //
  layer.addEventListener("pointerdown", function (event) {
    if (event.button || from) return;
    event.preventDefault();
    var at = place(event);
    if (!typing.hidden) { commitText(); return; }
    if (tool === "text") { startText(at, event); return; }
    if (tool === "fill") {
      var was = snapshot();
      if (fill(at)) remember(was);
      return;
    }
    layer.setPointerCapture(event.pointerId);
    from = last = at;
    before = snapshot();
    if (tool === "pencil" || tool === "brush" || tool === "eraser") freehand(at, at);
  });
  layer.addEventListener("pointermove", function (event) {
    if (!from) return;
    var at = place(event);
    if (tool === "pencil" || tool === "brush" || tool === "eraser") {
      freehand(last, at);
    } else {
      ink.putImageData(before, 0, 0);
      shape(from, event.shiftKey ? straighten(from, at) : at);
    }
    last = at;
  });
  function finish() {
    if (!from) return;
    var was = before;
    from = before = null;
    remember(was);
  }
  layer.addEventListener("pointerup", finish);
  layer.addEventListener("pointercancel", finish);

  tools.forEach(function (b) { b.addEventListener("click", function () { choose(b.dataset.tool); }); });
  swatches.forEach(function (b) { b.addEventListener("click", function () { paint(b.dataset.colour); }); });
  custom.addEventListener("input", function () { paint(custom.value); });
  undo.addEventListener("click", function () { commitText(); step(past, future); });
  redo.addEventListener("click", function () { step(future, past); });
  clear.addEventListener("click", function () {
    typing.hidden = true;
    if (!drawn()) return;
    var was = snapshot();
    ink.clearRect(0, 0, layer.width, layer.height);
    remember(was);
  });
  typing.addEventListener("blur", commitText);
  typing.addEventListener("keydown", function (event) {
    event.stopPropagation();
    if (event.key === "Enter") { event.preventDefault(); commitText(); }
    if (event.key === "Escape") { event.preventDefault(); typing.value = ""; typing.hidden = true; }
  });
  root.ownerDocument.addEventListener("keydown", function (event) {
    if (!root.offsetParent || /^(TEXTAREA|INPUT)$/.test(event.target.tagName) || !(event.ctrlKey || event.metaKey)) return;
    var key = event.key.toLowerCase();
    if (key === "z" || key === "y") {
      event.preventDefault();
      if (key === "y" || event.shiftKey) step(future, past); else step(past, future);
    }
  });

  choose(tool);
  paint(colour);

  return {
    start: function (image, w, h) {
      var shrink = Math.min(1, MAX_SIDE / Math.max(w, h));
      base.width = layer.width = Math.max(1, Math.round(w * shrink));
      base.height = layer.height = Math.max(1, Math.round(h * shrink));
      under.fillStyle = "#fff";
      under.fillRect(0, 0, base.width, base.height);
      if (image) under.drawImage(image, 0, 0, base.width, base.height);
      typing.hidden = true;
      past = [];
      future = [];
      from = null;
      changed();
    },
    drawn: function () { commitText(); return drawn(); },
    picture: function () { commitText(); return together().toDataURL("image/png"); }
  };
};
