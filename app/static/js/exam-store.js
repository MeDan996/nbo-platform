/*
 * Answers that have not reached the server yet, kept on the device, so that closing or
 * reloading the exam page does not lose them.
 *
 * Only the student's own answers are kept, never the questions. Each load of the page writes
 * its own entry, named after the student, the attempt and that load: two tabs cannot spoil each
 * other's, and another student in the same browser never gets to them. The entry is removed when
 * the server has confirmed everything. Storage can be off or full; then the exam goes on without.
 *
 * Which answer is newer is decided without any clock, from what the server knows of the last
 * change it accepted: the load of the page it came from, and its number there. An entry carries
 * `seen`, the newest change of each load that its answer builds on.
 */
window.NBO_STORE = (function () {
  "use strict";

  var PREFIX = "nbo-answers:";
  var DAY = 86400000;

  function name(user, attempt, page) { return PREFIX + user + ":" + attempt + ":" + page; }

  function names(start) {
    var found = [];
    try {
      for (var i = 0; i < localStorage.length; i++) {
        var key = localStorage.key(i);
        if (key.indexOf(start) === 0) found.push(key);
      }
    } catch (e) { /* off */ }
    return found;
  }

  function parse(raw) {
    try {
      var value = JSON.parse(raw);
      return value && Array.isArray(value.items) ? value : null;
    } catch (e) { return null; }
  }

  function remove(key) { try { localStorage.removeItem(key); } catch (e) { /* off */ } }

  /* Is the kept answer to be sent? `server` is {page, seq} of the last change it accepted.
     "arrived": it has it already. "older": somebody has changed the answer since, from another
     page or device, and this one did not know of it. */
  function judge(item, server) {
    if (!server.page) return "unsent";
    if (server.page === item.p) return server.seq >= item.n ? "arrived" : "unsent";
    return (item.seen || {})[server.page] >= server.seq ? "unsent" : "older";
  }

  /* Of two answers kept on this device by two tabs. */
  function later(a, b) {
    if (a.p === b.p) return a.n >= b.n ? a : b;
    if ((a.seen || {})[b.p] >= b.n) return a;
    if ((b.seen || {})[a.p] >= a.n) return b;
    return a.at >= b.at ? a : b;
  }

  /* What earlier loads of the page have left. `servers` is {question: {page, seq}}.
     An item without `response` carries only time. */
  function collect(user, attempt, servers) {
    var result = { answers: {}, older: {}, seconds: {}, sources: [] };
    names(name(user, attempt, "")).forEach(function (key) {
      var raw = null;
      try { raw = localStorage.getItem(key); } catch (e) { return; }
      result.sources.push({ key: key, raw: raw });
      var kept = parse(raw);
      if (!kept) return;
      kept.items.forEach(function (item) {
        var eq = item && item.exam_question_id;
        if (!servers[eq]) return;
        result.seconds[eq] = Math.max(result.seconds[eq] || 0, item.seconds_spent || 0);
        if (!item.response || typeof item.response !== "object") return;
        var verdict = judge(item, servers[eq]);
        if (verdict === "older") result.older[eq] = item;
        if (verdict !== "unsent") return;
        result.answers[eq] = result.answers[eq] ? later(result.answers[eq], item) : item;
      });
    });
    return result;
  }

  /* Another tab may have written meanwhile: then its entry stays. */
  function drop(sources) {
    sources.forEach(function (source) {
      try {
        if (localStorage.getItem(source.key) === source.raw) localStorage.removeItem(source.key);
      } catch (e) { /* off */ }
    });
  }

  /* False: this browser cannot keep them. */
  function write(user, attempt, page, end, items) {
    var key = name(user, attempt, page);
    if (!items.length) { remove(key); return true; }
    try {
      localStorage.setItem(key, JSON.stringify({ end: end, items: items }));
      return true;
    } catch (e) { return false; }
  }

  function works() {
    try {
      localStorage.setItem("nbo-test", "1");
      localStorage.removeItem("nbo-test");
      return true;
    } catch (e) { return false; }
  }

  /* The sitting is over: nothing can be sent any more. */
  function forget(user, attempt) {
    names(name(user, attempt, "")).forEach(remove);
    try { sessionStorage.removeItem("nbo-events-" + attempt); } catch (e) { /* off */ }
  }

  /* Exams of anybody that ended more than a day ago. */
  function sweep() {
    names(PREFIX).forEach(function (key) {
      var kept = null;
      try { kept = parse(localStorage.getItem(key)); } catch (e) { return; }
      if (!kept || !(kept.end > Date.now() - DAY)) remove(key);
    });
  }

  /* A page about a finished sitting says so. */
  var here = document.currentScript;
  if (here && here.dataset.finished) forget(here.dataset.user, here.dataset.finished);

  return {
    name: name, judge: judge, later: later, collect: collect, drop: drop, write: write,
    works: works, forget: forget, sweep: sweep
  };
})();
