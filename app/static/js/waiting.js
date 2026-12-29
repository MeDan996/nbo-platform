/*
 * The page of an exam that has not opened yet. It counts down and then starts the exam by itself.
 *
 * All students wait here, so it asks the server for almost nothing: how long it still is, every
 * few minutes and for everybody at another moment. At the opening each student has their own
 * delay, given by the server, so that they do not all come in the same second. The time of an
 * exam begins when it is started, so nobody loses by that.
 */
(function () {
  "use strict";
  var root = document.getElementById("waiting");
  if (!root) return;
  var texts = JSON.parse(root.dataset.strings);
  var clock = document.getElementById("waiting-clock");
  var state = document.getElementById("waiting-state");
  var delay = parseInt(root.dataset.delay, 10);
  var opensAt = performance.now() + parseInt(root.dataset.opensIn, 10);
  var starting = false, busy = false, tries = 0, offline = false, signedOut = false;
  var MINUTE = 60000, DAY = 24 * 60 * MINUTE;

  function say(key) { if (state.textContent !== texts[key]) state.textContent = texts[key]; }
  function two(n) { return (n < 10 ? "0" : "") + n; }

  function show() {
    var ms = opensAt - performance.now();
    if (ms <= 0) {
      clock.textContent = "0:00";
      if (!starting) say("now");
      if (ms <= -delay && !starting) { starting = true; start(); }
      return;
    }
    var s = Math.ceil(ms / 1000), hours = Math.floor(s / 3600);
    clock.textContent = ms > 2 * DAY
      ? texts.days.replace("{count}", Math.floor(ms / DAY))
      : (hours ? hours + ":" + two(Math.floor(s / 60) % 60) : Math.floor(s / 60)) + ":" + two(s % 60);
    say(signedOut ? "signed_out" : offline ? "offline" : ms < MINUTE ? "soon" : "ready");
  }

  function request(url, options) {
    var control = window.AbortController ? new AbortController() : null;
    var giveUp = setTimeout(function () { if (control) control.abort(); }, 40000);
    options.credentials = "same-origin";
    options.signal = control ? control.signal : undefined;
    return fetch(url, options).finally(function () { clearTimeout(giveUp); });
  }

  /* A computer that slept, or an organiser who has moved the exam. */
  function ask() {
    if (starting || busy) return;
    busy = true;
    request(root.dataset.clock, { headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) throw new Error(res.status);
        return res.json();
      })
      .then(function (data) {
        /* Once it is open here, the student's own delay is running. */
        if (!starting && data.opens_in_ms > 0) opensAt = performance.now() + data.opens_in_ms;
        else if (!starting && opensAt > performance.now()) opensAt = performance.now();
        offline = false;
        signedOut = !data.signed_in;
      })
      .catch(function () { offline = true; })
      .finally(function () { busy = false; show(); });
  }

  function plan() {
    var far = opensAt - performance.now() > DAY;
    setTimeout(function () { ask(); plan(); }, offline ? 20000 * (0.7 + Math.random() * 0.6)
      : (far ? 30 : 3) * MINUTE * (0.7 + Math.random() * 0.6));
  }

  function start() {
    say(tries ? "trying" : "now");
    request(root.dataset.start, { method: "POST", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (res.status === 401) { window.location.reload(); return null; }
        if (!res.ok) {
          var problem = new Error(res.status);
          problem.pause = parseInt(res.headers.get("Retry-After"), 10) * 1000 || 0;
          throw problem;
        }
        return res.json();
      })
      .then(function (data) {
        if (!data) return;
        if (data.redirect) { window.location.replace(data.redirect); return; }
        /* Not open yet: wait on. */
        opensAt = performance.now() + data.opens_in_ms;
        starting = false;
        tries = 0;
      })
      .catch(function (error) {
        tries++;
        say("trying");
        var pause = Math.max(error.pause || 0, Math.min(10000, 500 * Math.pow(2, tries)));
        setTimeout(start, pause * (0.6 + Math.random() * 0.8));
      });
  }

  setInterval(show, 250);
  show();
  plan();
  document.addEventListener("visibilitychange", function () { if (!document.hidden) ask(); });
  window.addEventListener("online", ask);
  window.addEventListener("offline", function () { offline = true; show(); });
  /* Coming back with the browser's Back button shows an old countdown. */
  window.addEventListener("pageshow", function (event) { if (event.persisted) window.location.reload(); });
})();
