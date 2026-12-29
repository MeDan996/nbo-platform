/*
 * Exam player.
 *
 * Design rules, in priority order:
 *  1. Never lose an answer. Every change is queued and retried until the server
 *     confirms it; the queue survives a dropped connection and is flushed again
 *     on reconnect and on page hide. It is also kept on the device
 *     (exam-store.js), so that it survives a reload.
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
window.NBO_EXAM = function (openedAt, data, fill) {
  "use strict";

  var root = document.getElementById("exam-root");
  if (!root) return;

  var ATTEMPT = root.dataset.attemptId;
  var USER = root.dataset.userId;
  var BASE = "/survival/attempt/" + ATTEMPT;
  var STRINGS = JSON.parse(root.dataset.strings || "{}");

  var cards = Array.prototype.slice.call(document.querySelectorAll("[data-question-card]"));
  var gridButtons = Array.prototype.slice.call(document.querySelectorAll("[data-grid-btn]"));
  var timerEl = document.getElementById("timer");
  var saveEl = document.getElementById("save-state");
  var saveLabel = document.getElementById("save-label");
  var current = 0;
  /* The page came at `openedAt`; getting the questions took a while since then. */
  var remaining, endsAt;
  setRemaining(parseInt(root.dataset.remaining || "0", 10) - Math.round((Date.now() - openedAt) / 1000));
  var submitted = false;   /* the server has closed the sitting */
  var finishing = false;   /* the student, or the end of the time, has asked for that */
  var unloading = false;

  /* ---------------------------------------------------------------- utils */
  function t(key, fallback) { return STRINGS[key] || fallback || key; }

  /* Measured on a clock that nobody can set. Counting the ticks of a timer would show too much
     time after a phone was locked without a connection. */
  function setRemaining(seconds) {
    remaining = seconds;
    endsAt = performance.now() + seconds * 1000;
  }

  function toast(message, isError, ms) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "toast" + (isError ? " err" : "");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.remove(); }, ms || 4000);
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
  var pageId = (Math.random().toString(36) + Math.random().toString(36)).replace(/0\./g, "").slice(0, 12);

  /* What is kept on the device besides: when an answer was changed, and which changes it builds
     on ({load of the page: number}), see exam-store.js. */
  var store = window.NBO_STORE;
  var changedAt = {};
  var seen = {};
  var last = {};         /* the state of each question that was put into the queue last */
  var storeWorks = store.works();

  function keepAnswers() {
    storeWorks = store.write(USER, ATTEMPT, pageId, Date.now() + remaining * 1000,
      Object.keys(pending).map(function (key) {
        return Object.assign({}, pending[key], { at: changedAt[key] || 0, seen: seen[key] });
      }));
  }

  /* Another tab with this exam has taken over what this one had kept, and sends it. */
  window.addEventListener("storage", function (event) {
    if (event.key !== store.name(USER, ATTEMPT, pageId) || event.newValue !== null) return;
    var taken = [];
    try { taken = JSON.parse(event.oldValue).items; } catch (e) { return; }
    taken.forEach(function (item) {
      var mine = pending[item.exam_question_id];
      if (mine && mine.p === item.p && mine.n === item.n) delete pending[item.exam_question_id];
    });
    if (!hasAnswers()) showOffline(false);
  });

  function hasAnswers() {
    return Object.keys(pending).some(function (key) { return "response" in pending[key]; });
  }

  var offlineNote = document.getElementById("offline-note");
  function showOffline(yes) {
    if (yes) offlineNote.textContent = t(storeWorks ? "offline_kept" : "offline_unsafe");
    offlineNote.hidden = !yes;
  }

  /* What organisers say during the exam: announcements, and more time. */
  var noticeBox = document.getElementById("exam-notices");
  var extra = 0;
  var closed = {};   /* announcements the student has read */
  var HEARD = "nbo-heard-" + ATTEMPT;
  try { closed = JSON.parse(sessionStorage.getItem(HEARD)) || {}; } catch (e) { closed = {}; }

  function notice(id, text) {
    var row = noticeBox.querySelector('[data-notice="' + id + '"]');
    if (!row) {
      row = document.createElement("div");
      row.className = "exam-notice";
      row.dataset.notice = id;
      row.appendChild(document.createElement("span"));
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = "×";
      button.setAttribute("aria-label", t("close"));
      button.addEventListener("click", function () {
        row.remove();
        closed[id] = 1;
        try { sessionStorage.setItem(HEARD, JSON.stringify(closed)); } catch (e) { /* off */ }
      });
      row.appendChild(button);
      noticeBox.appendChild(row);
    }
    if (row.firstChild.textContent !== text) row.firstChild.textContent = text;
  }

  function hear(data) {
    if (typeof data.extra === "number" && data.extra !== extra) {
      var more = data.extra - extra;
      extra = data.extra;
      notice("time" + extra, more > 0 ? t("more_time").replace("{count}", more) : t("less_time"));
    }
    if (!data.notices) return;
    var language = document.documentElement.lang;
    var now = {};
    data.notices.forEach(function (n) {
      now[n.id] = 1;
      if (!closed[n.id]) notice(n.id, n.texts[language] || n.texts.ru || n.texts.ky || n.texts.en);
    });
    /* Withdrawn ones go away. */
    noticeBox.querySelectorAll("[data-notice]").forEach(function (row) {
      var id = row.dataset.notice;
      if (id.indexOf("time") !== 0 && !now[id]) row.remove();
    });
  }
  extra = data.extra || 0;
  hear(data);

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
    if (submitted) return;
    /* Always a new object: send() recognises an edit made while the previous state was on
       its way by the entry no longer being the one it sent. */
    pending[examQuestionId] = Object.assign({}, pending[examQuestionId], payload, {
      exam_question_id: parseInt(examQuestionId, 10), p: pageId, n: ++saves
    });
    keepAnswers();
    if (failures === 0) setSaveState("saving");
    send();
  }

  function plan(ms) {
    clearTimeout(timer);
    timer = setTimeout(function () { send(); }, ms);
  }

  /* `leaving` sends even if a request is on its way: the page may be about to disappear. */
  function send(leaving) {
    if (submitted || ((busy || finishing) && !leaving)) return;
    var wait = notBefore - Date.now();
    if (wait > 0 && !leaving) { plan(wait); return; }

    var keys = Object.keys(pending).slice(0, 40);
    var sent = keys.map(function (key) { return pending[key]; });
    var batch = events.slice(0, 100);
    var body = JSON.stringify({ answers: sent, events: batch });
    var headers = {
      "Content-Type": "application/json",
      "X-NBO-Fingerprint": window.NBO_FINGERPRINT || ""
    };
    /* A server that is full answers these another time. */
    if (!sent.length && !leaving) headers["X-NBO-Can-Wait"] = "1";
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
          leaveFor(data.redirect || BASE + "/result");
        });
      }
      if (!res.ok) {
        var problem = new Error("sync: " + res.status);
        /* 403: another student has signed in in this browser. */
        problem.signedOut = res.status === 401 || res.status === 403;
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
        keepAnswers();
        showOffline(false);
        events = events.filter(function (e) { return batch.indexOf(e) < 0; });
        keepEvents();
        setRemaining(data.seconds_remaining);
        hear(data);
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
      } else if (hasAnswers() || !navigator.onLine) {
        setSaveState("error");
        /* Not for one lost request. */
        if (failures > 1 || !navigator.onLine) showOffline(true);
      }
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

  function stateOf(card) {
    return { response: responseFor(card), flagged: card.dataset.flagged === "1" };
  }

  /* Without a change only the time is sent: this page may show an old answer, because the
     student has gone on in another tab. */
  function persist(card) {
    syncCard(card);
    countAnswered();
    var id = card.dataset.examQuestionId;
    var state = stateOf(card);
    var text = JSON.stringify(state);
    if (text === last[id]) state = {};
    else { last[id] = text; changedAt[id] = Date.now(); }
    state.seconds_spent = secondsOn(card);
    queue(id, state);
  }

  /* Puts back what an earlier load of this page could not send. */
  function restore() {
    var cardOf = {}, servers = {}, entries = {};
    cards.forEach(function (card) { cardOf[card.dataset.examQuestionId] = card; });
    data.order.forEach(function (entry) {
      if (!cardOf[entry.eq]) return;
      entries[entry.eq] = entry;
      servers[entry.eq] = { page: entry.page, seq: entry.seq };
      seen[entry.eq] = {};
      if (entry.page) seen[entry.eq][entry.page] = entry.seq;
      last[entry.eq] = JSON.stringify(stateOf(cardOf[entry.eq]));
    });
    var kept = store.collect(USER, ATTEMPT, servers);
    var back = [], older = [];
    function number(eq) { return parseInt(cardOf[eq].dataset.index, 10); }

    Object.keys(kept.seconds).forEach(function (eq) {
      var item = kept.answers[eq];
      var card = cardOf[eq];
      var seconds = Math.max(kept.seconds[eq], entries[eq].seconds || 0);
      if (!item) {
        card.dataset.seconds = seconds;
        /* An answer that differs from the newer one: the student should know. */
        var old = kept.older[eq];
        if (old && JSON.stringify(old.response) !== JSON.stringify(responseFor(card))) older.push(number(eq));
        if (seconds > entries[eq].seconds) {
          pending[eq] = { exam_question_id: +eq, seconds_spent: seconds, p: pageId, n: ++saves };
        }
        return;
      }
      fill(card, { response: item.response, flagged: item.flagged, seconds: seconds });
      var button = gridButtons[number(eq) - 1];
      if (button) button.classList.toggle("flagged", !!item.flagged);
      var now = JSON.stringify(stateOf(card));
      if (now !== last[eq]) back.push(number(eq));
      last[eq] = now;
      changedAt[eq] = item.at;
      Object.assign(seen[eq], item.seen);
      seen[eq][item.p] = item.n;
      /* With its old number: the same change may still be on its way. */
      pending[eq] = {
        exam_question_id: +eq, response: item.response, flagged: item.flagged === true,
        seconds_spent: seconds, p: item.p, n: item.n
      };
    });
    keepAnswers();
    if (storeWorks) store.drop(kept.sources);
    function list(numbers) { return numbers.sort(function (a, b) { return a - b; }).join(", "); }
    if (back.length) toast(t("restored").replace("{list}", list(back)), false, 10000);
    if (older.length) toast(t("kept_newer").replace("{list}", list(older)), false, 20000);
  }
  store.sweep();
  restore();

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
    remaining = Math.ceil((endsAt - performance.now()) / 1000);
    renderTimer();
    /* A few seconds before the end, not in everybody's last one: what is being typed now. */
    if (remaining > lastCall) called = false;
    else if (!called && !finishing) { called = true; if (shown) persist(cards[current]); }
    maybeWarn();
    if (remaining <= 0) autoSubmit();
  }, 1000);
  renderTimer();

  function autoSubmit() {
    if (!submitted) finish(true);
  }

  /* ---------------------------------------------------------- event stream */
  /* Kinds that say in detail how a student worked. Not recorded for practice. */
  var DETAIL = {
    question_shown: 1, question_left: 1, statement_answered: 1, statement_cleared: 1,
    text_changed: 1, activity: 1
  };
  var keepsDetail = root.dataset.detail === "1";
  var STORE = "nbo-events-" + ATTEMPT;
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
    if (finishing) goBack();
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

  /* The submission takes along everything that has not reached the server yet, so the
     last answer and the last events cannot be overtaken by it. It is a request of this page
     and not a form: without a connection a form ends on an error page of the browser, and the
     answers are gone. It is repeated until the server confirms it; a repeat changes nothing. */
  var waiting = document.getElementById("submit-wait");
  var waitTitle = document.getElementById("submit-wait-title");
  var waitText = document.getElementById("submit-wait-text");
  var retryBtn = document.getElementById("submit-retry");
  var backBtn = document.getElementById("submit-back");
  var submission = null;   /* aborts the running request */
  var tries = 0;
  var retryTimer = null;
  var timeUp = false;
  var lastCall = 4 + Math.floor(Math.random() * 6);
  var called = false;
  var asked = false;       /* the student has pressed Submit */

  function finish(byTime) {
    if (submitted) return;
    if (!byTime) asked = true;
    if (byTime && !timeUp) {
      timeUp = true;
      showWaiting(tries ? "submit_late" : "");
    }
    if (finishing) return;
    finishing = true;
    leaveQuestion();
    noteActivity();
    if (modal) modal.hidden = true;
    tries = 0;
    showWaiting("");
    trySubmit();
  }

  function showWaiting(problem) {
    waitTitle.textContent = t(timeUp ? "time_up" : "submitting");
    waitText.textContent = t(problem || (timeUp ? "submitting" : ""), "");
    retryBtn.hidden = !problem;
    backBtn.hidden = !problem || timeUp;
    waiting.hidden = false;
  }

  /* Back to work until the connection returns. */
  function goBack() {
    finishing = timeUp = asked = false;
    clearTimeout(retryTimer);
    if (submission) submission.abort();
    submission = null;
    waiting.hidden = true;
    if (!shown) enterQuestion();
    notBefore = 0;
    send();
  }

  /* The sitting is over, and the server has everything it is going to take. */
  function leaveFor(url) {
    submitted = true;
    store.forget(USER, ATTEMPT);
    window.location.href = url;
  }

  function trySubmit() {
    clearTimeout(retryTimer);
    if (submitted || !finishing || submission) return;
    /* A save on its way was sent before the end and counts. It must not be overtaken. */
    if (busy) { retryTimer = setTimeout(trySubmit, 100); return; }
    var control = window.AbortController ? new AbortController() : { abort: function () {} };
    submission = control;
    var giveUp = setTimeout(function () { control.abort(); }, 40000);
    var body = new URLSearchParams({ payload: JSON.stringify({
      answers: Object.keys(pending).map(function (key) { return pending[key]; }),
      events: events.slice(-500),
      /* Then the server may answer that there is more time now. */
      by_time: timeUp && !asked
    }) }).toString();
    fetch(BASE + "/submit", {
      method: "POST", body: body, credentials: "same-origin", signal: control.signal,
      headers: { "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json" },
      keepalive: body.length < 60000
    }).then(function (res) {
      if (!res.ok) {
        var problem = new Error("submit: " + res.status);
        problem.signedOut = res.status === 401 || res.status === 403;
        problem.pause = parseInt(res.headers.get("Retry-After"), 10) * 1000 || 0;
        throw problem;
      }
      return res.json().then(function (reply) {
        if (reply.redirect) { leaveFor(reply.redirect); return; }
        setRemaining(reply.seconds_remaining);
        hear(reply);
        goBack();
      });
    }).catch(function (error) {
      if (submission !== control) return;   /* the student went back to the questions */
      submission = null;
      tries++;
      showWaiting(error.signedOut ? "signed_out" : timeUp ? "submit_late" : "submit_waiting");
      var pause = Math.max(error.pause || 0, Math.min(15000, 400 * Math.pow(2, Math.min(tries, 6))));
      retryTimer = setTimeout(trySubmit, pause * (0.7 + Math.random() * 0.6));
    }).finally(function () { clearTimeout(giveUp); });
  }

  retryBtn.addEventListener("click", trySubmit);
  backBtn.addEventListener("click", goBack);
  window.addEventListener("online", trySubmit);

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
