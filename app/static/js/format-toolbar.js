/* Formatting buttons for the question editor. They write the same marks an
   author can type by hand (see app/services/markup.py) into the text box that
   was used last. Pressing a button again takes the mark off. */
(function () {
  var bar = document.querySelector("[data-format-bar]");
  var form = document.getElementById("question-form");
  if (!bar || !form) return;

  var MARKS = {
    bold: ["**", "**"],
    italic: ["*", "*"],
    underline: ["<u>", "</u>"],
    strikethrough: ["~~", "~~"],
    subscript: ["~", "~"],
    superscript: ["^", "^"],
    code: ["`", "`"]
  };
  var SHORTCUTS = { KeyB: "bold", KeyI: "italic", KeyU: "underline" };
  var LIST = /^(\s*)([-*+]|\d+[.)])\s+/;
  var LINE_START = /^\s*(?:(?:[-*+]|\d+[.)]|#{1,4}|>)\s+)?/;
  var last = null;

  form.addEventListener("focusin", function (event) {
    if (event.target.tagName === "TEXTAREA") last = event.target;
  });

  /* The box used last, or the question text when that one is not on screen. */
  function target() {
    if (last && last.offsetParent) return last;
    return Array.prototype.filter.call(form.querySelectorAll("textarea.stem"), function (box) {
      return box.offsetParent;
    })[0];
  }

  /* insertText keeps the browser's undo history; setRangeText is the fallback. */
  function write(box, start, end, text, from, to) {
    box.focus();
    box.setSelectionRange(start, end);
    if (!document.execCommand || !document.execCommand("insertText", false, text)) {
      box.setRangeText(text, start, end, "end");
    }
    box.setSelectionRange(from, to);
  }

  function run(text, index, step, mark) {
    var n = 0;
    while (text.charAt(index + n * step) === mark) n++;
    return n;
  }

  /* Is the text between start and end already inside this mark? `*` and `~`
     also make up longer marks, so for those the whole run is counted. */
  function isWrapped(text, start, end, open, close) {
    if (open.length > 1 && open.charAt(0) === "<") {
      return text.slice(start - open.length, start) === open &&
             text.slice(end, end + close.length) === close;
    }
    var mark = open.charAt(0);
    var before = run(text, start - 1, -1, mark);
    var after = run(text, end, 1, mark);
    if (open.length === 2) return before >= 2 && after >= 2;
    return before % 2 === 1 && after % 2 === 1;
  }

  /* The part of one line that a mark should go around: no list bullet and no
     spaces at either end. */
  function core(line) {
    var start = LINE_START.exec(line)[0].length;
    var end = line.replace(/\s+$/, "").length;
    return [Math.min(start, end), end];
  }

  /* Markers that were selected along with the text count as being around it. */
  function inner(text, start, end, open, close) {
    var part = text.slice(start, end);
    if (part.length > open.length + close.length &&
        part.indexOf(open) === 0 && part.slice(-close.length) === close &&
        part.slice(open.length, -close.length).indexOf(open) === -1) {
      return [start + open.length, end - close.length];
    }
    return [start, end];
  }

  function toggleMark(box, open, close) {
    var value = box.value, start = box.selectionStart, end = box.selectionEnd;

    if (start === end) {
      if (value.slice(start - open.length, start) === open && value.slice(end, end + close.length) === close) {
        write(box, start - open.length, end + close.length, "", start - open.length, start - open.length);
      } else {
        write(box, start, end, open + close, start + open.length, start + open.length);
      }
      return;
    }

    var picked = value.slice(start, end);
    if (picked.indexOf("\n") === -1) {
      var at = core(picked);
      var span = inner(value, start + at[0], start + at[1], open, close);
      var from = span[0], to = span[1];
      if (from === to) return;
      var text = value.slice(from, to);
      if (isWrapped(value, from, to, open, close)) {
        write(box, from - open.length, to + close.length, text, from - open.length, to - open.length);
      } else {
        write(box, from, to, open + text + close, from + open.length, to + open.length);
      }
      return;
    }

    /* A mark cannot cross paragraphs or list items, so each line gets its own.
       Table rows are left alone: a mark around one would break the table. */
    var lines = picked.split("\n").map(function (line) {
      var at = core(line);
      var span = inner(line, at[0], at[1], open, close);
      var skip = span[0] === span[1] || line.trim().charAt(0) === "|";
      return { line: line, from: span[0], to: span[1], skip: skip,
               on: !skip && isWrapped(line, span[0], span[1], open, close) };
    });
    var remove = lines.every(function (l) { return l.skip || l.on; });
    var result = lines.map(function (l) {
      if (l.skip || (l.on && !remove)) return l.line;
      if (remove) {
        return l.line.slice(0, l.from - open.length) + l.line.slice(l.from, l.to) +
               l.line.slice(l.to + close.length);
      }
      return l.line.slice(0, l.from) + open + l.line.slice(l.from, l.to) + close + l.line.slice(l.to);
    }).join("\n");
    write(box, start, end, result, start, start + result.length);
  }

  function toggleList(box, numbered) {
    var value = box.value, start = box.selectionStart, end = box.selectionEnd;
    if (end > start && value.charAt(end - 1) === "\n") end--;
    var from = start === 0 ? 0 : value.lastIndexOf("\n", start - 1) + 1;
    var to = value.indexOf("\n", end);
    if (to === -1) to = value.length;

    var lines = value.slice(from, to).split("\n");
    var filled = lines.filter(function (line) { return line.trim(); });
    var remove = filled.length > 0 && filled.every(function (line) {
      var found = LIST.exec(line);
      return found && /\d/.test(found[2]) === numbered;
    });
    var count = 0;
    var result = lines.map(function (line) {
      if (!line.trim() && lines.length > 1) return line;
      var bare = line.replace(LIST, "$1");
      if (remove) return bare;
      count++;
      return (numbered ? count + ". " : "- ") + bare;
    }).join("\n");
    var caret = from + result.length;
    write(box, from, to, result, lines.length > 1 ? from : caret, caret);
  }

  function apply(name) {
    var box = target();
    if (!box) return;
    box.focus();
    if (name === "bullets" || name === "numbers") toggleList(box, name === "numbers");
    else toggleMark(box, MARKS[name][0], MARKS[name][1]);
  }

  /* Keep the selection in the text box while a button is pressed. */
  bar.addEventListener("mousedown", function (event) { event.preventDefault(); });
  bar.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-format]");
    if (button) apply(button.dataset.format);
  });
  form.addEventListener("keydown", function (event) {
    if (event.target.tagName !== "TEXTAREA" || !(event.ctrlKey || event.metaKey)) return;
    if (event.altKey || event.shiftKey || !SHORTCUTS[event.code]) return;
    event.preventDefault();
    last = event.target;
    apply(SHORTCUTS[event.code]);
  });
})();
