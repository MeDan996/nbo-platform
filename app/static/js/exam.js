/*
 * Exam player.
 *
 * Design rules, in priority order:
 *  1. Never lose an answer. Every change is queued and retried until the server
 *     confirms it; the queue survives a dropped connection and is flushed again
 *     on reconnect and on page hide.
 *  2. Never trust the client clock. The countdown ticks locally for smoothness
 *     but is re-synchronised against the server's authoritative deadline, so a
 *     changed system clock or a sleeping laptop cannot buy extra time.
 *  3. Record what happened, when and on which question. Events wait in a queue
 *     like answers do, and are numbered so that a repeat is harmless. Never
 *     record what was typed, copied or pressed: only lengths and counts.
 *  4. Navigation must work offline. Every question is already in the DOM; moving
 *     between them is a class toggle, not a network request.
 */
/* Called by exam-paper.js once the questions are on the page. */
window.NBO_EXAM = function (openedAt) {
  "use strict";

  var root = document.getElementById("exam-root");
  if (!root) return;

  var ATTEMPT = root.dataset.attemptId;
  var BASE = "/survival/attempt/" + ATTEMPT;
  var STRINGS = JSON.parse(root.dataset.strings || "{}");

  var cards = Array.prototype.slice.call(document.querySelectorAll("[data-question-card]"));
  var gridButtons = Array.prototype.slice.call(document.querySelectorAll("[data-grid-btn]"));
  var timerEl = document.getElementById("timer");
  var saveEl = document.getElementById("save-state");
  var saveLabel = document.getElementById("save-label");
  var current = 0;
  /* The page came at `openedAt`; getting the questions took a while since then. */
  var remaining = parseInt(root.dataset.remaining || "0", 10) - Math.round((Date.now() - openedAt) / 1000);
  var submitted = false;
  var unloading = false;

  /* ---------------------------------------------------------------- utils */
  function t(key, fallback) { return STRINGS[key] || fallback || key; }

  function toast(message, isError) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "toast" + (isError ? " err" : "");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.remove(); }, 4000);
  }

  /* ----------------------------------------------------------------- sending */
  /* One request carries the answers and events that have not arrived yet, and brings back
     the time left. A changed answer goes at once; without one, there is a sign of life about
     every half minute, for each student at another moment. */
  var pending = {};      /* newest state of each question that is not safe yet */
  var saves = 0;         /* numbers the states, so that a late request cannot undo a newer one */
  var busy = false;
  var failures = 0;
  var notBefore = 0;     /* after a failure: wait until then */
  var timer = null;
  var SIGN_OF_LIFE = 30000;

  function setSaveState(state) {
    if (!saveEl) return;
    saveEl.classList.remove("is-saving", "is-error");
    if (state === "saving") {
      saveEl.classList.add("is-saving");
      if (saveLabel) saveLabel.textContent = t("saving", "Saving…");
    } else if (state === "signed_out") {
      saveEl.classList.add("is-error");
      if (saveLabel) saveLabel.textContent = t("signed_out");
    } else if (state === "error") {
      saveEl.classList.add("is-error");
      if (saveLabel) saveLabel.textContent = t("save_failed", "Retrying…");
    } else if (saveLabel) {
      saveLabel.textContent = t("saved", "Saved");
    }
  }

  function queue(examQuestionId, payload) {
    /* Always a new object: send() recognises an edit made while the previous state was on
       its way by the entry no longer being the one it sent. */
    pending[examQuestionId] = Object.assign({}, pending[examQuestionId], payload, {
      exam_question_id: parseInt(examQuestionId, 10), p: pageId, n: ++saves
    });
    if (failures === 0) setSaveState("saving");
    send();
  }

  function plan(ms) {
    clearTimeout(timer);
    timer = setTimeout(function () { send(); }, ms);
  }

  /* `last` sends even if a request is on its way: the page may be about to disappear. */
  function send(last) {
    if (submitted || (busy && !last)) return;
    var wait = notBefore - Date.now();
    if (wait > 0 && !last) { plan(wait); return; }

    var keys = Object.keys(pending).slice(0, 40);
    var sent = keys.map(function (key) { return pending[key]; });
    var batch = events.slice(0, 100);
    var body = JSON.stringify({ answers: sent, events: batch });
    var headers = {
      "Content-Type": "application/json",
      "X-NBO-Fingerprint": window.NBO_FINGERPRINT || ""
    };
    /* A server that is full answers these another time. */
    if (!sent.length && !last) headers["X-NBO-Can-Wait"] = "1";
    var control = window.AbortController ? new AbortController() : null;
    var giveUp = setTimeout(function () { if (control) control.abort(); }, 40000);
    busy = true;

    fetch(BASE + "/sync", {
      method: "POST", headers: headers, body: body, credentials: "same-origin",
      signal: control ? control.signal : undefined,
      /* Lets the request outlive the page. Browsers allow it only for small ones. */
      keepalive: new Blob([body]).size < 60000
    }).then(function (res) {
      if (res.status === 409) {
        return res.json().then(function (data) {
          submitted = true;
          window.location.href = data.redirect || BASE + "/result";
        });
      }
      if (!res.ok) {
        var problem = new Error("sync: " + res.status);
        problem.signedOut = res.status === 401;
        problem.pause = parseInt(res.headers.get("Retry-After"), 10) * 1000 || 0;
        throw problem;
      }
      return res.json().then(function (data) {
        failures = 0;
        notBefore = 0;
        var settled = data.saved.concat(data.refused);
        keys.forEach(function (key, i) {
          /* Only if it was not edited again meanwhile. */
          if (pending[key] === sent[i] && settled.indexOf(sent[i].exam_question_id) >= 0) delete pending[key];
        });
        events = events.filter(function (e) { return batch.indexOf(e) < 0; });
        keepEvents();
        remaining = data.seconds_remaining;
        setClock(data.elapsed_ms);
      });
    }).catch(function (error) {
      failures++;
      /* 0.8 s, 1.6 s ... 15 s; not everybody at the same moment. */
      var pause = Math.max(error.pause || 0, Math.min(15000, 400 * Math.pow(2, Math.min(failures, 6))));
      notBefore = Date.now() + pause * (0.7 + Math.random() * 0.6);
      if (error.signedOut) {
        setSaveState("signed_out");
        /* Now and then, not at every attempt. */
        if (failures % 4 === 1) toast(t("signed_out"), true);
      } else if (Object.keys(pending).length) setSaveState("error");
    }).finally(function () {
      clearTimeout(giveUp);
      busy = false;
      if (submitted) return;
      var open = Object.keys(pending).length;
      if (!open && failures === 0) setSaveState("saved");
      if (open || events.length >= 100) plan(Math.max(0, notBefore - Date.now()));
      else plan(Math.max(notBefore - Date.now(), SIGN_OF_LIFE * (0.8 + Math.random() * 0.4)));
    });
  }

  window.addEventListener("online", function () { notBefore = 0; failures = 0; send(); });

  /* ------------------------------------------------------------- answering */
  function responseFor(card) {
    var response = {};
    var type = card.dataset.questionType;

    if (type === "numeric") {
      var num = card.querySelector("[data-numeric]");
      response.value = num && num.value !== "" ? parseFloat(num.value) : null;
    } else if (type === "short_text" || type === "open_response") {
      var text = card.querySelector("[data-text]");
      response.text = text ? text.value : "";
    } else if (type === "mcq_single" || type === "mcq_multi") {
      card.querySelectorAll("[data-choice]").forEach(function (input) {
        response[input.dataset.statementId] = input.checked;
      });
    } else {
      card.querySelectorAll("[data-statement]").forEach(function (row) {
        var pressed = row.querySelector('.tf-btn[aria-pressed="true"]');
        response[row.dataset.statementId] = pressed ? pressed.dataset.value === "true" : null;
      });
    }
    return response;
  }

  function isAnswered(card) {
    var r = responseFor(card);
    if ("text" in r) return String(r.text || "").trim() !== "";
    if ("value" in r) return r.value !== null && !isNaN(r.value);
    /* An empty choice box is false, which is not an answer. */
    var choice = card.dataset.questionType.indexOf("mcq") === 0;
    return Object.keys(r).some(function (k) { return choice ? r[k] === true : r[k] !== null; });
  }

  function syncCard(card) {
    var index = parseInt(card.dataset.index, 10) - 1;
    var button = gridButtons[index];
    if (button) button.classList.toggle("answered", isAnswered(card));

    card.querySelectorAll("[data-statement]").forEach(function (row) {
      row.classList.toggle("is-answered", !!row.querySelector('.tf-btn[aria-pressed="true"]'));
    });
    card.querySelectorAll("[data-choice]").forEach(function (input) {
      var label = input.closest(".choice");
      if (label) label.classList.toggle("is-selected", input.checked);
    });
  }

  function persist(card) {
    syncCard(card);
    countAnswered();
    queue(card.dataset.examQuestionId, {
      response: responseFor(card),
      seconds_spent: secondsOn(card),
      flagged: card.dataset.flagged === "1"
    });
  }

  /* True/false buttons */
  document.addEventListener("click", function (event) {
    var button = event.target.closest(".tf-btn");
    if (button) {
      var row = button.closest("[data-statement]");
      var wasPressed = button.getAttribute("aria-pressed") === "true";
      row.querySelectorAll(".tf-btn").forEach(function (b) {
        b.setAttribute("aria-pressed", "false");
      });
      button.setAttribute("aria-pressed", wasPressed ? "false" : "true");
      if (wasPressed) emit("statement_cleared", {}, row);
      else emit("statement_answered", { value: button.dataset.value === "true" }, row);
      persist(button.closest("[data-question-card]"));
      return;
    }

    var clear = event.target.closest(".tf-clear");
    if (clear) {
      var clearRow = clear.closest("[data-statement]");
      if (clearRow.querySelector('.tf-btn[aria-pressed="true"]')) {
        emit("statement_cleared", {}, clearRow);
      }
      clearRow.querySelectorAll(".tf-btn").forEach(function (b) {
        b.setAttribute("aria-pressed", "false");
      });
      persist(clear.closest("[data-question-card]"));
      return;
    }

    var flagBtn = event.target.closest("[data-flag]");
    if (flagBtn) {
      var card = flagBtn.closest("[data-question-card]");
      var next = card.dataset.flagged === "1" ? "0" : "1";
      card.dataset.flagged = next;
      flagBtn.setAttribute("aria-pressed", next === "1" ? "true" : "false");
      var idx = parseInt(card.dataset.index, 10) - 1;
      if (gridButtons[idx]) gridButtons[idx].classList.toggle("flagged", next === "1");
      persist(card);
    }
  });

  document.addEventListener("change", function (event) {
    var card = event.target.closest("[data-question-card]");
    if (card && event.target.matches("[data-choice]")) {
      emit("statement_answered", { value: event.target.checked }, event.target);
      persist(card);
    }
  });

  var textTimer = null;
  document.addEventListener("input", function (event) {
    var card = event.target.closest("[data-question-card]");
    if (!card) return;
    if (!event.target.matches("[data-text], [data-numeric]")) return;
    clearTimeout(textTimer);
    var length = event.target.value.length;
    textTimer = setTimeout(function () {
      emit("text_changed", { length: length }, card);
      persist(card);
    }, 700);
  });

  /* ------------------------------------------------------ time on a question */
  /* A running total for each question over all visits, in milliseconds, which
     continues from what the server has. It stands still while the page is hidden. */
  var totals = {};
  var counting = !document.hidden;
  var countedAt = performance.now();
  var visits = {};
  var enteredTotal = 0;
  var shown = false;
  cards.forEach(function (card) {
    totals[card.dataset.examQuestionId] = (parseInt(card.dataset.seconds, 10) || 0) * 1000;
  });

  function count() {
    var now = performance.now();
    if (counting && shown) totals[cards[current].dataset.examQuestionId] += now - countedAt;
    countedAt = now;
  }

  function secondsOn(card) {
    count();
    return Math.round(totals[card.dataset.examQuestionId] / 1000);
  }

  function enterQuestion() {
    count();
    shown = true;
    var id = cards[current].dataset.examQuestionId;
    visits[id] = (visits[id] || 0) + 1;
    enteredTotal = totals[id];
    emit("question_shown", { visit: visits[id] });
  }

  function leaveQuestion() {
    if (!shown) return;
    var card = cards[current];
    count();
    var ms = Math.round(totals[card.dataset.examQuestionId] - enteredTotal);
    emit("question_left", { ms: ms });
    persist(card);
    shown = false;
  }

  /* ------------------------------------------------------------ navigation */
  function show(index) {
    if (index < 0 || index >= cards.length) return;
    leaveQuestion();

    cards.forEach(function (card, i) { card.hidden = i !== index; });
    gridButtons.forEach(function (button, i) {
      button.classList.toggle("current", i === index);
      button.setAttribute("aria-current", i === index ? "true" : "false");
    });
    current = index;
    enterQuestion();
    window.scrollTo({ top: 0, behavior: "instant" in window ? "instant" : "auto" });

  }

  gridButtons.forEach(function (button, index) {
    button.addEventListener("click", function () { show(index); });
  });
  /* Every card has its own pair of buttons. */
  cards.forEach(function (card, index) {
    var prev = card.querySelector("[data-nav-prev]");
    var next = card.querySelector("[data-nav-next]");
    prev.disabled = index === 0;
    next.disabled = index === cards.length - 1;
    prev.addEventListener("click", function () { show(index - 1); });
    next.addEventListener("click", function () { show(index + 1); });
  });

  document.addEventListener("keydown", function (event) {
    if (event.target.matches("input, textarea, select")) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "ArrowLeft") show(current - 1);
    if (event.key === "ArrowRight") show(current + 1);
  });

  function countAnswered() {
    var answered = document.getElementById("count-answered");
    if (answered) answered.textContent = cards.filter(isAnswered).length;
  }

  /* ----------------------------------------------------------------- clock */
  function renderTimer() {
    if (!timerEl) return;
    var value = Math.max(0, remaining);
    var h = Math.floor(value / 3600);
    var m = Math.floor((value % 3600) / 60);
    var s = value % 60;
    timerEl.textContent =
      (h > 0 ? h + ":" + String(m).padStart(2, "0") : String(m)) +
      ":" + String(s).padStart(2, "0");

    timerEl.classList.toggle("warn", value <= 900 && value > 300);
    timerEl.classList.toggle("danger", value <= 300);
  }

  var warned = {};
  function maybeWarn() {
    [900, 300, 60].forEach(function (mark) {
      if (remaining <= mark && !warned[mark]) {
        warned[mark] = true;
        toast(t("time_warning_" + mark, Math.round(mark / 60) + " min remaining"));
      }
    });
  }

  setInterval(function () {
    if (submitted) return;
    remaining -= 1;
    renderTimer();
    maybeWarn();
    if (remaining <= 0) autoSubmit();
  }, 1000);
  renderTimer();

  function autoSubmit() {
    if (submitted) return;
    toast(t("time_up", "Time is up."), true);
    finish();
  }

  /* ---------------------------------------------------------- event stream */
  /* Kinds that say in detail how a student worked. Not recorded for practice. */
  var DETAIL = {
    question_shown: 1, question_left: 1, statement_answered: 1, statement_cleared: 1,
    text_changed: 1, activity: 1
  };
  var keepsDetail = root.dataset.detail === "1";
  var STORE = "nbo-events-" + ATTEMPT;
  var pageId = (Math.random().toString(36) + Math.random().toString(36)).replace(/0\./g, "").slice(0, 12);
  var seq = 0;
  var events = [];

  /* Events a reload interrupted are still waiting in this tab. */
  try { events = JSON.parse(sessionStorage.getItem(STORE)) || []; } catch (e) { events = []; }

  /* Milliseconds since the attempt started. The server corrects it: a computer's
     clock can be changed, and stands still in some browsers while it sleeps. */
  var clockBase = parseInt(root.dataset.elapsedMs || "0", 10) - openedAt;
  function setClock(serverMs) {
    if (typeof serverMs !== "number") return;
    if (Math.abs(serverMs - clockBase - Date.now()) > 2000) clockBase = serverMs - Date.now();
  }

  function keepEvents() {
    try { sessionStorage.setItem(STORE, JSON.stringify(events)); } catch (e) { /* full or off */ }
  }

  function emit(kind, data, where) {
    if (submitted || (DETAIL[kind] && !keepsDetail)) return;
    var card = where && where.closest ? where.closest("[data-question-card]") : cards[current];
    var statement = where && where.closest ? where.closest("[data-statement-id]") : null;
    events.push({
      p: pageId, n: seq++, k: kind,
      ms: Math.max(0, clockBase + Date.now()),
      q: card ? parseInt(card.dataset.examQuestionId, 10) : null,
      s: statement ? parseInt(statement.dataset.statementId, 10) : null,
      d: data || {}
    });
    if (events.length > 5000) events.shift();
    keepEvents();
  }

  window.addEventListener("online", function () { emit("network_back"); });
  window.addEventListener("offline", function () { emit("network_drop"); });

  /* -------------------------------------------------------- away from the page */
  window.addEventListener("blur", function () { emit("window_blur"); });
  window.addEventListener("focus", function () { emit("window_focus"); });

  document.addEventListener("visibilitychange", function () {
    count();
    counting = !document.hidden;
    if (unloading) return;
    if (document.hidden) {
      noteActivity();
      emit("tab_hidden");
      if (shown) persist(cards[current]);
      send(true);
    } else {
      emit("tab_visible");
      notBefore = 0;
      send();
    }
  });

  window.addEventListener("pagehide", function () {
    if (submitted) return;
    unloading = true;
    noteActivity();
    if (shown) persist(cards[current]);
    emit("page_close");
    send(true);
  });
  /* The browser can bring a page back as it was, also one that failed to submit. */
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    unloading = submitted = false;
    count();
    counting = !document.hidden;
    if (!shown) enterQuestion();
    emit("page_open");
    busy = false;
    send();
  });

  /* ----------------------------------------------------------------- activity */
  /* How much was done in each 15 seconds, never what: no keys, no positions. */
  var did = {};
  function tally(name) { return function () { did[name] = (did[name] || 0) + 1; }; }
  [["pointermove", "pointer"], ["pointerdown", "pointer"], ["touchstart", "touch"],
   ["scroll", "scroll"], ["keydown", "keys"]].forEach(function (pair) {
    document.addEventListener(pair[0], tally(pair[1]), { passive: true, capture: true });
  });
  function noteActivity() {
    if (Object.keys(did).length) emit("activity", did);
    did = {};
  }
  setInterval(noteActivity, 15000);

  /* ------------------------------------------------------------ other signals */
  document.addEventListener("paste", function (event) {
    if (!event.target.closest || !event.target.closest("[data-text], [data-numeric]")) return;
    var text = (event.clipboardData && event.clipboardData.getData("text")) || "";
    emit("paste", { length: text.length }, event.target);
  });
  document.addEventListener("copy", function () {
    emit("copy", { length: String(window.getSelection() || "").length });
  });
  document.addEventListener("contextmenu", function () { emit("context_menu"); });

  /* Width only: a phone changes the height each time its keyboard opens. */
  var width = window.innerWidth;
  var resizeTimer = null;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      if (window.innerWidth === width) return;
      width = window.innerWidth;
      emit("resize", { w: width, h: window.innerHeight });
    }, 1000);
  });

  /* -------------------------------------------------------------- full screen */
  /* Browsers enter full screen only after a click, so the student is asked. Where
     it is impossible (iPhones) or refused, the exam goes on and this is recorded:
     nobody should lose an exam to their browser. */
  var gate = document.getElementById("fullscreen-gate");
  function withoutFullscreen(reason) {
    emit("fullscreen_unavailable", { reason: reason });
    gate.hidden = true;
    gate = null;
  }
  document.addEventListener("fullscreenchange", function () {
    var inside = !!document.fullscreenElement;
    if (submitted || unloading) return;
    emit(inside ? "fullscreen_enter" : "fullscreen_exit");
    if (gate) gate.hidden = inside;
  });
  function askFullscreen() {
    if (!gate) return;
    if (!document.fullscreenEnabled) { withoutFullscreen("unsupported"); return; }
    gate.hidden = false;
    gate.querySelector("button").addEventListener("click", function () {
      document.documentElement.requestFullscreen().catch(function () {
        if (gate) withoutFullscreen("refused");
      });
    });
  }

  window.addEventListener("beforeunload", function (event) {
    if (submitted) return;
    send();
    if (Object.keys(pending).length) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  /* ---------------------------------------------------------------- submit */
  var submitBtn = document.getElementById("submit-btn");
  var modal = document.getElementById("submit-modal");
  if (submitBtn && modal) {
    submitBtn.addEventListener("click", function () {
      var unanswered = cards.filter(function (c) { return !isAnswered(c); }).length;
      var note = document.getElementById("submit-unanswered");
      if (note) {
        note.textContent = note.dataset.template.replace("{unanswered}", unanswered);
        note.hidden = unanswered === 0;
      }
      modal.hidden = false;
    });
    modal.addEventListener("click", function (event) {
      if (event.target === modal || event.target.closest("[data-modal-close]")) {
        modal.hidden = true;
      }
    });
    var confirmBtn = document.getElementById("submit-confirm");
    if (confirmBtn) {
      confirmBtn.addEventListener("click", function () {
        finish();
      });
    }
  }

  /* The form takes along everything that has not reached the server yet, so the
     last answer and the last events cannot be overtaken by the submission. */
  function finish() {
    if (submitted) return;
    leaveQuestion();
    noteActivity();
    var form = document.getElementById("submit-form");
    var field = form.querySelector("[name=payload]");
    field.value = JSON.stringify({
      answers: Object.keys(pending).map(function (key) { return pending[key]; }),
      events: events.slice(-500)
    });
    submitted = true;
    form.submit();
  }

  /* ------------------------------------------------------------------ init */
  cards.forEach(syncCard);
  emit("page_open", {
    screen: (window.NBO_DEVICE || {}).screen || "",
    tz: new Date().getTimezoneOffset()
  });
  if (document.hidden) emit("tab_hidden");
  show(0);
  askFullscreen();

  /* The pictures of the other questions, one after the other, so that moving on works
     without a connection. */
  var pictures = Array.prototype.slice.call(document.querySelectorAll("[data-question-card] img"));
  setTimeout(function fetchNext() {
    var picture = pictures.shift();
    if (!picture) return;
    if (picture.complete && picture.naturalWidth) { fetchNext(); return; }
    var copy = new Image();
    copy.onload = copy.onerror = fetchNext;
    copy.src = picture.src;
  }, 3000);
  countAnswered();
  send();
};
